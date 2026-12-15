"""Review queue queries, revision-safe proposal editing, and immutable approvals."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from sqlalchemy import case, func, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.adapters.hubspot import HubSpotAdapter, HubSpotError, build_hubspot_adapter
from app.auth import AuthenticatedReviewer
from app.config import Settings
from app.db.models import (
    Approval,
    Assessment,
    AuditEvent,
    Contact,
    IcpVersion,
    Inquiry,
    Job,
    Reviewer,
)
from app.db.repositories import record_audit_event
from app.domain.errors import (
    ConflictError,
    DomainValidationError,
    NotFoundError,
    ServiceUnavailableError,
)
from app.domain.models import (
    DecisionRequest,
    InquiryQueueItem,
    ProposalEditRequest,
    sha256_canonical,
)
from app.domain.scoring import (
    DraftOutput,
    load_icp_config,
    score_validated_facts,
    validate_safe_draft,
)
from app.domain.states import (
    ActorType,
    ApprovalDecision,
    CommunicationPermission,
    InquiryStatus,
    JobKind,
    JobStatus,
)

logger = logging.getLogger(__name__)

_ALLOWED_HUMAN_EVIDENCE_FIELDS = frozenset(
    {
        "source",
        "name",
        "company",
        "message",
        "budget_amount",
        "budget_currency",
        "timeline_days",
        "decision_role",
        "reviewer_note",
    }
)
_FACT_NAMES = ("service_fit", "buying_intent", "budget_fit", "timeline_band", "decision_role")


@dataclass(frozen=True, slots=True)
class InquiryDetailData:
    inquiry: Inquiry
    contact: Contact
    assessments: list[Assessment]
    current_assessment: Assessment | None
    current_approval: Approval | None
    jobs: list[Job]
    audit_events: list[AuditEvent]
    edited_by_email: str | None
    crm_lookup_summary: dict[str, Any]


@dataclass(frozen=True, slots=True)
class DecisionResult:
    approval_id: uuid.UUID
    inquiry_id: uuid.UUID
    revision: int
    decision: str
    inquiry_status: str
    approve_crm: bool
    approve_email: bool
    snapshot_hash: str | None
    expires_at: datetime
    queued_job_ids: list[uuid.UUID]


def list_inquiries_queue(
    session: Session,
    *,
    status: str | None = None,
    tier: str | None = None,
    source: str | None = None,
    sort: Literal["newest", "oldest", "tier"] = "newest",
    limit: int = 25,
    offset: int = 0,
) -> tuple[list[InquiryQueueItem], int]:
    """Query filtered, sorted, paginated review queue items."""
    base_filters = []
    if status:
        base_filters.append(Inquiry.status == status)
    if source:
        base_filters.append(Inquiry.source == source)
    if tier:
        base_filters.append(Assessment.tier == tier)

    count_stmt = (
        select(func.count())
        .select_from(Inquiry)
        .join(Contact, Contact.id == Inquiry.contact_id)
        .outerjoin(
            Assessment,
            (Assessment.inquiry_id == Inquiry.id) & (Assessment.revision == Inquiry.revision),
        )
    )
    if base_filters:
        count_stmt = count_stmt.where(*base_filters)
    total = int(session.scalar(count_stmt) or 0)

    tier_rank = case(
        (Assessment.tier == "hot", 0),
        (Assessment.tier == "warm", 1),
        (Assessment.tier == "cold", 2),
        else_=3,
    )
    if sort == "oldest":
        order_clauses: tuple[Any, ...] = (Inquiry.received_at.asc(), Inquiry.id.asc())
    elif sort == "tier":
        order_clauses = (
            tier_rank.asc(),
            Assessment.score.desc().nulls_last(),
            Inquiry.received_at.desc(),
        )
    else:
        order_clauses = (Inquiry.received_at.desc(), Inquiry.id.desc())

    query_stmt = (
        select(
            Inquiry.id,
            Inquiry.source,
            Inquiry.source_event_id,
            Contact.company,
            Contact.email_normalized,
            Assessment.tier,
            Assessment.score,
            Assessment.flags,
            Inquiry.status,
            Inquiry.revision,
            Inquiry.received_at,
            Inquiry.review_ready_at,
            Reviewer.email.label("edited_by_email"),
        )
        .select_from(Inquiry)
        .join(Contact, Contact.id == Inquiry.contact_id)
        .outerjoin(
            Assessment,
            (Assessment.inquiry_id == Inquiry.id) & (Assessment.revision == Inquiry.revision),
        )
        .outerjoin(Reviewer, Reviewer.id == Assessment.edited_by)
        .order_by(*order_clauses)
        .limit(limit)
        .offset(offset)
    )
    if base_filters:
        query_stmt = query_stmt.where(*base_filters)

    rows = session.execute(query_stmt).all()
    items = [
        InquiryQueueItem(
            inquiry_id=row.id,
            source=row.source,
            source_event_id=row.source_event_id,
            company=row.company,
            contact_email=row.email_normalized,
            tier=row.tier,
            score=row.score,
            flags=list(row.flags or []),
            status=row.status,
            revision=row.revision,
            received_at=row.received_at,
            review_ready_at=row.review_ready_at,
            edited_by_email=row.edited_by_email,
        )
        for row in rows
    ]
    return items, total


def get_inquiry_detail(
    session: Session,
    *,
    inquiry_id: uuid.UUID,
    settings: Settings | None = None,
    hubspot_adapter: HubSpotAdapter | None = None,
) -> InquiryDetailData:
    """Fetch complete inquiry context, proposals, approval, jobs, and audit timeline."""
    inquiry = session.get(Inquiry, inquiry_id)
    if inquiry is None:
        raise NotFoundError("Inquiry not found.")
    contact = session.get(Contact, inquiry.contact_id)
    if contact is None:
        raise NotFoundError("Contact not found.")

    assessments = list(
        session.scalars(
            select(Assessment)
            .where(Assessment.inquiry_id == inquiry.id)
            .order_by(Assessment.revision.desc())
        )
    )
    current_assessment = next((a for a in assessments if a.revision == inquiry.revision), None)
    edited_by_email: str | None = None
    if current_assessment is not None and current_assessment.edited_by is not None:
        editor = session.get(Reviewer, current_assessment.edited_by)
        edited_by_email = editor.email if editor is not None else None

    current_approval = session.scalar(
        select(Approval).where(
            Approval.inquiry_id == inquiry.id,
            Approval.revision == inquiry.revision,
        )
    )
    jobs = list(
        session.scalars(
            select(Job).where(Job.inquiry_id == inquiry.id).order_by(Job.created_at.asc())
        )
    )
    audit_events = list(
        session.scalars(
            select(AuditEvent)
            .where(AuditEvent.inquiry_id == inquiry.id)
            .order_by(AuditEvent.created_at.asc(), AuditEvent.id.asc())
        )
    )

    crm_lookup_summary = _build_crm_lookup_summary(
        contact=contact,
        settings=settings,
        hubspot_adapter=hubspot_adapter,
    )

    return InquiryDetailData(
        inquiry=inquiry,
        contact=contact,
        assessments=assessments,
        current_assessment=current_assessment,
        current_approval=current_approval,
        jobs=jobs,
        audit_events=audit_events,
        edited_by_email=edited_by_email,
        crm_lookup_summary=crm_lookup_summary,
    )


def _build_crm_lookup_summary(
    *,
    contact: Contact,
    settings: Settings | None,
    hubspot_adapter: HubSpotAdapter | None,
) -> dict[str, Any]:
    if contact.erased_at is not None or not contact.email_normalized:
        return {
            "status": "erased",
            "hubspot_id": None,
            "message": "Contact data erased; CRM lookup skipped.",
        }

    adapter = hubspot_adapter
    if adapter is None and settings is not None and not settings.crm_dry_run:
        adapter = build_hubspot_adapter(settings)

    if adapter is not None:
        try:
            record = adapter.lookup_by_email(contact.email_normalized)
        except HubSpotError:
            return {
                "status": "unavailable",
                "hubspot_id": contact.hubspot_id,
                "message": ("HubSpot pre-lookup unavailable; definitive lookup deferred to sync."),
            }
        if record is not None:
            return {
                "status": "found",
                "hubspot_id": record.hubspot_id,
                "properties": record.properties,
                "message": f"Existing HubSpot contact found (ID {record.hubspot_id}).",
            }
        return {
            "status": "not_found",
            "hubspot_id": contact.hubspot_id,
            "message": "No existing HubSpot contact found for this email.",
        }

    if contact.hubspot_id:
        return {
            "status": "linked",
            "hubspot_id": contact.hubspot_id,
            "message": f"Existing HubSpot contact linked locally (ID {contact.hubspot_id}).",
        }
    return {
        "status": "dry_run",
        "hubspot_id": None,
        "message": "CRM is in dry-run mode; live HubSpot pre-lookup skipped.",
    }


def _load_rubric_config(
    session: Session, settings: Settings, version: str = "ICP-001"
) -> dict[str, Any]:
    existing = session.get(IcpVersion, version)
    if existing is not None:
        return dict(existing.config)
    loaded = load_icp_config(settings.config_dir, version)
    session.add(IcpVersion(id=version, config=loaded))
    session.flush()
    return loaded


def _validate_human_proposal_inputs(
    *,
    edit_req: ProposalEditRequest,
    raw_payload: dict[str, Any],
    contact: Contact,
    source: str,
    icp_config: dict[str, Any],
) -> tuple[dict[str, str], list[dict[str, str]], int, str, dict[str, int], dict[str, Any]]:
    reason = edit_req.edit_reason.strip()
    if not reason:
        raise DomainValidationError("Edit reason is required.", code="EDIT_REASON_REQUIRED")

    if set(edit_req.facts.keys()) != set(_FACT_NAMES):
        raise DomainValidationError(
            "All five qualification factors must be supplied.",
            code="INVALID_FACTS",
        )
    try:
        total, tier, score_parts = score_validated_facts(edit_req.facts, icp_config=icp_config)
    except ValueError as exc:
        raise DomainValidationError(str(exc), code="INVALID_FACTS") from exc

    validated_evidence: list[dict[str, str]] = []
    supported_factors: set[str] = set()
    for item in edit_req.evidence:
        if item.fact not in _FACT_NAMES:
            raise DomainValidationError(
                f"Invalid evidence factor '{item.fact}'.",
                code="INVALID_EVIDENCE",
            )
        if item.field not in _ALLOWED_HUMAN_EVIDENCE_FIELDS:
            raise DomainValidationError(
                f"Disallowed evidence field '{item.field}'.",
                code="INVALID_EVIDENCE",
            )
        excerpt = item.excerpt.strip()
        if not excerpt:
            raise DomainValidationError(
                "Evidence excerpt cannot be empty.", code="INVALID_EVIDENCE"
            )
        if item.field != "reviewer_note":
            field_val = raw_payload.get(item.field)
            if field_val is None or excerpt not in str(field_val):
                raise DomainValidationError(
                    f"Evidence excerpt does not match inquiry field '{item.field}'.",
                    code="INVALID_EVIDENCE",
                )
        validated_evidence.append({"fact": item.fact, "field": item.field, "excerpt": excerpt})
        supported_factors.add(item.fact)

    for factor, value in edit_req.facts.items():
        if value != "unknown" and factor not in supported_factors:
            raise DomainValidationError(
                f"Non-unknown factor '{factor}' requires supporting evidence or reviewer_note.",
                code="EVIDENCE_REQUIRED",
            )

    allowed_crm_props = set(
        icp_config.get(
            "hubspot_allowed_properties",
            [
                "email",
                "firstname",
                "lastname",
                "company",
                "leadpilot_score",
                "leadpilot_tier",
                "leadpilot_source",
            ],
        )
    )
    crm_clean: dict[str, Any] = {}
    for prop_key, prop_val in edit_req.crm_payload.items():
        if prop_key not in allowed_crm_props:
            raise DomainValidationError(
                f"CRM property '{prop_key}' is not in the allowed allowlist.",
                code="DISALLOWED_CRM_PROPERTY",
            )
        if prop_val is None:
            continue
        if isinstance(prop_val, str):
            stripped = prop_val.strip()
            if stripped:
                crm_clean[prop_key] = stripped[:160]
        else:
            crm_clean[prop_key] = prop_val

    # Authoritative email identity and deterministic score/tier always come from DB/scoring.
    if contact.email_normalized is None:
        raise ConflictError("Cannot edit proposal for erased contact.", code="CONTACT_ERASED")
    crm_clean["email"] = contact.email_normalized
    if "leadpilot_score" in allowed_crm_props:
        crm_clean["leadpilot_score"] = total
    if "leadpilot_tier" in allowed_crm_props:
        crm_clean["leadpilot_tier"] = tier
    if "leadpilot_source" in allowed_crm_props:
        crm_clean["leadpilot_source"] = source

    email_block: dict[str, str] | None = None
    if edit_req.email_draft is not None:
        try:
            draft = validate_safe_draft(
                DraftOutput(
                    subject=edit_req.email_draft.subject,
                    body=edit_req.email_draft.body,
                )
            )
        except ValueError as exc:
            raise DomainValidationError(str(exc), code="INVALID_DRAFT") from exc
        if (
            not contact.suppressed
            and contact.communication_permission != CommunicationPermission.DENIED.value
        ):
            email_block = {
                "to": contact.email_normalized,
                "subject": draft.subject,
                "body": draft.body,
            }

    proposed_payload: dict[str, Any] = {"crm": crm_clean, "email": email_block}
    return dict(edit_req.facts), validated_evidence, total, tier, score_parts, proposed_payload


def edit_inquiry_proposal(
    session: Session,
    *,
    settings: Settings,
    inquiry_id: uuid.UUID,
    reviewer: AuthenticatedReviewer,
    edit_req: ProposalEditRequest,
    request_id: str,
) -> InquiryDetailData:
    """Create a new immutable assessment revision after reviewer edits/manual correction."""
    try:
        if session.in_transaction():
            session.rollback()

        with session.begin():
            inquiry = session.scalar(
                select(Inquiry)
                .where(Inquiry.id == inquiry_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if inquiry is None:
                raise NotFoundError("Inquiry not found.")

            contact = session.scalar(
                select(Contact)
                .where(Contact.id == inquiry.contact_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if contact is None:
                raise NotFoundError("Contact not found.")
            if contact.erased_at is not None:
                raise ConflictError("Contact has been erased.", code="CONTACT_ERASED")

            if inquiry.revision != edit_req.expected_revision:
                raise ConflictError(
                    "Inquiry revision has changed; reload before editing.",
                    code="STALE_REVISION",
                )

            if inquiry.status not in (
                InquiryStatus.PENDING_REVIEW.value,
                InquiryStatus.NEEDS_REVIEW.value,
            ):
                raise ConflictError(
                    f"Inquiry in status '{inquiry.status}' cannot be edited.",
                    code="NOT_EDITABLE",
                )

            existing_approval = session.scalar(
                select(Approval).where(
                    Approval.inquiry_id == inquiry.id,
                    Approval.revision == inquiry.revision,
                )
            )
            if existing_approval is not None:
                raise ConflictError(
                    "Current revision already has an immutable decision.",
                    code="ALREADY_DECIDED",
                )

            active_external_job = session.scalar(
                select(Job).where(
                    Job.inquiry_id == inquiry.id,
                    Job.revision == inquiry.revision,
                    Job.kind.in_([JobKind.CRM_SYNC.value, JobKind.EMAIL_SEND.value]),
                    Job.status != JobStatus.CANCELLED.value,
                )
            )
            if active_external_job is not None:
                raise ConflictError(
                    "Cannot edit while external jobs exist for this revision.",
                    code="IN_FLIGHT_JOB",
                )

            icp_config = _load_rubric_config(session, settings, "ICP-001")
            facts, evidence, total, tier, score_parts, proposed_payload = (
                _validate_human_proposal_inputs(
                    edit_req=edit_req,
                    raw_payload=dict(inquiry.raw_payload or {}),
                    contact=contact,
                    source=inquiry.source,
                    icp_config=icp_config,
                )
            )

            now = datetime.now(UTC)
            old_revision = inquiry.revision
            new_revision = old_revision + 1

            # Cancel any superseded qualify jobs from older revisions.
            stale_qualify_jobs = list(
                session.scalars(
                    select(Job).where(
                        Job.inquiry_id == inquiry.id,
                        Job.kind == JobKind.QUALIFY.value,
                        Job.status.in_(
                            [
                                JobStatus.QUEUED.value,
                                JobStatus.RETRY_WAIT.value,
                                JobStatus.LEASED.value,
                            ]
                        ),
                    )
                )
            )
            for stale_job in stale_qualify_jobs:
                stale_job.status = JobStatus.CANCELLED.value
                stale_job.lease_token = None
                stale_job.leased_until = None
                stale_job.outcome = "superseded_by_human_edit"
                stale_job.updated_at = now

            session.add(
                Assessment(
                    inquiry_id=inquiry.id,
                    revision=new_revision,
                    rubric_version=str(icp_config.get("version", "ICP-001")),
                    model_id=f"human:{reviewer.role.value}",
                    prompt_version="manual-edit-v1",
                    facts=facts,
                    evidence=evidence,
                    score_parts=score_parts,
                    score=total,
                    tier=tier,
                    flags=["human_edited"],
                    proposed_payload=proposed_payload,
                    edited_by=reviewer.reviewer_id,
                )
            )
            inquiry.revision = new_revision
            inquiry.status = InquiryStatus.PENDING_REVIEW.value
            if inquiry.review_ready_at is None:
                inquiry.review_ready_at = now
            inquiry.updated_at = now

            record_audit_event(
                session,
                inquiry_id=inquiry.id,
                actor_type=reviewer.role.value,
                actor_id=str(reviewer.reviewer_id),
                event_type="proposal_edited",
                correlation_id=request_id,
                metadata={
                    "old_revision": old_revision,
                    "new_revision": new_revision,
                    "score": total,
                    "tier": tier,
                    "reason": edit_req.edit_reason.strip()[:200],
                },
            )

        return get_inquiry_detail(session, inquiry_id=inquiry_id)
    except (ConflictError, DomainValidationError, NotFoundError):
        raise
    except IntegrityError as exc:
        if session.in_transaction():
            session.rollback()
        raise ConflictError("Concurrent modification conflict.", code="CONFLICT") from exc
    except SQLAlchemyError as exc:
        logger.error("edit_proposal_db_failure", extra={"error_class": type(exc).__name__})
        if session.in_transaction():
            session.rollback()
        raise ServiceUnavailableError(
            "Database is unavailable.",
            code="DATABASE_UNAVAILABLE",
        ) from exc


def decide_inquiry(
    session: Session,
    *,
    settings: Settings,
    inquiry_id: uuid.UUID,
    reviewer: AuthenticatedReviewer,
    decision_req: DecisionRequest,
    request_id: str,
) -> DecisionResult:
    """Atomically record an immutable approval/rejection snapshot and enqueue approved jobs."""
    reason = decision_req.reason.strip()
    if not reason:
        raise DomainValidationError("Decision reason is required.", code="REASON_REQUIRED")

    if decision_req.decision == ApprovalDecision.REJECT:
        if decision_req.approve_crm or decision_req.approve_email:
            raise DomainValidationError(
                "Rejection must have approve_crm=false and approve_email=false.",
                code="INVALID_DECISION_FLAGS",
            )
    elif not decision_req.approve_crm:
        raise DomainValidationError(
            "Approval requires approve_crm=true.",
            code="CRM_APPROVAL_REQUIRED",
        )

    try:
        if session.in_transaction():
            session.rollback()

        with session.begin():
            inquiry = session.scalar(
                select(Inquiry)
                .where(Inquiry.id == inquiry_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if inquiry is None:
                raise NotFoundError("Inquiry not found.")

            contact = session.scalar(
                select(Contact)
                .where(Contact.id == inquiry.contact_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if contact is None:
                raise NotFoundError("Contact not found.")
            if contact.erased_at is not None:
                raise ConflictError("Contact has been erased.", code="CONTACT_ERASED")

            if inquiry.revision != decision_req.expected_revision:
                raise ConflictError(
                    "Inquiry revision has changed; reload before deciding.",
                    code="STALE_REVISION",
                )

            existing_approval = session.scalar(
                select(Approval).where(
                    Approval.inquiry_id == inquiry.id,
                    Approval.revision == inquiry.revision,
                )
            )
            if existing_approval is not None:
                raise ConflictError(
                    "Decision has already been recorded for this revision.",
                    code="ALREADY_DECIDED",
                )

            if inquiry.status == InquiryStatus.EXPIRED.value:
                raise ConflictError("Inquiry has expired.", code="INQUIRY_EXPIRED")

            if decision_req.decision == ApprovalDecision.APPROVE:
                if inquiry.status != InquiryStatus.PENDING_REVIEW.value:
                    if inquiry.status == InquiryStatus.NEEDS_REVIEW.value:
                        raise ConflictError(
                            "Resolve and save the proposal before approving a "
                            "needs_review inquiry.",
                            code="NEEDS_REVIEW_BEFORE_APPROVAL",
                        )
                    raise ConflictError(
                        f"Inquiry in status '{inquiry.status}' cannot be approved.",
                        code="ALREADY_DECIDED",
                    )
            elif inquiry.status not in (
                InquiryStatus.PENDING_REVIEW.value,
                InquiryStatus.NEEDS_REVIEW.value,
            ):
                raise ConflictError(
                    f"Inquiry in status '{inquiry.status}' cannot be rejected.",
                    code="ALREADY_DECIDED",
                )

            assessment = session.scalar(
                select(Assessment).where(
                    Assessment.inquiry_id == inquiry.id,
                    Assessment.revision == inquiry.revision,
                )
            )
            if assessment is None:
                raise ConflictError(
                    "Assessment must exist before recording a decision.",
                    code="ASSESSMENT_MISSING",
                )

            now = datetime.now(UTC)
            expires_at = now + timedelta(hours=settings.approval_ttl_hours)
            queued_job_ids: list[uuid.UUID] = []

            if decision_req.decision == ApprovalDecision.REJECT:
                approval = Approval(
                    inquiry_id=inquiry.id,
                    revision=inquiry.revision,
                    reviewer_id=reviewer.reviewer_id,
                    decision=ApprovalDecision.REJECT.value,
                    approve_crm=False,
                    approve_email=False,
                    snapshot=None,
                    snapshot_hash=None,
                    reason=reason,
                    decided_at=now,
                    expires_at=expires_at,
                )
                session.add(approval)
                session.flush()
                inquiry.status = InquiryStatus.REJECTED.value
                inquiry.updated_at = now
                snapshot_hash: str | None = None
            else:
                if assessment.score is None or assessment.tier is None:
                    raise ConflictError(
                        "Manual score/proposal must be saved before approving.",
                        code="NEEDS_REVIEW_BEFORE_APPROVAL",
                    )
                if contact.email_normalized is None:
                    raise ConflictError("Contact has no normalized email.", code="CONTACT_ERASED")

                proposed = dict(assessment.proposed_payload or {})
                crm_proposed = dict(proposed.get("crm") or {})
                if not crm_proposed:
                    raise ConflictError(
                        "Proposed CRM payload is empty.",
                        code="INVALID_PROPOSED_PAYLOAD",
                    )
                crm_proposed["email"] = contact.email_normalized

                email_snapshot: dict[str, str] | None = None
                if decision_req.approve_email:
                    if contact.suppressed:
                        raise ConflictError(
                            "Cannot approve email for a suppressed contact.",
                            code="CONTACT_SUPPRESSED",
                        )
                    if contact.communication_permission != CommunicationPermission.ALLOWED.value:
                        raise DomainValidationError(
                            "Email approval requires explicit communication_permission='allowed'.",
                            code="COMMUNICATION_PERMISSION_REQUIRED",
                        )
                    raw_email = proposed.get("email")
                    if not isinstance(raw_email, dict):
                        raise DomainValidationError(
                            "No plain-text email draft is saved on this proposal.",
                            code="EMAIL_DRAFT_MISSING",
                        )
                    try:
                        validated_draft = validate_safe_draft(
                            DraftOutput(
                                subject=str(raw_email.get("subject", "")),
                                body=str(raw_email.get("body", "")),
                            )
                        )
                    except ValueError as exc:
                        raise DomainValidationError(str(exc), code="INVALID_DRAFT") from exc
                    email_snapshot = {
                        "to": contact.email_normalized,
                        "subject": validated_draft.subject,
                        "body": validated_draft.body,
                    }

                snapshot: dict[str, Any] = {
                    "inquiry_id": str(inquiry.id),
                    "revision": inquiry.revision,
                    "rubric_version": assessment.rubric_version,
                    "contact_id": str(contact.id),
                    "email_normalized": contact.email_normalized,
                    "crm": crm_proposed,
                    "email": email_snapshot,
                }
                snapshot_hash = sha256_canonical(snapshot)

                approval = Approval(
                    inquiry_id=inquiry.id,
                    revision=inquiry.revision,
                    reviewer_id=reviewer.reviewer_id,
                    decision=ApprovalDecision.APPROVE.value,
                    approve_crm=True,
                    approve_email=decision_req.approve_email,
                    snapshot=snapshot,
                    snapshot_hash=snapshot_hash,
                    reason=reason,
                    decided_at=now,
                    expires_at=expires_at,
                )
                session.add(approval)
                session.flush()

                crm_job_payload = {
                    "contact_id": str(contact.id),
                    "email_normalized": contact.email_normalized,
                    "properties": crm_proposed,
                    "snapshot_hash": snapshot_hash,
                }
                crm_job = Job(
                    inquiry_id=inquiry.id,
                    revision=inquiry.revision,
                    approval_id=approval.id,
                    kind=JobKind.CRM_SYNC.value,
                    action_key=f"crm:{approval.id}",
                    depends_on=None,
                    status=JobStatus.QUEUED.value,
                    payload=crm_job_payload,
                    payload_hash=sha256_canonical(crm_job_payload),
                    max_attempts=settings.job_max_attempts,
                )
                session.add(crm_job)
                session.flush()
                queued_job_ids.append(crm_job.id)

                if decision_req.approve_email and email_snapshot is not None:
                    email_job_payload = {
                        "contact_id": str(contact.id),
                        "to": email_snapshot["to"],
                        "subject": email_snapshot["subject"],
                        "body": email_snapshot["body"],
                        "snapshot_hash": snapshot_hash,
                    }
                    email_job = Job(
                        inquiry_id=inquiry.id,
                        revision=inquiry.revision,
                        approval_id=approval.id,
                        kind=JobKind.EMAIL_SEND.value,
                        action_key=f"email:{approval.id}",
                        depends_on=crm_job.id,
                        status=JobStatus.QUEUED.value,
                        payload=email_job_payload,
                        payload_hash=sha256_canonical(email_job_payload),
                        max_attempts=settings.job_max_attempts,
                    )
                    session.add(email_job)
                    session.flush()
                    queued_job_ids.append(email_job.id)

                inquiry.status = InquiryStatus.APPROVED.value
                inquiry.updated_at = now

            record_audit_event(
                session,
                inquiry_id=inquiry.id,
                actor_type=reviewer.role.value,
                actor_id=str(reviewer.reviewer_id),
                event_type=(
                    "decision_approved"
                    if decision_req.decision == ApprovalDecision.APPROVE
                    else "decision_rejected"
                ),
                correlation_id=request_id,
                metadata={
                    "approval_id": str(approval.id),
                    "revision": inquiry.revision,
                    "approve_crm": approval.approve_crm,
                    "approve_email": approval.approve_email,
                    "snapshot_hash": snapshot_hash,
                    "expires_at": expires_at.isoformat(),
                    "queued_job_count": len(queued_job_ids),
                },
            )

            return DecisionResult(
                approval_id=approval.id,
                inquiry_id=inquiry.id,
                revision=inquiry.revision,
                decision=approval.decision,
                inquiry_status=inquiry.status,
                approve_crm=approval.approve_crm,
                approve_email=approval.approve_email,
                snapshot_hash=snapshot_hash,
                expires_at=expires_at,
                queued_job_ids=queued_job_ids,
            )
    except (ConflictError, DomainValidationError, NotFoundError):
        raise
    except IntegrityError as exc:
        if session.in_transaction():
            session.rollback()
        raise ConflictError(
            "Decision already exists for this revision.",
            code="ALREADY_DECIDED",
        ) from exc
    except SQLAlchemyError as exc:
        logger.error("decision_db_failure", extra={"error_class": type(exc).__name__})
        if session.in_transaction():
            session.rollback()
        raise ServiceUnavailableError(
            "Database is unavailable.",
            code="DATABASE_UNAVAILABLE",
        ) from exc


def expire_stale_approvals_and_jobs(session: Session, *, request_id: str) -> int:
    """Expire approved inquiries past TTL and cancel unsent jobs tied to expired approvals."""
    expired_count = 0
    if session.in_transaction():
        session.rollback()

    with session.begin():
        now = datetime.now(UTC)
        stale_approvals = list(
            session.scalars(
                select(Approval)
                .join(
                    Inquiry,
                    (Inquiry.id == Approval.inquiry_id) & (Inquiry.revision == Approval.revision),
                )
                .where(
                    Approval.decision == ApprovalDecision.APPROVE.value,
                    Approval.revoked_at.is_(None),
                    Approval.expires_at <= now,
                    Inquiry.status.in_(
                        [InquiryStatus.APPROVED.value, InquiryStatus.CRM_SYNCED.value]
                    ),
                )
                .with_for_update(of=Approval, skip_locked=True)
            )
        )
        for approval in stale_approvals:
            inquiry = session.scalar(
                select(Inquiry).where(Inquiry.id == approval.inquiry_id).with_for_update()
            )
            if inquiry is None or inquiry.status not in (
                InquiryStatus.APPROVED.value,
                InquiryStatus.CRM_SYNCED.value,
            ):
                continue

            unsent_jobs = list(
                session.scalars(
                    select(Job)
                    .where(
                        Job.approval_id == approval.id,
                        Job.status.in_([JobStatus.QUEUED.value, JobStatus.RETRY_WAIT.value]),
                    )
                    .with_for_update()
                )
            )
            if not unsent_jobs and inquiry.status != InquiryStatus.APPROVED.value:
                continue

            for job in unsent_jobs:
                job.status = JobStatus.CANCELLED.value
                job.outcome = "approval_expired"
                job.updated_at = now

            if inquiry.status == InquiryStatus.APPROVED.value:
                inquiry.status = InquiryStatus.EXPIRED.value
                inquiry.updated_at = now
            record_audit_event(
                session,
                inquiry_id=inquiry.id,
                actor_type=ActorType.SYSTEM.value,
                actor_id="maintenance",
                event_type="approval_expired",
                correlation_id=request_id,
                metadata={
                    "approval_id": str(approval.id),
                    "revision": approval.revision,
                    "cancelled_jobs": len(unsent_jobs),
                },
            )
            expired_count += 1
    return expired_count


def is_approval_currently_valid(
    approval: Approval | None,
    contact: Contact | None,
    *,
    now: datetime | None = None,
) -> bool:
    """Check whether an approval snapshot is currently active, non-expired, and unsuppressed."""
    if approval is None or contact is None:
        return False
    check_time = now or datetime.now(UTC)
    return (
        approval.decision == ApprovalDecision.APPROVE.value
        and approval.revoked_at is None
        and approval.expires_at > check_time
        and not contact.suppressed
        and contact.erased_at is None
    )
