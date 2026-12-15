"""Leased job claiming, fenced execution, retry scheduling, recovery, and reconciliation."""

from __future__ import annotations

import hashlib
import logging
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import bindparam, select, text
from sqlalchemy.dialects.postgresql import ARRAY, TEXT
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.adapters.email import (
    EmailAdapter,
    EmailAmbiguousSendError,
    EmailAuthError,
    EmailPermanentError,
    EmailPolicyIncompleteError,
    EmailSendResult,
    EmailTransientError,
    build_email_adapter,
)
from app.adapters.hubspot import (
    HubSpotAdapter,
    HubSpotAmbiguousWriteError,
    HubSpotAuthError,
    HubSpotConflictError,
    HubSpotPermanentError,
    HubSpotTransientError,
    HubSpotUpsertResult,
    build_hubspot_adapter,
)
from app.adapters.llm import LlmAdapter, LlmTransientError, build_llm_adapter
from app.auth import AuthenticatedReviewer
from app.config import Settings
from app.db.models import Approval, Assessment, Contact, IcpVersion, Inquiry, Job
from app.db.repositories import record_audit_event
from app.domain.errors import (
    ConflictError,
    DomainValidationError,
    NotFoundError,
    ServiceUnavailableError,
)
from app.domain.models import ReconcileJobRequest, sha256_canonical
from app.domain.scoring import load_icp_config
from app.domain.states import (
    ActorType,
    CommunicationPermission,
    InquiryStatus,
    JobKind,
    JobStatus,
)
from app.services.approvals import is_approval_currently_valid
from app.services.qualification import (
    QualificationOutcome,
    build_manual_fallback_outcome,
    qualify_inquiry_payload,
)

logger = logging.getLogger(__name__)

_RETRY_BACKOFF_SECONDS = (30, 120, 600, 1800)

_CLAIM_JOBS_SQL = text(
    """
    WITH picked AS (
      SELECT j.id
      FROM jobs j
      WHERE j.status IN ('queued', 'retry_wait')
        AND j.run_after <= now()
        AND j.attempts < j.max_attempts
        AND j.kind = ANY(:kinds)
        AND (
          j.depends_on IS NULL
          OR EXISTS (
            SELECT 1 FROM jobs d
            WHERE d.id = j.depends_on AND d.status = 'succeeded'
          )
        )
      ORDER BY j.run_after, j.id
      FOR UPDATE OF j SKIP LOCKED
      LIMIT :limit
    )
    UPDATE jobs j
    SET status = 'leased',
        attempts = j.attempts + 1,
        lease_token = gen_random_uuid(),
        leased_until = now() + make_interval(secs => :lease_seconds),
        updated_at = now()
    FROM picked
    WHERE j.id = picked.id
    RETURNING j.id, j.inquiry_id, j.revision, j.kind, j.action_key,
              j.attempts, j.max_attempts, j.lease_token, j.leased_until
    """
).bindparams(bindparam("kinds", type_=ARRAY(TEXT())))


@dataclass(frozen=True, slots=True)
class ClaimedJob:
    id: uuid.UUID
    inquiry_id: uuid.UUID
    revision: int
    kind: str
    action_key: str
    attempts: int
    max_attempts: int
    lease_token: uuid.UUID
    leased_until: datetime


@dataclass(frozen=True, slots=True)
class RunJobResult:
    job_id: uuid.UUID
    inquiry_id: uuid.UUID
    job_status: str
    inquiry_status: str
    outcome: str
    score: int | None
    tier: str | None


@dataclass(frozen=True, slots=True)
class ReconcileJobResult:
    job_id: uuid.UUID
    inquiry_id: uuid.UUID
    job_status: str
    inquiry_status: str
    inquiry_revision: int
    action_key: str
    outcome: str


@dataclass(frozen=True, slots=True)
class _PreparedQualificationContext:
    inquiry_id: uuid.UUID
    revision: int
    source: str
    raw_payload: dict[str, Any]
    contact_email: str
    contact_name: str | None
    contact_company: str | None
    communication_permission: str
    suppressed: bool
    icp_config: dict[str, Any]


@dataclass(frozen=True, slots=True)
class _PreparedCrmContext:
    inquiry_id: uuid.UUID
    revision: int
    approval_id: uuid.UUID
    contact_id: uuid.UUID
    email_normalized: str
    known_hubspot_id: str | None
    approved_properties: dict[str, Any]
    action_key: str


@dataclass(frozen=True, slots=True)
class _PreparedEmailContext:
    inquiry_id: uuid.UUID
    revision: int
    approval_id: uuid.UUID
    contact_id: uuid.UUID
    to: str
    subject: str
    body: str
    action_key: str


def _acquire_contact_advisory_lock(session: Session, contact_id: uuid.UUID) -> None:
    """Serialize per-contact CRM mutations inside PostgreSQL transactions."""
    digest = hashlib.sha256(str(contact_id).encode("utf-8")).digest()[:8]
    lock_key = int.from_bytes(digest, byteorder="big", signed=True)
    session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_key})


def _cancel_dependent_email_jobs(
    session: Session,
    *,
    approval_id: uuid.UUID | None,
    outcome: str,
    now: datetime,
) -> None:
    if approval_id is None:
        return
    dependent_jobs = list(
        session.scalars(
            select(Job)
            .where(
                Job.approval_id == approval_id,
                Job.kind == JobKind.EMAIL_SEND.value,
                Job.status.in_([JobStatus.QUEUED.value, JobStatus.RETRY_WAIT.value]),
            )
            .with_for_update()
        )
    )
    for dep in dependent_jobs:
        dep.status = JobStatus.CANCELLED.value
        dep.outcome = outcome
        dep.lease_token = None
        dep.leased_until = None
        dep.updated_at = now


def claim_due_jobs(
    session: Session,
    *,
    settings: Settings,
    kinds: list[JobKind],
    limit: int,
    request_id: str,
) -> list[ClaimedJob]:
    """Atomically claim due jobs using PostgreSQL SKIP LOCKED leases."""
    try:
        if session.in_transaction():
            session.rollback()
        kind_values = [k.value for k in kinds]
        with session.begin():
            rows = session.execute(
                _CLAIM_JOBS_SQL,
                {
                    "kinds": kind_values,
                    "limit": limit,
                    "lease_seconds": settings.job_lease_seconds,
                },
            ).all()
            claimed: list[ClaimedJob] = []
            for row in rows:
                item = ClaimedJob(
                    id=row.id,
                    inquiry_id=row.inquiry_id,
                    revision=row.revision,
                    kind=row.kind,
                    action_key=row.action_key,
                    attempts=row.attempts,
                    max_attempts=row.max_attempts,
                    lease_token=row.lease_token,
                    leased_until=row.leased_until,
                )
                claimed.append(item)
                record_audit_event(
                    session,
                    inquiry_id=item.inquiry_id,
                    job_id=item.id,
                    actor_type=ActorType.SYSTEM.value,
                    actor_id="dispatcher",
                    event_type="job_leased",
                    correlation_id=request_id,
                    metadata={
                        "kind": item.kind,
                        "attempts": item.attempts,
                        "revision": item.revision,
                    },
                )
            return claimed
    except SQLAlchemyError as exc:
        logger.error("claim_jobs_db_failure", extra={"error_class": type(exc).__name__})
        if session.in_transaction():
            session.rollback()
        raise ServiceUnavailableError(
            "Database is unavailable.",
            code="DATABASE_UNAVAILABLE",
        ) from exc


def _ensure_icp_version(
    session: Session, settings: Settings, version: str = "ICP-001"
) -> dict[str, Any]:
    existing = session.get(IcpVersion, version)
    if existing is not None:
        return dict(existing.config)
    loaded = load_icp_config(settings.config_dir, version)
    session.add(IcpVersion(id=version, config=loaded))
    session.flush()
    return loaded


def _persist_assessment_for_revision(
    session: Session,
    *,
    inquiry_id: uuid.UUID,
    revision: int,
    outcome: QualificationOutcome,
) -> None:
    existing = session.scalar(
        select(Assessment).where(
            Assessment.inquiry_id == inquiry_id,
            Assessment.revision == revision,
        )
    )
    if existing is not None:
        raise ConflictError(
            "Assessment already exists for this inquiry revision.",
            code="ASSESSMENT_EXISTS",
        )
    session.add(
        Assessment(
            inquiry_id=inquiry_id,
            revision=revision,
            rubric_version=outcome.rubric_version,
            model_id=outcome.model_id,
            prompt_version=outcome.prompt_version,
            facts=outcome.facts,
            evidence=outcome.evidence,
            score_parts=outcome.score_parts,
            score=outcome.score,
            tier=outcome.tier,
            flags=outcome.flags,
            proposed_payload=outcome.proposed_payload,
        )
    )


def _compute_retry_delay_seconds(attempts: int, retry_after_seconds: int | None) -> int:
    idx = min(max(attempts - 1, 0), len(_RETRY_BACKOFF_SECONDS) - 1)
    base_delay = _RETRY_BACKOFF_SECONDS[idx]
    jitter = secrets.randbelow(16)
    delay = base_delay + jitter
    if retry_after_seconds is not None and retry_after_seconds > delay:
        return retry_after_seconds
    return delay


