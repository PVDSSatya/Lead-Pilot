"""Privacy controls: contact suppression, data export, erasure (T23), and retention purge."""

from __future__ import annotations

import hashlib
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.auth import AuthenticatedReviewer
from app.config import Settings
from app.db.models import Approval, Assessment, AuditEvent, Contact, Inquiry, Job
from app.db.repositories import record_audit_event
from app.domain.errors import DomainValidationError, NotFoundError, ServiceUnavailableError
from app.domain.states import ActorType, CommunicationPermission, InquiryStatus, JobKind, JobStatus

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class SuppressContactResult:
    contact_id: uuid.UUID
    suppressed: bool
    communication_permission: str
    cancelled_job_ids: list[uuid.UUID]


@dataclass(frozen=True, slots=True)
class EraseContactResult:
    contact_id: uuid.UUID
    erased_at: datetime
    suppressed: bool
    cancelled_job_ids: list[uuid.UUID]
    inquiries_minimized: int
    external_cleanup_required: bool


@dataclass(frozen=True, slots=True)
class ContactExportResult:
    contact_id: uuid.UUID
    email_normalized: str | None
    display_name: str | None
    company: str | None
    hubspot_id: str | None
    communication_permission: str
    suppressed: bool
    erased_at: datetime | None
    created_at: datetime
    inquiries: list[dict[str, Any]]


@dataclass(frozen=True, slots=True)
class RetentionSweepResult:
    purged_raw_inquiries: int
    purged_audit_events: int
    raw_cutoff_utc: datetime
    audit_cutoff_utc: datetime


def _acquire_contact_lock(session: Session, contact_id: uuid.UUID) -> None:
    digest = hashlib.sha256(str(contact_id).encode("utf-8")).digest()[:8]
    lock_key = int.from_bytes(digest, byteorder="big", signed=True)
    session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_key})


