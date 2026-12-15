"""Atomic durable lead intake, contact deduplication, replay, and conflict handling."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass

from sqlalchemy import case, func, literal, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import Settings
from app.db.models import AuditEvent, Contact, Inquiry, Job
from app.db.repositories import record_audit_event
from app.domain.errors import (
    ConflictError,
    DomainValidationError,
    ServiceUnavailableError,
)
from app.domain.models import sha256_canonical
from app.domain.states import (
    ActorType,
    CommunicationPermission,
    InquiryStatus,
    JobKind,
    JobStatus,
)
from app.domain.validation import (
    IntakeRequest,
    detect_quarantine_reason,
    is_allowed_source,
)

logger = logging.getLogger(__name__)


class _ConcurrentRaceLost(Exception):
    """Internal rollback signal when a concurrent transaction won the event insert."""


@dataclass(frozen=True, slots=True)
class IntakeResult:
    """Result returned after durable transaction commit."""

    inquiry_id: uuid.UUID
    status: str
    duplicate_event: bool


def record_rejected_intake_audit(
    session: Session,
    *,
    error_code: str,
    invalid_fields: list[str],
    request_id: str,
) -> None:
    """Record a bounded, redacted rejection audit event without storing bad payloads."""
    try:
        if session.in_transaction():
            session.rollback()
        with session.begin():
            record_audit_event(
                session,
                actor_type=ActorType.SOURCE.value,
                actor_id="unvalidated",
                event_type="intake_rejected",
                correlation_id=request_id,
                metadata={
                    "error_code": error_code,
                    "invalid_fields": invalid_fields[:10],
                },
            )
    except SQLAlchemyError as exc:
        logger.warning(
            "intake_rejection_audit_failed",
            extra={"error_class": type(exc).__name__, "error_code": error_code},
        )
        if session.in_transaction():
            session.rollback()


def _record_existing_inquiry_outcome(
    session: Session,
    *,
    existing: Inquiry,
    request_hash: str,
    source: str,
    request_id: str,
) -> IntakeResult | None:
    """Record replay or conflict audit event; return None when payload conflicts."""
    if existing.request_hash == request_hash:
        record_audit_event(
            session,
            inquiry_id=existing.id,
            actor_type=ActorType.SOURCE.value,
            actor_id=source,
            event_type="intake_replayed",
            correlation_id=request_id,
            metadata={"status": existing.status},
        )
        return IntakeResult(
            inquiry_id=existing.id,
            status=existing.status,
            duplicate_event=True,
        )

    record_audit_event(
        session,
        inquiry_id=existing.id,
        actor_type=ActorType.SOURCE.value,
        actor_id=source,
        event_type="intake_conflict",
        correlation_id=request_id,
        metadata={"reason": "changed_payload"},
    )
    return None


def _upsert_contact(
    session: Session,
    *,
    intake: IntakeRequest,
    unsubscribe_quarantine: bool,
) -> uuid.UUID:
    incoming_perm = (
        CommunicationPermission.DENIED.value
        if unsubscribe_quarantine
        else intake.communication_permission.value
    )

    stmt = pg_insert(Contact).values(
        email_normalized=intake.email,
        display_name=intake.name,
        company=intake.company,
        communication_permission=incoming_perm,
        suppressed=unsubscribe_quarantine,
    )

    # Preserve existing suppression and denied permission across new submissions.
    next_permission = case(
        (
            Contact.communication_permission == CommunicationPermission.DENIED.value,
            CommunicationPermission.DENIED.value,
        ),
        (
            literal(incoming_perm) == CommunicationPermission.DENIED.value,
            CommunicationPermission.DENIED.value,
        ),
        (Contact.suppressed.is_(True), Contact.communication_permission),
        (
            Contact.communication_permission == CommunicationPermission.UNKNOWN.value,
            literal(incoming_perm),
        ),
        else_=Contact.communication_permission,
    )

    next_suppressed = literal(True) if unsubscribe_quarantine else Contact.suppressed

    upsert_stmt = stmt.on_conflict_do_update(
        index_elements=[Contact.email_normalized],
        set_={
            "display_name": func.coalesce(stmt.excluded.display_name, Contact.display_name),
            "company": func.coalesce(stmt.excluded.company, Contact.company),
            "communication_permission": next_permission,
            "suppressed": next_suppressed,
            "updated_at": func.now(),
        },
    ).returning(Contact.id)

    contact_id: uuid.UUID = session.execute(upsert_stmt).scalar_one()
    return contact_id


def _lookup_and_resolve_existing(
    session: Session,
    *,
    source: str,
    source_event_id: str,
    request_hash: str,
    request_id: str,
    require_found: bool,
) -> IntakeResult | None:
    """Look up existing source event in its own transaction and resolve replay/conflict."""
    with session.begin():
        existing = session.scalar(
            select(Inquiry).where(
                Inquiry.source == source,
                Inquiry.source_event_id == source_event_id,
            )
        )
        if existing is None:
            if require_found:
                raise ServiceUnavailableError(
                    "Concurrent intake could not be resolved; please retry.",
                    code="DATABASE_UNAVAILABLE",
                )
            return None
        outcome = _record_existing_inquiry_outcome(
            session,
            existing=existing,
            request_hash=request_hash,
            source=source,
            request_id=request_id,
        )

    if outcome is None:
        raise ConflictError(
            "Source event already exists with a different payload.",
            code="DUPLICATE_EVENT_CONFLICT",
        )
    return outcome


def process_intake(
    session: Session,
    *,
    settings: Settings,
    intake: IntakeRequest,
    request_id: str,
) -> IntakeResult:
    """Validate source allowlist, deduplicate contact, and durably capture inquiry."""
    if not is_allowed_source(intake.source, settings.allowed_intake_sources):
        record_rejected_intake_audit(
            session,
            error_code="DISALLOWED_SOURCE",
            invalid_fields=["source"],
            request_id=request_id,
        )
        raise DomainValidationError(
            "Intake source is not permitted.",
            code="DISALLOWED_SOURCE",
        )

    canonical_payload = intake.to_canonical_payload()
    request_hash = sha256_canonical(canonical_payload)
    quarantine_reason = detect_quarantine_reason(intake)
    unsubscribe_quarantine = quarantine_reason == "explicit_unsubscribe_request"

    try:
        if session.in_transaction():
            session.rollback()

        fast_result = _lookup_and_resolve_existing(
            session,
            source=intake.source,
            source_event_id=intake.source_event_id,
            request_hash=request_hash,
            request_id=request_id,
            require_found=False,
        )
        if fast_result is not None:
            return fast_result

        # Atomic contact dedupe + inquiry insert + qualify job + audit write.
        try:
            with session.begin():
                contact_id = _upsert_contact(
                    session,
                    intake=intake,
                    unsubscribe_quarantine=unsubscribe_quarantine,
                )

                target_status = (
                    InquiryStatus.QUARANTINED.value
                    if quarantine_reason is not None
                    else InquiryStatus.QUEUED.value
                )
                inquiry_stmt = (
                    pg_insert(Inquiry)
                    .values(
                        contact_id=contact_id,
                        source=intake.source,
                        source_event_id=intake.source_event_id,
                        request_hash=request_hash,
                        raw_payload=canonical_payload,
                        privacy_notice_version=intake.privacy_notice_version,
                        revision=1,
                        status=target_status,
                    )
                    .on_conflict_do_nothing(
                        index_elements=[Inquiry.source, Inquiry.source_event_id]
                    )
                    .returning(Inquiry.id, Inquiry.status)
                )
                inserted = session.execute(inquiry_stmt).first()

                if inserted is None:
                    # Roll back any incidental contact write cleanly before resolving race.
                    raise _ConcurrentRaceLost()

                inquiry_id, persisted_status = inserted
                if quarantine_reason is None:
                    session.add(
                        Job(
                            inquiry_id=inquiry_id,
                            revision=1,
                            approval_id=None,
                            kind=JobKind.QUALIFY.value,
                            action_key=f"qualify:{inquiry_id}:1",
                            status=JobStatus.QUEUED.value,
                            max_attempts=settings.job_max_attempts,
                        )
                    )
                    record_audit_event(
                        session,
                        inquiry_id=inquiry_id,
                        actor_type=ActorType.SOURCE.value,
                        actor_id=intake.source,
                        event_type="intake_accepted",
                        correlation_id=request_id,
                        metadata={"status": persisted_status, "revision": 1},
                    )
                else:
                    record_audit_event(
                        session,
                        inquiry_id=inquiry_id,
                        actor_type=ActorType.SOURCE.value,
                        actor_id=intake.source,
                        event_type="intake_quarantined",
                        correlation_id=request_id,
                        metadata={"status": persisted_status, "reason": quarantine_reason},
                    )

            return IntakeResult(
                inquiry_id=inquiry_id,
                status=persisted_status,
                duplicate_event=False,
            )
        except _ConcurrentRaceLost:
            race_result = _lookup_and_resolve_existing(
                session,
                source=intake.source,
                source_event_id=intake.source_event_id,
                request_hash=request_hash,
                request_id=request_id,
                require_found=True,
            )
            if race_result is None:
                raise ServiceUnavailableError(
                    "Concurrent intake could not be resolved; please retry.",
                    code="DATABASE_UNAVAILABLE",
                ) from None
            return race_result

    except (ConflictError, DomainValidationError, ServiceUnavailableError):
        raise
    except SQLAlchemyError as exc:
        logger.error("intake_database_failure", extra={"error_class": type(exc).__name__})
        if session.in_transaction():
            session.rollback()
        raise ServiceUnavailableError(
            "Database is unavailable.",
            code="DATABASE_UNAVAILABLE",
        ) from exc


def audit_event_count_for_inquiry(session: Session, inquiry_id: uuid.UUID) -> int:
    """Count audit rows for a given inquiry (helper for verification)."""
    return int(
        session.scalar(
            select(func.count()).select_from(AuditEvent).where(AuditEvent.inquiry_id == inquiry_id)
        )
        or 0
    )