def _run_qualify_job(
    session: Session,
    *,
    settings: Settings,
    job_id: uuid.UUID,
    lease_token: uuid.UUID,
    request_id: str,
    llm_adapter: LlmAdapter | None,
) -> RunJobResult:
    prep_ctx: _PreparedQualificationContext | None = None
    early_result: RunJobResult | None = None

    with session.begin():
        acquired_row = session.execute(
            text(
                """
                UPDATE jobs
                SET status = 'sending', updated_at = now()
                WHERE id = :job_id
                  AND kind = 'qualify'
                  AND status = 'leased'
                  AND lease_token = :lease_token
                  AND leased_until > now()
                RETURNING id, inquiry_id, revision, kind
                """
            ),
            {"job_id": job_id, "lease_token": lease_token},
        ).first()

        if acquired_row is None:
            current_job = session.get(Job, job_id)
            if current_job is None:
                raise NotFoundError("Job not found.")
            raise ConflictError(
                "Job lease is missing, expired, or already claimed.",
                code="INVALID_LEASE",
            )

        inquiry = session.scalar(
            select(Inquiry).where(Inquiry.id == acquired_row.inquiry_id).with_for_update()
        )
        if inquiry is None:
            raise NotFoundError("Inquiry not found.")
        contact = session.get(Contact, inquiry.contact_id)
        if contact is None:
            raise NotFoundError("Contact not found.")

        terminal_or_stale = (
            inquiry.revision != acquired_row.revision
            or contact.erased_at is not None
            or inquiry.status
            in (
                InquiryStatus.QUARANTINED.value,
                InquiryStatus.REJECTED.value,
                InquiryStatus.EXPIRED.value,
                InquiryStatus.COMPLETED.value,
            )
        )
        if terminal_or_stale:
            job_obj = session.get(Job, job_id)
            if job_obj is not None:
                job_obj.status = JobStatus.CANCELLED.value
                job_obj.lease_token = None
                job_obj.leased_until = None
                job_obj.outcome = "stale_revision_or_terminal_state"
                job_obj.updated_at = datetime.now(UTC)
            record_audit_event(
                session,
                inquiry_id=inquiry.id,
                job_id=job_id,
                actor_type=ActorType.SYSTEM.value,
                actor_id="dispatcher",
                event_type="job_cancelled_stale",
                correlation_id=request_id,
                metadata={
                    "inquiry_status": inquiry.status,
                    "job_revision": acquired_row.revision,
                },
            )
            early_result = RunJobResult(
                job_id=job_id,
                inquiry_id=inquiry.id,
                job_status=JobStatus.CANCELLED.value,
                inquiry_status=inquiry.status,
                outcome="stale_revision_or_terminal_state",
                score=None,
                tier=None,
            )
        else:
            icp_config = _ensure_icp_version(session, settings, "ICP-001")
            inquiry.status = InquiryStatus.PROCESSING.value
            inquiry.updated_at = datetime.now(UTC)
            prep_ctx = _PreparedQualificationContext(
                inquiry_id=inquiry.id,
                revision=acquired_row.revision,
                source=inquiry.source,
                raw_payload=dict(inquiry.raw_payload or {}),
                contact_email=contact.email_normalized or "",
                contact_name=contact.display_name,
                contact_company=contact.company,
                communication_permission=contact.communication_permission,
                suppressed=contact.suppressed,
                icp_config=icp_config,
            )

    if early_result is not None:
        return early_result
    if prep_ctx is None:
        raise ServiceUnavailableError("Failed to prepare qualification context.")

    adapter = llm_adapter or build_llm_adapter(settings)
    transient_err: LlmTransientError | None = None
    qual_outcome: QualificationOutcome | None = None
    try:
        qual_outcome = qualify_inquiry_payload(
            raw_payload=prep_ctx.raw_payload,
            source=prep_ctx.source,
            contact_email=prep_ctx.contact_email,
            contact_name=prep_ctx.contact_name,
            contact_company=prep_ctx.contact_company,
            communication_permission=prep_ctx.communication_permission,
            suppressed=prep_ctx.suppressed,
            icp_config=prep_ctx.icp_config,
            llm_adapter=adapter,
        )
    except LlmTransientError as exc:
        transient_err = exc

    session.expire_all()
    with session.begin():
        job = session.scalar(
            select(Job)
            .where(Job.id == job_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        inquiry_locked = session.scalar(
            select(Inquiry)
            .where(Inquiry.id == prep_ctx.inquiry_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if job is None or inquiry_locked is None:
            raise NotFoundError("Job or inquiry no longer exists.")

        if job.status != JobStatus.SENDING.value or job.lease_token != lease_token:
            raise ConflictError(
                "Job lease is no longer held by this worker.",
                code="LEASE_FENCED",
            )

        contact_locked = session.scalar(
            select(Contact)
            .where(Contact.id == inquiry_locked.contact_id)
            .execution_options(populate_existing=True)
        )
        if inquiry_locked.revision != job.revision or (
            contact_locked is not None and contact_locked.erased_at is not None
        ):
            job.status = JobStatus.CANCELLED.value
            job.lease_token = None
            job.leased_until = None
            job.outcome = "fenced_stale_revision"
            job.updated_at = datetime.now(UTC)
            record_audit_event(
                session,
                inquiry_id=inquiry_locked.id,
                job_id=job.id,
                actor_type=ActorType.SYSTEM.value,
                actor_id="dispatcher",
                event_type="job_fenced_stale",
                correlation_id=request_id,
                metadata={
                    "job_revision": job.revision,
                    "inquiry_revision": inquiry_locked.revision,
                },
            )
            return RunJobResult(
                job_id=job.id,
                inquiry_id=inquiry_locked.id,
                job_status=JobStatus.CANCELLED.value,
                inquiry_status=inquiry_locked.status,
                outcome="fenced_stale_revision",
                score=None,
                tier=None,
            )

        now = datetime.now(UTC)
        if transient_err is not None:
            if job.attempts < job.max_attempts:
                delay_secs = _compute_retry_delay_seconds(
                    job.attempts, transient_err.retry_after_seconds
                )
                job.status = JobStatus.RETRY_WAIT.value
                job.run_after = now + timedelta(seconds=delay_secs)
                job.lease_token = None
                job.leased_until = None
                job.last_error_code = transient_err.code
                job.outcome = "retry_scheduled"
                job.updated_at = now
                inquiry_locked.status = InquiryStatus.QUEUED.value
                inquiry_locked.updated_at = now
                record_audit_event(
                    session,
                    inquiry_id=inquiry_locked.id,
                    job_id=job.id,
                    actor_type=ActorType.SYSTEM.value,
                    actor_id="dispatcher",
                    event_type="qualify_retry_scheduled",
                    correlation_id=request_id,
                    metadata={
                        "attempts": job.attempts,
                        "error_code": transient_err.code,
                        "delay_seconds": delay_secs,
                    },
                )
                return RunJobResult(
                    job_id=job.id,
                    inquiry_id=inquiry_locked.id,
                    job_status=JobStatus.RETRY_WAIT.value,
                    inquiry_status=InquiryStatus.QUEUED.value,
                    outcome="retry_scheduled",
                    score=None,
                    tier=None,
                )

            fallback = build_manual_fallback_outcome(
                contact_email=prep_ctx.contact_email,
                contact_name=prep_ctx.contact_name,
                contact_company=prep_ctx.contact_company,
                communication_permission=prep_ctx.communication_permission,
                suppressed=prep_ctx.suppressed,
                source=prep_ctx.source,
                icp_config=prep_ctx.icp_config,
                flags=["llm_exhausted_manual_fallback", transient_err.code.lower()],
                outcome_label="manual_fallback_created",
            )
            _persist_assessment_for_revision(
                session,
                inquiry_id=inquiry_locked.id,
                revision=job.revision,
                outcome=fallback,
            )
            inquiry_locked.status = InquiryStatus.NEEDS_REVIEW.value
            inquiry_locked.review_ready_at = now
            inquiry_locked.updated_at = now
            job.status = JobStatus.DEAD.value
            job.lease_token = None
            job.leased_until = None
            job.last_error_code = transient_err.code
            job.outcome = fallback.outcome
            job.updated_at = now
            record_audit_event(
                session,
                inquiry_id=inquiry_locked.id,
                job_id=job.id,
                actor_type=ActorType.SYSTEM.value,
                actor_id="dispatcher",
                event_type="qualify_fallback_manual_review",
                correlation_id=request_id,
                metadata={
                    "attempts": job.attempts,
                    "error_code": transient_err.code,
                    "rubric_version": fallback.rubric_version,
                },
            )
            return RunJobResult(
                job_id=job.id,
                inquiry_id=inquiry_locked.id,
                job_status=JobStatus.DEAD.value,
                inquiry_status=InquiryStatus.NEEDS_REVIEW.value,
                outcome=fallback.outcome,
                score=None,
                tier=None,
            )

        if qual_outcome is None:
            raise ServiceUnavailableError("Qualification produced no outcome.")

        _persist_assessment_for_revision(
            session,
            inquiry_id=inquiry_locked.id,
            revision=job.revision,
            outcome=qual_outcome,
        )
        inquiry_locked.status = qual_outcome.target_status.value
        inquiry_locked.review_ready_at = now
        inquiry_locked.updated_at = now
        job.status = JobStatus.SUCCEEDED.value
        job.lease_token = None
        job.leased_until = None
        job.outcome = qual_outcome.outcome
        job.updated_at = now
        record_audit_event(
            session,
            inquiry_id=inquiry_locked.id,
            job_id=job.id,
            actor_type=ActorType.SYSTEM.value,
            actor_id="dispatcher",
            event_type=(
                "qualify_needs_review"
                if qual_outcome.target_status == InquiryStatus.NEEDS_REVIEW
                else "qualify_completed"
            ),
            correlation_id=request_id,
            metadata={
                "rubric_version": qual_outcome.rubric_version,
                "model_id": qual_outcome.model_id,
                "prompt_version": qual_outcome.prompt_version,
                "score": qual_outcome.score,
                "tier": qual_outcome.tier,
                "flags": qual_outcome.flags,
                "prompt_tokens": qual_outcome.prompt_tokens,
                "completion_tokens": qual_outcome.completion_tokens,
            },
        )
        return RunJobResult(
            job_id=job.id,
            inquiry_id=inquiry_locked.id,
            job_status=JobStatus.SUCCEEDED.value,
            inquiry_status=qual_outcome.target_status.value,
            outcome=qual_outcome.outcome,
            score=qual_outcome.score,
            tier=qual_outcome.tier,
        )


def _run_crm_sync_job(
    session: Session,
    *,
    settings: Settings,
    job_id: uuid.UUID,
    lease_token: uuid.UUID,
    request_id: str,
    hubspot_adapter: HubSpotAdapter | None,
) -> RunJobResult:
    prep_ctx: _PreparedCrmContext | None = None
    early_result: RunJobResult | None = None

    # Phase A: Acquire slot, per-contact lock, and verify pre-dispatch policy.
    with session.begin():
        acquired_row = session.execute(
            text(
                """
                UPDATE jobs
                SET status = 'sending', updated_at = now()
                WHERE id = :job_id
                  AND kind = 'crm_sync'
                  AND status = 'leased'
                  AND lease_token = :lease_token
                  AND leased_until > now()
                RETURNING id, inquiry_id, revision, approval_id, action_key
                """
            ),
            {"job_id": job_id, "lease_token": lease_token},
        ).first()

        if acquired_row is None:
            current_job = session.get(Job, job_id)
            if current_job is None:
                raise NotFoundError("Job not found.")
            raise ConflictError(
                "Job lease is missing, expired, or already claimed.",
                code="INVALID_LEASE",
            )

        now = datetime.now(UTC)
        job = session.get(Job, job_id)
        inquiry = session.scalar(
            select(Inquiry).where(Inquiry.id == acquired_row.inquiry_id).with_for_update()
        )
        if job is None or inquiry is None:
            raise NotFoundError("Job or inquiry not found.")
        contact = session.scalar(
            select(Contact).where(Contact.id == inquiry.contact_id).with_for_update()
        )
        if contact is None:
            raise NotFoundError("Contact not found.")

        if settings.external_actions_paused:
            job.status = JobStatus.RETRY_WAIT.value
            job.attempts = max(job.attempts - 1, 0)
            job.run_after = now + timedelta(seconds=60)
            job.lease_token = None
            job.leased_until = None
            job.last_error_code = "EXTERNAL_ACTIONS_PAUSED"
            job.outcome = "paused_by_kill_switch"
            job.updated_at = now
            record_audit_event(
                session,
                inquiry_id=inquiry.id,
                job_id=job.id,
                actor_type=ActorType.SYSTEM.value,
                actor_id="dispatcher",
                event_type="crm_sync_paused",
                correlation_id=request_id,
                metadata={"reason": "external_actions_paused"},
            )
            early_result = RunJobResult(
                job_id=job.id,
                inquiry_id=inquiry.id,
                job_status=job.status,
                inquiry_status=inquiry.status,
                outcome="paused_by_kill_switch",
                score=None,
                tier=None,
            )
        else:
            _acquire_contact_advisory_lock(session, contact.id)
            in_flight_sibling = session.scalar(
                select(Job)
                .join(Inquiry, Inquiry.id == Job.inquiry_id)
                .where(
                    Inquiry.contact_id == contact.id,
                    Job.kind == JobKind.CRM_SYNC.value,
                    Job.id != job.id,
                    Job.status == JobStatus.SENDING.value,
                    Job.leased_until > now,
                )
            )
            if in_flight_sibling is not None:
                job.status = JobStatus.RETRY_WAIT.value
                job.attempts = max(job.attempts - 1, 0)
                job.run_after = now + timedelta(seconds=5)
                job.lease_token = None
                job.leased_until = None
                job.outcome = "deferred_contact_lock"
                job.updated_at = now
                record_audit_event(
                    session,
                    inquiry_id=inquiry.id,
                    job_id=job.id,
                    actor_type=ActorType.SYSTEM.value,
                    actor_id="dispatcher",
                    event_type="crm_sync_deferred_contact_lock",
                    correlation_id=request_id,
                    metadata={"contact_id": str(contact.id)},
                )
                early_result = RunJobResult(
                    job_id=job.id,
                    inquiry_id=inquiry.id,
                    job_status=job.status,
                    inquiry_status=inquiry.status,
                    outcome="deferred_contact_lock",
                    score=None,
                    tier=None,
                )
            else:
                approval = (
                    session.scalar(
                        select(Approval).where(Approval.id == job.approval_id).with_for_update()
                    )
                    if job.approval_id is not None
                    else None
                )

                if contact.erased_at is not None or contact.email_normalized is None:
                    job.status = JobStatus.CANCELLED.value
                    job.lease_token = None
                    job.leased_until = None
                    job.outcome = "contact_erased"
                    job.updated_at = now
                    _cancel_dependent_email_jobs(
                        session, approval_id=job.approval_id, outcome="contact_erased", now=now
                    )
                    record_audit_event(
                        session,
                        inquiry_id=inquiry.id,
                        job_id=job.id,
                        actor_type=ActorType.SYSTEM.value,
                        actor_id="dispatcher",
                        event_type="crm_sync_cancelled_erased",
                        correlation_id=request_id,
                        metadata={},
                    )
                    early_result = RunJobResult(
                        job_id=job.id,
                        inquiry_id=inquiry.id,
                        job_status=job.status,
                        inquiry_status=inquiry.status,
                        outcome="contact_erased",
                        score=None,
                        tier=None,
                    )
                elif inquiry.revision != job.revision:
                    job.status = JobStatus.CANCELLED.value
                    job.lease_token = None
                    job.leased_until = None
                    job.outcome = "stale_revision"
                    job.updated_at = now
                    _cancel_dependent_email_jobs(
                        session, approval_id=job.approval_id, outcome="stale_revision", now=now
                    )
                    early_result = RunJobResult(
                        job_id=job.id,
                        inquiry_id=inquiry.id,
                        job_status=job.status,
                        inquiry_status=inquiry.status,
                        outcome="stale_revision",
                        score=None,
                        tier=None,
                    )
                elif (
                    approval is None
                    or approval.decision != "approve"
                    or not approval.approve_crm
                    or approval.revoked_at is not None
                ):
                    job.status = JobStatus.DEAD.value
                    job.lease_token = None
                    job.leased_until = None
                    job.last_error_code = "APPROVAL_INVALID"
                    job.outcome = "approval_invalid_or_revoked"
                    job.updated_at = now
                    inquiry.status = InquiryStatus.FAILED.value
                    inquiry.updated_at = now
                    _cancel_dependent_email_jobs(
                        session, approval_id=job.approval_id, outcome="approval_invalid", now=now
                    )
                    early_result = RunJobResult(
                        job_id=job.id,
                        inquiry_id=inquiry.id,
                        job_status=job.status,
                        inquiry_status=inquiry.status,
                        outcome="approval_invalid_or_revoked",
                        score=None,
                        tier=None,
                    )
                elif approval.expires_at <= now:
                    job.status = JobStatus.CANCELLED.value
                    job.lease_token = None
                    job.leased_until = None
                    job.last_error_code = "APPROVAL_EXPIRED"
                    job.outcome = "approval_expired"
                    job.updated_at = now
                    inquiry.status = InquiryStatus.EXPIRED.value
                    inquiry.updated_at = now
                    _cancel_dependent_email_jobs(
                        session, approval_id=job.approval_id, outcome="approval_expired", now=now
                    )
                    record_audit_event(
                        session,
                        inquiry_id=inquiry.id,
                        job_id=job.id,
                        actor_type=ActorType.SYSTEM.value,
                        actor_id="dispatcher",
                        event_type="approval_expired",
                        correlation_id=request_id,
                        metadata={"approval_id": str(approval.id)},
                    )
                    early_result = RunJobResult(
                        job_id=job.id,
                        inquiry_id=inquiry.id,
                        job_status=job.status,
                        inquiry_status=inquiry.status,
                        outcome="approval_expired",
                        score=None,
                        tier=None,
                    )
                else:
                    payload = dict(job.payload or {})
                    snap = dict(approval.snapshot or {})
                    hash_valid = (
                        job.payload_hash is not None
                        and sha256_canonical(payload) == job.payload_hash
                        and payload.get("snapshot_hash") == approval.snapshot_hash
                        and payload.get("properties") == snap.get("crm")
                    )
                    if not hash_valid:
                        job.status = JobStatus.DEAD.value
                        job.lease_token = None
                        job.leased_until = None
                        job.last_error_code = "CRM_PAYLOAD_HASH_MISMATCH"
                        job.outcome = "payload_hash_mismatch"
                        job.updated_at = now
                        inquiry.status = InquiryStatus.FAILED.value
                        inquiry.updated_at = now
                        _cancel_dependent_email_jobs(
                            session, approval_id=job.approval_id, outcome="crm_failed", now=now
                        )
                        record_audit_event(
                            session,
                            inquiry_id=inquiry.id,
                            job_id=job.id,
                            actor_type=ActorType.SYSTEM.value,
                            actor_id="dispatcher",
                            event_type="crm_sync_hash_mismatch",
                            correlation_id=request_id,
                            metadata={},
                        )
                        early_result = RunJobResult(
                            job_id=job.id,
                            inquiry_id=inquiry.id,
                            job_status=job.status,
                            inquiry_status=inquiry.status,
                            outcome="payload_hash_mismatch",
                            score=None,
                            tier=None,
                        )
                    else:
                        prep_ctx = _PreparedCrmContext(
                            inquiry_id=inquiry.id,
                            revision=job.revision,
                            approval_id=approval.id,
                            contact_id=contact.id,
                            email_normalized=contact.email_normalized,
                            known_hubspot_id=contact.hubspot_id,
                            approved_properties=dict(snap.get("crm") or {}),
                            action_key=job.action_key,
                        )

    if early_result is not None:
        return early_result
    if prep_ctx is None:
        raise ServiceUnavailableError("Failed to prepare CRM sync context.")

    # Phase B: Execute HubSpot read-before-write OUTSIDE any DB transaction.
    adapter = hubspot_adapter or build_hubspot_adapter(settings)
    upsert_res: HubSpotUpsertResult | None = None
    transient_err: HubSpotTransientError | None = None
    ambiguous_err: HubSpotAmbiguousWriteError | None = None
    permanent_err: HubSpotConflictError | HubSpotAuthError | HubSpotPermanentError | None = None

    try:
        upsert_res = adapter.upsert_contact(
            email=prep_ctx.email_normalized,
            approved_properties=prep_ctx.approved_properties,
            known_hubspot_id=prep_ctx.known_hubspot_id,
            action_key=prep_ctx.action_key,
        )
    except HubSpotTransientError as exc:
        transient_err = exc
    except HubSpotAmbiguousWriteError as exc:
        ambiguous_err = exc
    except (HubSpotConflictError, HubSpotAuthError, HubSpotPermanentError) as exc:
        permanent_err = exc

    # Phase C: Fenced completion in short DB transaction.
    session.expire_all()
    with session.begin():
        job = session.scalar(
            select(Job)
            .where(Job.id == job_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        inquiry_locked = session.scalar(
            select(Inquiry)
            .where(Inquiry.id == prep_ctx.inquiry_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        contact_locked = session.scalar(
            select(Contact)
            .where(Contact.id == prep_ctx.contact_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if job is None or inquiry_locked is None or contact_locked is None:
            raise NotFoundError("Job, inquiry, or contact no longer exists.")

        _acquire_contact_advisory_lock(session, contact_locked.id)

        if job.status != JobStatus.SENDING.value or job.lease_token != lease_token:
            raise ConflictError(
                "Job lease is no longer held by this worker.",
                code="LEASE_FENCED",
            )

        now = datetime.now(UTC)
        if upsert_res is not None:
            if not upsert_res.dry_run and upsert_res.hubspot_id:
                contact_locked.hubspot_id = upsert_res.hubspot_id
                contact_locked.updated_at = now

            job.status = JobStatus.SUCCEEDED.value
            job.provider_reference = upsert_res.provider_reference
            job.outcome = upsert_res.outcome
            job.last_error_code = None
            job.lease_token = None
            job.leased_until = None
            job.updated_at = now

            pending_email = session.scalar(
                select(Job).where(
                    Job.approval_id == prep_ctx.approval_id,
                    Job.kind == JobKind.EMAIL_SEND.value,
                    Job.status != JobStatus.CANCELLED.value,
                )
            )
            inquiry_locked.status = (
                InquiryStatus.CRM_SYNCED.value
                if pending_email is not None
                else InquiryStatus.COMPLETED.value
            )
            inquiry_locked.updated_at = now

            record_audit_event(
                session,
                inquiry_id=inquiry_locked.id,
                job_id=job.id,
                actor_type=ActorType.SYSTEM.value,
                actor_id="dispatcher",
                event_type="crm_sync_succeeded",
                correlation_id=request_id,
                metadata={
                    "dry_run": upsert_res.dry_run,
                    "provider_reference": upsert_res.provider_reference,
                    "outcome": upsert_res.outcome,
                    "inquiry_status": inquiry_locked.status,
                },
            )
            return RunJobResult(
                job_id=job.id,
                inquiry_id=inquiry_locked.id,
                job_status=job.status,
                inquiry_status=inquiry_locked.status,
                outcome=upsert_res.outcome,
                score=None,
                tier=None,
            )

        if transient_err is not None:
            if job.attempts < job.max_attempts:
                delay_secs = _compute_retry_delay_seconds(
                    job.attempts, transient_err.retry_after_seconds
                )
                job.status = JobStatus.RETRY_WAIT.value
                job.run_after = now + timedelta(seconds=delay_secs)
                job.lease_token = None
                job.leased_until = None
                job.last_error_code = transient_err.code
                job.outcome = "retry_scheduled"
                job.updated_at = now
                record_audit_event(
                    session,
                    inquiry_id=inquiry_locked.id,
                    job_id=job.id,
                    actor_type=ActorType.SYSTEM.value,
                    actor_id="dispatcher",
                    event_type="crm_sync_retry_scheduled",
                    correlation_id=request_id,
                    metadata={
                        "attempts": job.attempts,
                        "error_code": transient_err.code,
                        "delay_seconds": delay_secs,
                    },
                )
                return RunJobResult(
                    job_id=job.id,
                    inquiry_id=inquiry_locked.id,
                    job_status=job.status,
                    inquiry_status=inquiry_locked.status,
                    outcome="retry_scheduled",
                    score=None,
                    tier=None,
                )

            job.status = JobStatus.DEAD.value
            job.lease_token = None
            job.leased_until = None
            job.last_error_code = transient_err.code
            job.outcome = "retries_exhausted"
            job.updated_at = now
            _cancel_dependent_email_jobs(
                session, approval_id=prep_ctx.approval_id, outcome="crm_failed", now=now
            )
            inquiry_locked.status = InquiryStatus.FAILED.value
            inquiry_locked.updated_at = now
            record_audit_event(
                session,
                inquiry_id=inquiry_locked.id,
                job_id=job.id,
                actor_type=ActorType.SYSTEM.value,
                actor_id="dispatcher",
                event_type="crm_sync_dead",
                correlation_id=request_id,
                metadata={"attempts": job.attempts, "error_code": transient_err.code},
            )
            return RunJobResult(
                job_id=job.id,
                inquiry_id=inquiry_locked.id,
                job_status=job.status,
                inquiry_status=inquiry_locked.status,
                outcome="retries_exhausted",
                score=None,
                tier=None,
            )

        if ambiguous_err is not None:
            job.status = JobStatus.UNKNOWN.value
            job.lease_token = None
            job.leased_until = None
            job.last_error_code = ambiguous_err.code
            job.outcome = "requires_reconciliation"
            job.updated_at = now
            record_audit_event(
                session,
                inquiry_id=inquiry_locked.id,
                job_id=job.id,
                actor_type=ActorType.SYSTEM.value,
                actor_id="dispatcher",
                event_type="crm_sync_unknown",
                correlation_id=request_id,
                metadata={"error_code": ambiguous_err.code},
            )
            return RunJobResult(
                job_id=job.id,
                inquiry_id=inquiry_locked.id,
                job_status=job.status,
                inquiry_status=inquiry_locked.status,
                outcome="requires_reconciliation",
                score=None,
                tier=None,
            )

        if permanent_err is not None:
            job.status = JobStatus.DEAD.value
            job.lease_token = None
            job.leased_until = None
            job.last_error_code = permanent_err.code
            job.outcome = permanent_err.outcome
            job.updated_at = now
            _cancel_dependent_email_jobs(
                session, approval_id=prep_ctx.approval_id, outcome="crm_failed", now=now
            )
            inquiry_locked.status = InquiryStatus.FAILED.value
            inquiry_locked.updated_at = now
            record_audit_event(
                session,
                inquiry_id=inquiry_locked.id,
                job_id=job.id,
                actor_type=ActorType.SYSTEM.value,
                actor_id="dispatcher",
                event_type="crm_sync_failed_permanent",
                correlation_id=request_id,
                metadata={"error_code": permanent_err.code, "outcome": permanent_err.outcome},
            )
            return RunJobResult(
                job_id=job.id,
                inquiry_id=inquiry_locked.id,
                job_status=job.status,
                inquiry_status=inquiry_locked.status,
                outcome=permanent_err.outcome,
                score=None,
                tier=None,
            )

        raise ServiceUnavailableError("CRM sync produced no outcome.")


def _defer_job_without_attempt_loss(
    session: Session,
    *,
    job: Job,
    inquiry: Inquiry,
    now: datetime,
    delay_seconds: int,
    error_code: str,
    outcome: str,
    event_type: str,
    request_id: str,
    metadata: dict[str, Any],
) -> RunJobResult:
    job.status = JobStatus.RETRY_WAIT.value
    job.attempts = max(job.attempts - 1, 0)
    job.run_after = now + timedelta(seconds=delay_seconds)
    job.lease_token = None
    job.leased_until = None
    job.last_error_code = error_code
    job.outcome = outcome
    job.updated_at = now
    record_audit_event(
        session,
        inquiry_id=inquiry.id,
        job_id=job.id,
        actor_type=ActorType.SYSTEM.value,
        actor_id="dispatcher",
        event_type=event_type,
        correlation_id=request_id,
        metadata=metadata,
    )
    return RunJobResult(
        job_id=job.id,
        inquiry_id=inquiry.id,
        job_status=job.status,
        inquiry_status=inquiry.status,
        outcome=outcome,
        score=None,
        tier=None,
    )


def _cancel_job_early(
    session: Session,
    *,
    job: Job,
    inquiry: Inquiry,
    now: datetime,
    outcome: str,
    error_code: str | None,
    event_type: str | None,
    request_id: str,
    metadata: dict[str, Any] | None = None,
) -> RunJobResult:
    job.status = JobStatus.CANCELLED.value
    job.lease_token = None
    job.leased_until = None
    if error_code is not None:
        job.last_error_code = error_code
    job.outcome = outcome
    job.updated_at = now
    if event_type is not None:
        record_audit_event(
            session,
            inquiry_id=inquiry.id,
            job_id=job.id,
            actor_type=ActorType.SYSTEM.value,
            actor_id="dispatcher",
            event_type=event_type,
            correlation_id=request_id,
            metadata=metadata or {},
        )
    return RunJobResult(
        job_id=job.id,
        inquiry_id=inquiry.id,
        job_status=job.status,
        inquiry_status=inquiry.status,
        outcome=outcome,
        score=None,
        tier=None,
    )


def _run_email_send_job(
    session: Session,
    *,
    settings: Settings,
    job_id: uuid.UUID,
    lease_token: uuid.UUID,
    request_id: str,
    email_adapter: EmailAdapter | None,
) -> RunJobResult:
    prep_ctx: _PreparedEmailContext | None = None
    early_result: RunJobResult | None = None

    # Phase A: Durable sending slot + strict pre-dispatch policy checks before network send.
    with session.begin():
        acquired_row = session.execute(
            text(
                """
                UPDATE jobs
                SET status = 'sending', updated_at = now()
                WHERE id = :job_id
                  AND kind = 'email_send'
                  AND status = 'leased'
                  AND lease_token = :lease_token
                  AND leased_until > now()
                RETURNING id, inquiry_id, revision, approval_id, depends_on, action_key
                """
            ),
            {"job_id": job_id, "lease_token": lease_token},
        ).first()

        if acquired_row is None:
            current_job = session.get(Job, job_id)
            if current_job is None:
                raise NotFoundError("Job not found.")
            raise ConflictError(
                "Job lease is missing, expired, or already claimed.",
                code="INVALID_LEASE",
            )

        now = datetime.now(UTC)
        job = session.get(Job, job_id)
        inquiry = session.scalar(
            select(Inquiry).where(Inquiry.id == acquired_row.inquiry_id).with_for_update()
        )
        if job is None or inquiry is None:
            raise NotFoundError("Job or inquiry not found.")
        contact = session.scalar(
            select(Contact).where(Contact.id == inquiry.contact_id).with_for_update()
        )
        if contact is None:
            raise NotFoundError("Contact not found.")

        _acquire_contact_advisory_lock(session, contact.id)
        approval = (
            session.scalar(select(Approval).where(Approval.id == job.approval_id).with_for_update())
            if job.approval_id is not None
            else None
        )
        crm_job = session.get(Job, job.depends_on) if job.depends_on is not None else None

        policy_incomplete = not settings.email_dry_run and (
            settings.email_provider == "disabled"
            or not settings.smtp_host.strip()
            or not str(settings.email_from).strip()
        )

        if settings.external_actions_paused:
            early_result = _defer_job_without_attempt_loss(
                session,
                job=job,
                inquiry=inquiry,
                now=now,
                delay_seconds=60,
                error_code="EXTERNAL_ACTIONS_PAUSED",
                outcome="paused_by_kill_switch",
                event_type="email_send_paused",
                request_id=request_id,
                metadata={"reason": "external_actions_paused"},
            )
        elif policy_incomplete:
            early_result = _defer_job_without_attempt_loss(
                session,
                job=job,
                inquiry=inquiry,
                now=now,
                delay_seconds=60,
                error_code="EMAIL_POLICY_INCOMPLETE",
                outcome="paused_policy_incomplete",
                event_type="email_send_paused_policy",
                request_id=request_id,
                metadata={"reason": "email_policy_incomplete"},
            )
        elif contact.erased_at is not None or contact.email_normalized is None:
            early_result = _cancel_job_early(
                session,
                job=job,
                inquiry=inquiry,
                now=now,
                outcome="contact_erased",
                error_code="CONTACT_ERASED",
                event_type="email_send_cancelled_erased",
                request_id=request_id,
            )
        elif contact.suppressed:
            early_result = _cancel_job_early(
                session,
                job=job,
                inquiry=inquiry,
                now=now,
                outcome="cancelled_suppressed",
                error_code="CONTACT_SUPPRESSED",
                event_type="email_send_cancelled_suppressed",
                request_id=request_id,
                metadata={"contact_id": str(contact.id)},
            )
        elif contact.communication_permission != CommunicationPermission.ALLOWED.value:
            early_result = _cancel_job_early(
                session,
                job=job,
                inquiry=inquiry,
                now=now,
                outcome="cancelled_permission_denied",
                error_code="PERMISSION_NOT_ALLOWED",
                event_type="email_send_cancelled_permission",
                request_id=request_id,
                metadata={"permission": contact.communication_permission},
            )
        elif inquiry.revision != job.revision:
            early_result = _cancel_job_early(
                session,
                job=job,
                inquiry=inquiry,
                now=now,
                outcome="stale_revision",
                error_code=None,
                event_type="email_send_cancelled_stale",
                request_id=request_id,
            )
        elif crm_job is None or crm_job.status != JobStatus.SUCCEEDED.value:
            early_result = _cancel_job_early(
                session,
                job=job,
                inquiry=inquiry,
                now=now,
                outcome="crm_dependency_not_succeeded",
                error_code="CRM_DEPENDENCY_NOT_SUCCEEDED",
                event_type="email_send_cancelled_dependency",
                request_id=request_id,
                metadata={"crm_job_status": crm_job.status if crm_job else "missing"},
            )
        elif (
            approval is None
            or approval.decision != "approve"
            or not approval.approve_email
            or approval.revoked_at is not None
        ):
            job.status = JobStatus.DEAD.value
            job.lease_token = None
            job.leased_until = None
            job.last_error_code = "APPROVAL_INVALID"
            job.outcome = "approval_invalid_or_revoked"
            job.updated_at = now
            inquiry.status = InquiryStatus.FAILED.value
            inquiry.updated_at = now
            record_audit_event(
                session,
                inquiry_id=inquiry.id,
                job_id=job.id,
                actor_type=ActorType.SYSTEM.value,
                actor_id="dispatcher",
                event_type="email_send_approval_invalid",
                correlation_id=request_id,
                metadata={},
            )
            early_result = RunJobResult(
                job_id=job.id,
                inquiry_id=inquiry.id,
                job_status=job.status,
                inquiry_status=inquiry.status,
                outcome="approval_invalid_or_revoked",
                score=None,
                tier=None,
            )
        elif approval.expires_at <= now:
            if inquiry.status == InquiryStatus.APPROVED.value:
                inquiry.status = InquiryStatus.EXPIRED.value
                inquiry.updated_at = now
            early_result = _cancel_job_early(
                session,
                job=job,
                inquiry=inquiry,
                now=now,
                outcome="approval_expired",
                error_code="APPROVAL_EXPIRED",
                event_type="approval_expired",
                request_id=request_id,
                metadata={"approval_id": str(approval.id)},
            )
        else:
            payload = dict(job.payload or {})
            snap = dict(approval.snapshot or {})
            raw_snap_email = snap.get("email")
            snap_email = raw_snap_email if isinstance(raw_snap_email, dict) else None
            hash_valid = (
                job.payload_hash is not None
                and sha256_canonical(payload) == job.payload_hash
                and payload.get("snapshot_hash") == approval.snapshot_hash
                and snap_email is not None
                and payload.get("to") == contact.email_normalized
                and payload.get("to") == snap_email.get("to")
                and payload.get("subject") == snap_email.get("subject")
                and payload.get("body") == snap_email.get("body")
            )
            if not hash_valid or snap_email is None:
                job.status = JobStatus.DEAD.value
                job.lease_token = None
                job.leased_until = None
                job.last_error_code = "EMAIL_PAYLOAD_HASH_MISMATCH"
                job.outcome = "payload_hash_mismatch"
                job.updated_at = now
                inquiry.status = InquiryStatus.FAILED.value
                inquiry.updated_at = now
                record_audit_event(
                    session,
                    inquiry_id=inquiry.id,
                    job_id=job.id,
                    actor_type=ActorType.SYSTEM.value,
                    actor_id="dispatcher",
                    event_type="email_send_hash_mismatch",
                    correlation_id=request_id,
                    metadata={},
                )
                early_result = RunJobResult(
                    job_id=job.id,
                    inquiry_id=inquiry.id,
                    job_status=job.status,
                    inquiry_status=inquiry.status,
                    outcome="payload_hash_mismatch",
                    score=None,
                    tier=None,
                )
            else:
                prep_ctx = _PreparedEmailContext(
                    inquiry_id=inquiry.id,
                    revision=job.revision,
                    approval_id=approval.id,
                    contact_id=contact.id,
                    to=str(snap_email["to"]),
                    subject=str(snap_email["subject"]),
                    body=str(snap_email["body"]),
                    action_key=job.action_key,
                )

    if early_result is not None:
        return early_result
    if prep_ctx is None:
        raise ServiceUnavailableError("Failed to prepare email send context.")

    # Phase B: Execute email delivery OUTSIDE any DB transaction.
    send_res: EmailSendResult | None = None
    policy_err: EmailPolicyIncompleteError | None = None
    transient_err: EmailTransientError | None = None
    ambiguous_err: EmailAmbiguousSendError | None = None
    permanent_err: EmailAuthError | EmailPermanentError | None = None

    try:
        adapter = email_adapter or build_email_adapter(settings)
        send_res = adapter.send(
            recipient=prep_ctx.to,
            subject=prep_ctx.subject,
            body=prep_ctx.body,
            action_key=prep_ctx.action_key,
        )
    except EmailPolicyIncompleteError as exc:
        policy_err = exc
    except EmailTransientError as exc:
        transient_err = exc
    except EmailAmbiguousSendError as exc:
        ambiguous_err = exc
    except (EmailAuthError, EmailPermanentError) as exc:
        permanent_err = exc

    # Phase C: Fenced completion in short DB transaction.
    session.expire_all()
    with session.begin():
        job = session.scalar(
            select(Job)
            .where(Job.id == job_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        inquiry_locked = session.scalar(
            select(Inquiry)
            .where(Inquiry.id == prep_ctx.inquiry_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        contact_locked = session.scalar(
            select(Contact)
            .where(Contact.id == prep_ctx.contact_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if job is None or inquiry_locked is None or contact_locked is None:
            raise NotFoundError("Job, inquiry, or contact no longer exists.")

        _acquire_contact_advisory_lock(session, contact_locked.id)

        if job.status != JobStatus.SENDING.value or job.lease_token != lease_token:
            raise ConflictError(
                "Job lease is no longer held by this worker.",
                code="LEASE_FENCED",
            )

        now = datetime.now(UTC)
        if send_res is not None:
            job.status = JobStatus.SUCCEEDED.value
            job.provider_reference = send_res.provider_reference
            job.outcome = send_res.outcome
            job.last_error_code = None
            job.lease_token = None
            job.leased_until = None
            job.updated_at = now

            inquiry_locked.status = InquiryStatus.COMPLETED.value
            inquiry_locked.updated_at = now

            record_audit_event(
                session,
                inquiry_id=inquiry_locked.id,
                job_id=job.id,
                actor_type=ActorType.SYSTEM.value,
                actor_id="dispatcher",
                event_type=("email_send_dry_run" if send_res.dry_run else "email_send_accepted"),
                correlation_id=request_id,
                metadata={
                    "dry_run": send_res.dry_run,
                    "provider": send_res.provider,
                    "provider_reference": send_res.provider_reference,
                    "outcome": send_res.outcome,
                },
            )
            return RunJobResult(
                job_id=job.id,
                inquiry_id=inquiry_locked.id,
                job_status=job.status,
                inquiry_status=inquiry_locked.status,
                outcome=send_res.outcome,
                score=None,
                tier=None,
            )

        if policy_err is not None:
            return _defer_job_without_attempt_loss(
                session,
                job=job,
                inquiry=inquiry_locked,
                now=now,
                delay_seconds=60,
                error_code=policy_err.code,
                outcome=policy_err.outcome,
                event_type="email_send_paused_policy",
                request_id=request_id,
                metadata={"error_code": policy_err.code},
            )

        if transient_err is not None:
            if job.attempts < job.max_attempts:
                delay_secs = _compute_retry_delay_seconds(
                    job.attempts, transient_err.retry_after_seconds
                )
                job.status = JobStatus.RETRY_WAIT.value
                job.run_after = now + timedelta(seconds=delay_secs)
                job.lease_token = None
                job.leased_until = None
                job.last_error_code = transient_err.code
                job.outcome = "retry_scheduled"
                job.updated_at = now
                record_audit_event(
                    session,
                    inquiry_id=inquiry_locked.id,
                    job_id=job.id,
                    actor_type=ActorType.SYSTEM.value,
                    actor_id="dispatcher",
                    event_type="email_send_retry_scheduled",
                    correlation_id=request_id,
                    metadata={
                        "attempts": job.attempts,
                        "error_code": transient_err.code,
                        "delay_seconds": delay_secs,
                    },
                )
                return RunJobResult(
                    job_id=job.id,
                    inquiry_id=inquiry_locked.id,
                    job_status=job.status,
                    inquiry_status=inquiry_locked.status,
                    outcome="retry_scheduled",
                    score=None,
                    tier=None,
                )

            job.status = JobStatus.DEAD.value
            job.lease_token = None
            job.leased_until = None
            job.last_error_code = transient_err.code
            job.outcome = "retries_exhausted"
            job.updated_at = now
            inquiry_locked.status = InquiryStatus.FAILED.value
            inquiry_locked.updated_at = now
            record_audit_event(
                session,
                inquiry_id=inquiry_locked.id,
                job_id=job.id,
                actor_type=ActorType.SYSTEM.value,
                actor_id="dispatcher",
                event_type="email_send_dead",
                correlation_id=request_id,
                metadata={"attempts": job.attempts, "error_code": transient_err.code},
            )
            return RunJobResult(
                job_id=job.id,
                inquiry_id=inquiry_locked.id,
                job_status=job.status,
                inquiry_status=inquiry_locked.status,
                outcome="retries_exhausted",
                score=None,
                tier=None,
            )

        if ambiguous_err is not None:
            job.status = JobStatus.UNKNOWN.value
            job.lease_token = None
            job.leased_until = None
            job.last_error_code = ambiguous_err.code
            job.outcome = ambiguous_err.outcome
            job.updated_at = now
            # Keep inquiry_locked.status as crm_synced (not completed!) until reconciled.
            record_audit_event(
                session,
                inquiry_id=inquiry_locked.id,
                job_id=job.id,
                actor_type=ActorType.SYSTEM.value,
                actor_id="dispatcher",
                event_type="email_send_unknown",
                correlation_id=request_id,
                metadata={"error_code": ambiguous_err.code},
            )
            return RunJobResult(
                job_id=job.id,
                inquiry_id=inquiry_locked.id,
                job_status=job.status,
                inquiry_status=inquiry_locked.status,
                outcome=ambiguous_err.outcome,
                score=None,
                tier=None,
            )

        if permanent_err is not None:
            job.status = JobStatus.DEAD.value
            job.lease_token = None
            job.leased_until = None
            job.last_error_code = permanent_err.code
            job.outcome = permanent_err.outcome
            job.updated_at = now
            inquiry_locked.status = InquiryStatus.FAILED.value
            inquiry_locked.updated_at = now
            record_audit_event(
                session,
                inquiry_id=inquiry_locked.id,
                job_id=job.id,
                actor_type=ActorType.SYSTEM.value,
                actor_id="dispatcher",
                event_type="email_send_failed_permanent",
                correlation_id=request_id,
                metadata={"error_code": permanent_err.code, "outcome": permanent_err.outcome},
            )
            return RunJobResult(
                job_id=job.id,
                inquiry_id=inquiry_locked.id,
                job_status=job.status,
                inquiry_status=inquiry_locked.status,
                outcome=permanent_err.outcome,
                score=None,
                tier=None,
            )

        raise ServiceUnavailableError("Email send produced no outcome.")


def run_leased_job(
    session: Session,
    *,
    settings: Settings,
    job_id: uuid.UUID,
    lease_token: uuid.UUID,
    request_id: str,
    llm_adapter: LlmAdapter | None = None,
    hubspot_adapter: HubSpotAdapter | None = None,
    email_adapter: EmailAdapter | None = None,
) -> RunJobResult:
    """Validate lease, dispatch bounded job execution, and fence completion."""
    try:
        if session.in_transaction():
            session.rollback()

        with session.begin():
            existing = session.get(Job, job_id)
            if existing is None:
                raise NotFoundError("Job not found.")
            job_kind = existing.kind

        if job_kind == JobKind.QUALIFY.value:
            return _run_qualify_job(
                session,
                settings=settings,
                job_id=job_id,
                lease_token=lease_token,
                request_id=request_id,
                llm_adapter=llm_adapter,
            )
        if job_kind == JobKind.CRM_SYNC.value:
            return _run_crm_sync_job(
                session,
                settings=settings,
                job_id=job_id,
                lease_token=lease_token,
                request_id=request_id,
                hubspot_adapter=hubspot_adapter,
            )
        if job_kind == JobKind.EMAIL_SEND.value:
            return _run_email_send_job(
                session,
                settings=settings,
                job_id=job_id,
                lease_token=lease_token,
                request_id=request_id,
                email_adapter=email_adapter,
            )
        raise DomainValidationError(
            f"Job kind '{job_kind}' is not enabled.",
            code="UNSUPPORTED_JOB_KIND",
        )
    except (ConflictError, DomainValidationError, NotFoundError, ServiceUnavailableError):
        raise
    except SQLAlchemyError as exc:
        logger.error("run_job_db_failure", extra={"error_class": type(exc).__name__})
        if session.in_transaction():
            session.rollback()
        raise ServiceUnavailableError(
            "Database is unavailable.",
            code="DATABASE_UNAVAILABLE",
        ) from exc


def recover_expired_leases(
    session: Session,
    *,
    settings: Settings,
    request_id: str,
) -> int:
    """Recover expired qualify, crm_sync, and email_send leases safely."""
    recovered = 0
    if session.in_transaction():
        session.rollback()

    with session.begin():
        now = datetime.now(UTC)
        expired_jobs = list(
            session.scalars(
                select(Job)
                .where(
                    Job.kind.in_(
                        [
                            JobKind.QUALIFY.value,
                            JobKind.CRM_SYNC.value,
                            JobKind.EMAIL_SEND.value,
                        ]
                    ),
                    Job.status.in_([JobStatus.LEASED.value, JobStatus.SENDING.value]),
                    Job.leased_until <= now,
                )
                .with_for_update(skip_locked=True)
            )
        )
        icp_config: dict[str, Any] | None = None
        for job in expired_jobs:
            inquiry = session.scalar(
                select(Inquiry).where(Inquiry.id == job.inquiry_id).with_for_update()
            )
            if inquiry is None:
                continue

            previous_status = job.status
            job.lease_token = None
            job.leased_until = None
            job.updated_at = now

            if job.kind == JobKind.EMAIL_SEND.value:
                if previous_status == JobStatus.SENDING.value:
                    job.status = JobStatus.UNKNOWN.value
                    job.last_error_code = "LEASE_EXPIRED_SENDING"
                    job.outcome = "unknown_send_ambiguous"
                    record_audit_event(
                        session,
                        inquiry_id=inquiry.id,
                        job_id=job.id,
                        actor_type=ActorType.SYSTEM.value,
                        actor_id="maintenance",
                        event_type="email_send_unknown_lease_expired",
                        correlation_id=request_id,
                        metadata={"attempts": job.attempts},
                    )
                elif job.attempts < job.max_attempts:
                    job.status = JobStatus.RETRY_WAIT.value
                    job.run_after = now
                    job.last_error_code = "LEASE_EXPIRED"
                    job.outcome = "lease_recovered_retry"
                    record_audit_event(
                        session,
                        inquiry_id=inquiry.id,
                        job_id=job.id,
                        actor_type=ActorType.SYSTEM.value,
                        actor_id="maintenance",
                        event_type="email_send_lease_recovered",
                        correlation_id=request_id,
                        metadata={"attempts": job.attempts},
                    )
                else:
                    job.status = JobStatus.DEAD.value
                    job.last_error_code = "LEASE_EXPIRED"
                    job.outcome = "retries_exhausted"
                    inquiry.status = InquiryStatus.FAILED.value
                    inquiry.updated_at = now
                    record_audit_event(
                        session,
                        inquiry_id=inquiry.id,
                        job_id=job.id,
                        actor_type=ActorType.SYSTEM.value,
                        actor_id="maintenance",
                        event_type="email_send_dead",
                        correlation_id=request_id,
                        metadata={"attempts": job.attempts, "error_code": "LEASE_EXPIRED"},
                    )
                recovered += 1
                continue

            if job.kind == JobKind.CRM_SYNC.value:
                if previous_status == JobStatus.SENDING.value:
                    # Possible CRM write occurred before crash/timeout: reconcile first.
                    job.status = JobStatus.UNKNOWN.value
                    job.last_error_code = "LEASE_EXPIRED_SENDING"
                    job.outcome = "requires_reconciliation"
                    record_audit_event(
                        session,
                        inquiry_id=inquiry.id,
                        job_id=job.id,
                        actor_type=ActorType.SYSTEM.value,
                        actor_id="maintenance",
                        event_type="crm_sync_unknown_lease_expired",
                        correlation_id=request_id,
                        metadata={"attempts": job.attempts},
                    )
                elif job.attempts < job.max_attempts:
                    job.status = JobStatus.RETRY_WAIT.value
                    job.run_after = now
                    job.last_error_code = "LEASE_EXPIRED"
                    job.outcome = "lease_recovered_retry"
                    record_audit_event(
                        session,
                        inquiry_id=inquiry.id,
                        job_id=job.id,
                        actor_type=ActorType.SYSTEM.value,
                        actor_id="maintenance",
                        event_type="crm_sync_lease_recovered",
                        correlation_id=request_id,
                        metadata={"attempts": job.attempts},
                    )
                else:
                    job.status = JobStatus.DEAD.value
                    job.last_error_code = "LEASE_EXPIRED"
                    job.outcome = "retries_exhausted"
                    _cancel_dependent_email_jobs(
                        session, approval_id=job.approval_id, outcome="crm_failed", now=now
                    )
                    inquiry.status = InquiryStatus.FAILED.value
                    inquiry.updated_at = now
                recovered += 1
                continue

            job.last_error_code = "LEASE_EXPIRED"
            if job.attempts < job.max_attempts:
                job.status = JobStatus.RETRY_WAIT.value
                job.run_after = now
                job.outcome = "lease_recovered_retry"
                if inquiry.status == InquiryStatus.PROCESSING.value:
                    inquiry.status = InquiryStatus.QUEUED.value
                    inquiry.updated_at = now
                record_audit_event(
                    session,
                    inquiry_id=inquiry.id,
                    job_id=job.id,
                    actor_type=ActorType.SYSTEM.value,
                    actor_id="maintenance",
                    event_type="qualify_lease_recovered",
                    correlation_id=request_id,
                    metadata={"attempts": job.attempts},
                )
            else:
                if icp_config is None:
                    icp_config = _ensure_icp_version(session, settings, "ICP-001")
                contact = session.get(Contact, inquiry.contact_id)
                fallback = build_manual_fallback_outcome(
                    contact_email=(contact.email_normalized if contact else None) or "",
                    contact_name=contact.display_name if contact else None,
                    contact_company=contact.company if contact else None,
                    communication_permission=(
                        contact.communication_permission if contact else "unknown"
                    ),
                    suppressed=contact.suppressed if contact else False,
                    source=inquiry.source,
                    icp_config=icp_config,
                    flags=["llm_exhausted_manual_fallback", "lease_expired"],
                    outcome_label="manual_fallback_created",
                )
                _persist_assessment_for_revision(
                    session,
                    inquiry_id=inquiry.id,
                    revision=job.revision,
                    outcome=fallback,
                )
                inquiry.status = InquiryStatus.NEEDS_REVIEW.value
                inquiry.review_ready_at = now
                inquiry.updated_at = now
                job.status = JobStatus.DEAD.value
                job.outcome = fallback.outcome
                record_audit_event(
                    session,
                    inquiry_id=inquiry.id,
                    job_id=job.id,
                    actor_type=ActorType.SYSTEM.value,
                    actor_id="maintenance",
                    event_type="qualify_fallback_manual_review",
                    correlation_id=request_id,
                    metadata={"attempts": job.attempts, "error_code": "LEASE_EXPIRED"},
                )
            recovered += 1
    return recovered


def recover_expired_qualify_leases(
    session: Session,
    *,
    settings: Settings,
    request_id: str,
) -> int:
    """Backward-compatible wrapper for recovering expired qualify and CRM leases."""
    return recover_expired_leases(session, settings=settings, request_id=request_id)


def reconcile_job(
    session: Session,
    *,
    settings: Settings,
    job_id: uuid.UUID,
    admin: AuthenticatedReviewer,
    req: ReconcileJobRequest,
    request_id: str,
) -> ReconcileJobResult:
    """Admin reconciliation of unknown/dead/retry_wait jobs preserving history and keys."""
    reason = req.reason.strip()
    if not reason:
        raise DomainValidationError("Reconciliation reason is required.", code="REASON_REQUIRED")

    try:
        if session.in_transaction():
            session.rollback()

        with session.begin():
            job = session.scalar(
                select(Job)
                .where(Job.id == job_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if job is None:
                raise NotFoundError("Job not found.")

            inquiry = session.scalar(
                select(Inquiry)
                .where(Inquiry.id == job.inquiry_id)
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

            if job.status in (JobStatus.LEASED.value, JobStatus.SENDING.value):
                raise ConflictError(
                    "Cannot reconcile an actively leased or sending job.",
                    code="JOB_IN_FLIGHT",
                )
            if job.status in (JobStatus.SUCCEEDED.value, JobStatus.CANCELLED.value):
                raise ConflictError(
                    f"Job in terminal status '{job.status}' cannot be reconciled.",
                    code="JOB_ALREADY_TERMINAL",
                )

            now = datetime.now(UTC)
            approval = (
                session.scalar(
                    select(Approval).where(Approval.id == job.approval_id).with_for_update()
                )
                if job.approval_id is not None
                else None
            )

            if req.action == "confirm_succeeded":
                if job.kind in (JobKind.CRM_SYNC.value, JobKind.EMAIL_SEND.value):
                    if req.provider_reference and req.provider_reference.strip():
                        job.provider_reference = req.provider_reference.strip()
                    elif not job.provider_reference:
                        raise DomainValidationError(
                            "provider_reference is required to confirm external job success.",
                            code="PROVIDER_REFERENCE_REQUIRED",
                        )
                if job.kind == JobKind.CRM_SYNC.value and req.hubspot_id and req.hubspot_id.strip():
                    contact.hubspot_id = req.hubspot_id.strip()
                    contact.updated_at = now

                job.status = JobStatus.SUCCEEDED.value
                job.last_error_code = None
                job.outcome = "reconciled_succeeded"
                job.updated_at = now

                if job.kind == JobKind.CRM_SYNC.value:
                    pending_email = session.scalar(
                        select(Job).where(
                            Job.approval_id == job.approval_id,
                            Job.kind == JobKind.EMAIL_SEND.value,
                            Job.status != JobStatus.CANCELLED.value,
                        )
                    )
                    inquiry.status = (
                        InquiryStatus.CRM_SYNCED.value
                        if pending_email is not None
                        else InquiryStatus.COMPLETED.value
                    )
                elif job.kind == JobKind.EMAIL_SEND.value:
                    inquiry.status = InquiryStatus.COMPLETED.value
                inquiry.updated_at = now

            elif req.action == "confirm_failed":
                job.status = JobStatus.DEAD.value
                job.outcome = "reconciled_failed"
                job.updated_at = now
                if job.kind == JobKind.CRM_SYNC.value:
                    _cancel_dependent_email_jobs(
                        session, approval_id=job.approval_id, outcome="crm_failed", now=now
                    )
                inquiry.status = InquiryStatus.FAILED.value
                inquiry.updated_at = now

            elif req.action == "retry_now":
                if job.kind in (JobKind.CRM_SYNC.value, JobKind.EMAIL_SEND.value):
                    if not is_approval_currently_valid(approval, contact, now=now):
                        raise ConflictError(
                            "Approval is expired, revoked, or contact is suppressed; "
                            "reopen review instead.",
                            code="APPROVAL_INVALID_FOR_RETRY",
                        )
                    if job.kind == JobKind.CRM_SYNC.value:
                        inquiry.status = InquiryStatus.APPROVED.value
                        inquiry.updated_at = now
                        if (
                            approval is not None
                            and approval.approve_email
                            and contact.communication_permission == "allowed"
                        ):
                            cancelled_emails = list(
                                session.scalars(
                                    select(Job)
                                    .where(
                                        Job.approval_id == approval.id,
                                        Job.kind == JobKind.EMAIL_SEND.value,
                                        Job.status == JobStatus.CANCELLED.value,
                                        Job.outcome == "crm_failed",
                                    )
                                    .with_for_update()
                                )
                            )
                            for dep_email in cancelled_emails:
                                dep_email.status = JobStatus.QUEUED.value
                                dep_email.outcome = None
                                dep_email.run_after = now
                                dep_email.updated_at = now
                    elif job.kind == JobKind.EMAIL_SEND.value:
                        if (
                            approval is None
                            or not approval.approve_email
                            or contact.communication_permission != "allowed"
                        ):
                            raise ConflictError(
                                "Contact communication permission or email approval is not active.",
                                code="EMAIL_NOT_AUTHORIZED",
                            )
                        crm_dep = session.get(Job, job.depends_on) if job.depends_on else None
                        if crm_dep is None or crm_dep.status != JobStatus.SUCCEEDED.value:
                            raise ConflictError(
                                "CRM sync dependency must succeed before replaying email send.",
                                code="CRM_DEPENDENCY_NOT_SUCCEEDED",
                            )
                        inquiry.status = InquiryStatus.CRM_SYNCED.value
                        inquiry.updated_at = now
                else:
                    inquiry.status = InquiryStatus.QUEUED.value
                    inquiry.updated_at = now

                # Preserve attempt history and original action_key.
                if job.attempts >= job.max_attempts:
                    job.max_attempts = job.attempts + 1
                job.status = JobStatus.QUEUED.value
                job.run_after = now
                job.outcome = "admin_replay_queued"
                job.updated_at = now

            elif req.action == "reopen_review":
                if contact.erased_at is not None:
                    raise ConflictError(
                        "Cannot reopen review for erased contact.", code="CONTACT_ERASED"
                    )

                if job.status in (
                    JobStatus.UNKNOWN.value,
                    JobStatus.RETRY_WAIT.value,
                    JobStatus.QUEUED.value,
                ):
                    job.status = JobStatus.CANCELLED.value
                    job.outcome = "reopened_for_review"
                    job.updated_at = now
                _cancel_dependent_email_jobs(
                    session, approval_id=job.approval_id, outcome="reopened_for_review", now=now
                )

                old_assessment = session.scalar(
                    select(Assessment).where(
                        Assessment.inquiry_id == inquiry.id,
                        Assessment.revision == inquiry.revision,
                    )
                )
                new_revision = inquiry.revision + 1
                if old_assessment is not None:
                    existing_flags = list(old_assessment.flags or [])
                    if "reopened_for_review" not in existing_flags:
                        existing_flags.append("reopened_for_review")
                    session.add(
                        Assessment(
                            inquiry_id=inquiry.id,
                            revision=new_revision,
                            rubric_version=old_assessment.rubric_version,
                            model_id=old_assessment.model_id,
                            prompt_version=old_assessment.prompt_version,
                            facts=old_assessment.facts,
                            evidence=old_assessment.evidence,
                            score_parts=old_assessment.score_parts,
                            score=old_assessment.score,
                            tier=old_assessment.tier,
                            flags=existing_flags[:20],
                            proposed_payload=old_assessment.proposed_payload,
                            edited_by=admin.reviewer_id,
                        )
                    )
                else:
                    _ensure_icp_version(session, settings, "ICP-001")
                    fallback = build_manual_fallback_outcome(
                        contact_email=contact.email_normalized or "",
                        contact_name=contact.display_name,
                        contact_company=contact.company,
                        communication_permission=contact.communication_permission,
                        suppressed=contact.suppressed,
                        source=inquiry.source,
                        icp_config=_ensure_icp_version(session, settings, "ICP-001"),
                        flags=["reopened_for_review"],
                    )
                    _persist_assessment_for_revision(
                        session, inquiry_id=inquiry.id, revision=new_revision, outcome=fallback
                    )
                inquiry.revision = new_revision
                inquiry.status = InquiryStatus.NEEDS_REVIEW.value
                inquiry.updated_at = now

            record_audit_event(
                session,
                inquiry_id=inquiry.id,
                job_id=job.id,
                actor_type=ActorType.ADMIN.value,
                actor_id=str(admin.reviewer_id),
                event_type=f"job_reconciled_{req.action}",
                correlation_id=request_id,
                metadata={
                    "action_key": job.action_key,
                    "job_status": job.status,
                    "inquiry_status": inquiry.status,
                    "inquiry_revision": inquiry.revision,
                    "reason": reason[:200],
                },
            )

            return ReconcileJobResult(
                job_id=job.id,
                inquiry_id=inquiry.id,
                job_status=job.status,
                inquiry_status=inquiry.status,
                inquiry_revision=inquiry.revision,
                action_key=job.action_key,
                outcome=job.outcome or req.action,
            )
    except (ConflictError, DomainValidationError, NotFoundError):
        raise
    except SQLAlchemyError as exc:
        logger.error("reconcile_job_db_failure", extra={"error_class": type(exc).__name__})
        if session.in_transaction():
            session.rollback()
        raise ServiceUnavailableError(
            "Database is unavailable.",
            code="DATABASE_UNAVAILABLE",
        ) from exc