def suppress_contact(
    session: Session,
    *,
    contact_id: uuid.UUID,
    admin: AuthenticatedReviewer,
    reason: str,
    request_id: str,
) -> SuppressContactResult:
    """Suppress a contact and atomically cancel any unsent email_send jobs."""
    clean_reason = reason.strip()
    if not clean_reason:
        raise DomainValidationError("Suppression reason is required.", code="REASON_REQUIRED")

    try:
        if session.in_transaction():
            session.rollback()

        with session.begin():
            contact = session.scalar(
                select(Contact)
                .where(Contact.id == contact_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if contact is None:
                raise NotFoundError("Contact not found.")

            _acquire_contact_lock(session, contact.id)
            now = datetime.now(UTC)
            contact.suppressed = True
            contact.communication_permission = CommunicationPermission.DENIED.value
            contact.updated_at = now

            unsent_emails = list(
                session.scalars(
                    select(Job)
                    .join(Inquiry, Inquiry.id == Job.inquiry_id)
                    .where(
                        Inquiry.contact_id == contact.id,
                        Job.kind == JobKind.EMAIL_SEND.value,
                        Job.status.in_([JobStatus.QUEUED.value, JobStatus.RETRY_WAIT.value]),
                    )
                    .with_for_update(of=Job)
                )
            )
            cancelled_ids: list[uuid.UUID] = []
            for job in unsent_emails:
                job.status = JobStatus.CANCELLED.value
                job.lease_token = None
                job.leased_until = None
                job.last_error_code = "CONTACT_SUPPRESSED"
                job.outcome = "cancelled_suppressed"
                job.updated_at = now
                cancelled_ids.append(job.id)
                record_audit_event(
                    session,
                    inquiry_id=job.inquiry_id,
                    job_id=job.id,
                    actor_type=ActorType.ADMIN.value,
                    actor_id=str(admin.reviewer_id),
                    event_type="email_send_cancelled_suppressed",
                    correlation_id=request_id,
                    metadata={"contact_id": str(contact.id), "reason": clean_reason[:200]},
                )

            record_audit_event(
                session,
                actor_type=ActorType.ADMIN.value,
                actor_id=str(admin.reviewer_id),
                event_type="contact_suppressed",
                correlation_id=request_id,
                metadata={
                    "contact_id": str(contact.id),
                    "cancelled_job_count": len(cancelled_ids),
                    "reason": clean_reason[:200],
                },
            )

            return SuppressContactResult(
                contact_id=contact.id,
                suppressed=contact.suppressed,
                communication_permission=contact.communication_permission,
                cancelled_job_ids=cancelled_ids,
            )
    except (DomainValidationError, NotFoundError):
        raise
    except SQLAlchemyError as exc:
        logger.error("suppress_contact_db_failure", extra={"error_class": type(exc).__name__})
        if session.in_transaction():
            session.rollback()
        raise ServiceUnavailableError(
            "Database is unavailable.", code="DATABASE_UNAVAILABLE"
        ) from exc


def export_contact_data(
    session: Session,
    *,
    contact_id: uuid.UUID,
    admin: AuthenticatedReviewer,
    request_id: str,
) -> ContactExportResult:
    """Export all stored contact, inquiry, assessment, and job data for admin privacy requests."""
    try:
        if session.in_transaction():
            session.rollback()

        with session.begin():
            contact = session.get(Contact, contact_id)
            if contact is None:
                raise NotFoundError("Contact not found.")

            inquiries = list(
                session.scalars(
                    select(Inquiry)
                    .where(Inquiry.contact_id == contact.id)
                    .order_by(Inquiry.received_at.asc())
                )
            )
            inquiry_ids = [inq.id for inq in inquiries]
            assessments_by_inq: dict[uuid.UUID, list[dict[str, Any]]] = {
                iid: [] for iid in inquiry_ids
            }
            jobs_by_inq: dict[uuid.UUID, list[dict[str, Any]]] = {iid: [] for iid in inquiry_ids}

            if inquiry_ids:
                for ass in session.scalars(
                    select(Assessment)
                    .where(Assessment.inquiry_id.in_(inquiry_ids))
                    .order_by(Assessment.revision.asc())
                ):
                    assessments_by_inq[ass.inquiry_id].append(
                        {
                            "revision": ass.revision,
                            "rubric_version": ass.rubric_version,
                            "score": ass.score,
                            "tier": ass.tier,
                            "flags": ass.flags,
                            "created_at": ass.created_at.isoformat(),
                        }
                    )
                for j in session.scalars(
                    select(Job)
                    .where(Job.inquiry_id.in_(inquiry_ids))
                    .order_by(Job.created_at.asc())
                ):
                    jobs_by_inq[j.inquiry_id].append(
                        {
                            "id": str(j.id),
                            "kind": j.kind,
                            "status": j.status,
                            "outcome": j.outcome,
                            "provider_reference": j.provider_reference,
                        }
                    )

            inq_payload = [
                {
                    "id": str(inq.id),
                    "source": inq.source,
                    "source_event_id": inq.source_event_id,
                    "status": inq.status,
                    "revision": inq.revision,
                    "privacy_notice_version": inq.privacy_notice_version,
                    "received_at": inq.received_at.isoformat(),
                    "raw_payload": inq.raw_payload,
                    "assessments": assessments_by_inq.get(inq.id, []),
                    "jobs": jobs_by_inq.get(inq.id, []),
                }
                for inq in inquiries
            ]

            record_audit_event(
                session,
                actor_type=admin.role.value,
                actor_id=str(admin.reviewer_id),
                event_type="contact_data_exported",
                correlation_id=request_id,
                metadata={"contact_id": str(contact.id), "inquiry_count": len(inq_payload)},
            )

            return ContactExportResult(
                contact_id=contact.id,
                email_normalized=contact.email_normalized,
                display_name=contact.display_name,
                company=contact.company,
                hubspot_id=contact.hubspot_id,
                communication_permission=contact.communication_permission,
                suppressed=contact.suppressed,
                erased_at=contact.erased_at,
                created_at=contact.created_at,
                inquiries=inq_payload,
            )
    except NotFoundError:
        raise
    except SQLAlchemyError as exc:
        logger.error("export_contact_db_failure", extra={"error_class": type(exc).__name__})
        if session.in_transaction():
            session.rollback()
        raise ServiceUnavailableError(
            "Database is unavailable.", code="DATABASE_UNAVAILABLE"
        ) from exc


def erase_contact_data(
    session: Session,
    *,
    contact_id: uuid.UUID,
    admin: AuthenticatedReviewer,
    reason: str,
    request_id: str,
) -> EraseContactResult:
    """Cancel pending jobs, wipe PII fields on contact/inquiries/snapshots, and keep tombstone."""
    clean_reason = reason.strip()
    if not clean_reason:
        raise DomainValidationError("Erasure reason is required.", code="REASON_REQUIRED")

    try:
        if session.in_transaction():
            session.rollback()

        with session.begin():
            contact = session.scalar(
                select(Contact)
                .where(Contact.id == contact_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if contact is None:
                raise NotFoundError("Contact not found.")

            _acquire_contact_lock(session, contact.id)
            now = datetime.now(UTC)
            had_external_crm = contact.hubspot_id is not None

            contact.email_normalized = None
            contact.display_name = None
            contact.company = None
            contact.hubspot_id = None
            contact.suppressed = True
            contact.communication_permission = CommunicationPermission.DENIED.value
            if contact.erased_at is None:
                contact.erased_at = now
            contact.updated_at = now

            inquiries = list(
                session.scalars(
                    select(Inquiry).where(Inquiry.contact_id == contact.id).with_for_update()
                )
            )
            inquiry_ids = [inq.id for inq in inquiries]
            cancelled_job_ids: list[uuid.UUID] = []

            if inquiry_ids:
                unsent_jobs = list(
                    session.scalars(
                        select(Job)
                        .where(
                            Job.inquiry_id.in_(inquiry_ids),
                            Job.status.in_([JobStatus.QUEUED.value, JobStatus.RETRY_WAIT.value]),
                        )
                        .with_for_update()
                    )
                )
                for job in unsent_jobs:
                    job.status = JobStatus.CANCELLED.value
                    job.lease_token = None
                    job.leased_until = None
                    job.last_error_code = "CONTACT_ERASED"
                    job.outcome = "contact_erased"
                    job.updated_at = now
                    cancelled_job_ids.append(job.id)

                for all_job in session.scalars(
                    select(Job).where(Job.inquiry_id.in_(inquiry_ids)).with_for_update()
                ):
                    if all_job.payload is not None:
                        all_job.payload = {"erased": True}
                        all_job.updated_at = now

                for ass in session.scalars(
                    select(Assessment)
                    .where(Assessment.inquiry_id.in_(inquiry_ids))
                    .with_for_update()
                ):
                    ass.evidence = []
                    if ass.proposed_payload is not None:
                        ass.proposed_payload = {"erased": True}

                for appr in session.scalars(
                    select(Approval).where(Approval.inquiry_id.in_(inquiry_ids)).with_for_update()
                ):
                    if appr.snapshot is not None:
                        appr.snapshot = {"erased": True}

                non_terminal = {
                    InquiryStatus.RECEIVED.value,
                    InquiryStatus.QUEUED.value,
                    InquiryStatus.PROCESSING.value,
                    InquiryStatus.NEEDS_REVIEW.value,
                    InquiryStatus.PENDING_REVIEW.value,
                    InquiryStatus.APPROVED.value,
                }
                for inq in inquiries:
                    inq.raw_payload = None
                    if inq.status in non_terminal:
                        inq.status = InquiryStatus.EXPIRED.value
                    inq.updated_at = now

            record_audit_event(
                session,
                actor_type=admin.role.value,
                actor_id=str(admin.reviewer_id),
                event_type="contact_erased",
                correlation_id=request_id,
                metadata={
                    "contact_id": str(contact.id),
                    "cancelled_job_count": len(cancelled_job_ids),
                    "inquiries_minimized": len(inquiries),
                    "external_cleanup_required": had_external_crm,
                    "reason": clean_reason[:200],
                },
            )

            return EraseContactResult(
                contact_id=contact.id,
                erased_at=contact.erased_at,
                suppressed=contact.suppressed,
                cancelled_job_ids=cancelled_job_ids,
                inquiries_minimized=len(inquiries),
                external_cleanup_required=had_external_crm,
            )
    except (DomainValidationError, NotFoundError):
        raise
    except SQLAlchemyError as exc:
        logger.error("erase_contact_db_failure", extra={"error_class": type(exc).__name__})
        if session.in_transaction():
            session.rollback()
        raise ServiceUnavailableError(
            "Database is unavailable.", code="DATABASE_UNAVAILABLE"
        ) from exc


def purge_expired_retention_data(
    session: Session,
    *,
    settings: Settings,
    request_id: str,
    raw_retention_days: int | None = None,
    audit_retention_days: int | None = None,
    actor_type: str = ActorType.SYSTEM.value,
    actor_id: str = "maintenance",
) -> RetentionSweepResult:
    """Purge raw inquiry payloads past raw retention and old audit metadata past audit retention."""
    raw_days = raw_retention_days or settings.raw_data_retention_days
    audit_days = audit_retention_days or settings.audit_retention_days
    if audit_days < raw_days:
        raise DomainValidationError(
            "AUDIT_RETENTION_DAYS must be >= RAW_DATA_RETENTION_DAYS.",
            code="INVALID_RETENTION_POLICY",
        )

    now = datetime.now(UTC)
    raw_cutoff = now - timedelta(days=raw_days)
    audit_cutoff = now - timedelta(days=audit_days)

    terminal_statuses = [
        InquiryStatus.INVALID.value,
        InquiryStatus.QUARANTINED.value,
        InquiryStatus.REJECTED.value,
        InquiryStatus.EXPIRED.value,
        InquiryStatus.CRM_SYNCED.value,
        InquiryStatus.COMPLETED.value,
        InquiryStatus.FAILED.value,
    ]
    expired_raw_inquiries = list(
        session.scalars(
            select(Inquiry)
            .where(
                Inquiry.received_at < raw_cutoff,
                Inquiry.raw_payload.is_not(None),
                Inquiry.status.in_(terminal_statuses),
            )
            .with_for_update()
        )
    )
    for inq in expired_raw_inquiries:
        inq.raw_payload = None
        inq.updated_at = now

    audit_del = session.execute(delete(AuditEvent).where(AuditEvent.created_at < audit_cutoff))
    purged_audit = int(getattr(audit_del, "rowcount", 0) or 0)

    if expired_raw_inquiries or purged_audit or raw_retention_days or audit_retention_days:
        record_audit_event(
            session,
            actor_type=actor_type,
            actor_id=actor_id,
            event_type="retention_sweep_executed",
            correlation_id=request_id,
            metadata={
                "purged_raw_inquiries": len(expired_raw_inquiries),
                "purged_audit_events": purged_audit,
                "raw_retention_days": raw_days,
                "audit_retention_days": audit_days,
            },
        )

    return RetentionSweepResult(
        purged_raw_inquiries=len(expired_raw_inquiries),
        purged_audit_events=purged_audit,
        raw_cutoff_utc=raw_cutoff,
        audit_cutoff_utc=audit_cutoff,
    )
