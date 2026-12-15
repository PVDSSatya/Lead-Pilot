"""Maintenance sweep, retention purge, alert thresholds, and workflow error digest services."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.adapters.alerts import AlertAdapter, build_alert_adapter
from app.config import Settings
from app.db.models import Inquiry, Job
from app.db.repositories import record_audit_event
from app.domain.errors import ServiceUnavailableError
from app.domain.states import ActorType, InquiryStatus, JobStatus
from app.services.approvals import expire_stale_approvals_and_jobs
from app.services.dispatcher import recover_expired_leases
from app.services.privacy import purge_expired_retention_data

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class MaintenanceResult:
    expired_approvals: int
    recovered_leases: int
    unknown_jobs_count: int
    stale_due_jobs_count: int
    purged_raw_inquiries: int
    purged_audit_events: int
    alerts: list[str]
    counts_summary: dict[str, int]


def run_maintenance(
    session: Session,
    *,
    settings: Settings,
    run_retention: bool,
    include_digest: bool,
    request_id: str,
    alert_adapter: AlertAdapter | None = None,
) -> MaintenanceResult:
    """Expire stale approvals, recover leases, purge retention if requested, and flag alerts."""
    try:
        expired_approvals = expire_stale_approvals_and_jobs(session, request_id=request_id)
        recovered_leases = recover_expired_leases(session, settings=settings, request_id=request_id)

        with session.begin():
            now = datetime.now(UTC)
            stale_cutoff = now - timedelta(minutes=5)

            purged_raw = 0
            purged_audit = 0
            if run_retention:
                ret = purge_expired_retention_data(
                    session,
                    settings=settings,
                    request_id=request_id,
                    actor_type=ActorType.SYSTEM.value,
                    actor_id="maintenance",
                )
                purged_raw = ret.purged_raw_inquiries
                purged_audit = ret.purged_audit_events

            unknown_jobs_count = int(
                session.scalar(
                    select(func.count())
                    .select_from(Job)
                    .where(Job.status == JobStatus.UNKNOWN.value)
                )
                or 0
            )
            stale_due_jobs_count = int(
                session.scalar(
                    select(func.count())
                    .select_from(Job)
                    .where(
                        Job.status.in_([JobStatus.QUEUED.value, JobStatus.RETRY_WAIT.value]),
                        Job.run_after <= stale_cutoff,
                    )
                )
                or 0
            )

            alerts: list[str] = []
            if unknown_jobs_count > 0:
                alerts.append(f"unknown_jobs_present:{unknown_jobs_count}")
            if stale_due_jobs_count > 0:
                alerts.append(f"stale_due_jobs_over_5m:{stale_due_jobs_count}")

            counts_summary: dict[str, int] = {}
            if include_digest:
                rows = session.execute(
                    select(Inquiry.status, func.count()).group_by(Inquiry.status)
                ).all()
                counts_summary = {str(status): int(cnt) for status, cnt in rows}
                counts_summary["total_inquiries"] = sum(counts_summary.values())
                counts_summary["unknown_jobs"] = unknown_jobs_count
                counts_summary["stale_due_jobs"] = stale_due_jobs_count
                counts_summary.setdefault(InquiryStatus.PENDING_REVIEW.value, 0)
                counts_summary.setdefault(InquiryStatus.NEEDS_REVIEW.value, 0)

            if run_retention or expired_approvals > 0 or recovered_leases > 0 or alerts:
                record_audit_event(
                    session,
                    actor_type=ActorType.SYSTEM.value,
                    actor_id="maintenance",
                    event_type="maintenance_sweep",
                    correlation_id=request_id,
                    metadata={
                        "expired_approvals": expired_approvals,
                        "recovered_leases": recovered_leases,
                        "unknown_jobs_count": unknown_jobs_count,
                        "stale_due_jobs_count": stale_due_jobs_count,
                        "purged_raw_inquiries": purged_raw,
                        "purged_audit_events": purged_audit,
                        "alerts": alerts,
                        "include_digest": include_digest,
                    },
                )

            result = MaintenanceResult(
                expired_approvals=expired_approvals,
                recovered_leases=recovered_leases,
                unknown_jobs_count=unknown_jobs_count,
                stale_due_jobs_count=stale_due_jobs_count,
                purged_raw_inquiries=purged_raw,
                purged_audit_events=purged_audit,
                alerts=alerts,
                counts_summary=counts_summary,
            )

        # Dispatch external paging webhook OUTSIDE the DB transaction.
        if result.alerts:
            adapter = alert_adapter or build_alert_adapter(settings)
            adapter.send_alert(
                payload={
                    "event_type": "maintenance_threshold_alert",
                    "error_category": ",".join(result.alerts),
                    "alerts": result.alerts,
                    "correlation_id": request_id,
                }
            )
        return result
    except SQLAlchemyError as exc:
        logger.error("maintenance_db_failure", extra={"error_class": type(exc).__name__})
        if session.in_transaction():
            session.rollback()
        raise ServiceUnavailableError(
            "Database is unavailable.",
            code="DATABASE_UNAVAILABLE",
        ) from exc


def record_workflow_alert(
    session: Session,
    *,
    settings: Settings | None = None,
    workflow_id: str,
    execution_id: str | None,
    error_category: str,
    job_id: uuid.UUID | None,
    inquiry_id: uuid.UUID | None,
    timestamp: str | None,
    request_id: str,
    alert_adapter: AlertAdapter | None = None,
) -> int:
    """Persist a redacted workflow error or operator alert event and forward externally."""
    try:
        if session.in_transaction():
            session.rollback()

        with session.begin():
            valid_inquiry_id = (
                inquiry_id
                if inquiry_id is not None and session.get(Inquiry, inquiry_id) is not None
                else None
            )
            valid_job_id = (
                job_id if job_id is not None and session.get(Job, job_id) is not None else None
            )
            event = record_audit_event(
                session,
                inquiry_id=valid_inquiry_id,
                job_id=valid_job_id,
                actor_type=ActorType.SYSTEM.value,
                actor_id="n8n",
                event_type="workflow_alert",
                correlation_id=request_id,
                metadata={
                    "workflow_id": workflow_id[:128],
                    "execution_id": execution_id[:128] if execution_id else None,
                    "error_category": error_category[:128],
                    "reported_timestamp": timestamp[:64] if timestamp else None,
                },
            )
            session.flush()
            event_id = event.id
            logger.warning(
                "n8n_workflow_alert",
                extra={
                    "workflow_id": workflow_id,
                    "execution_id": execution_id,
                    "error_category": error_category,
                },
            )

        if alert_adapter is not None or settings is not None:
            resolved_adapter = alert_adapter or (
                build_alert_adapter(settings) if settings is not None else None
            )
            if resolved_adapter is not None:
                resolved_adapter.send_alert(
                    payload={
                        "event_type": "workflow_alert",
                        "workflow_id": workflow_id,
                        "execution_id": execution_id,
                        "error_category": error_category,
                        "job_id": job_id,
                        "inquiry_id": inquiry_id,
                        "timestamp": timestamp,
                        "correlation_id": request_id,
                    }
                )

        return event_id
    except SQLAlchemyError as exc:
        logger.error("workflow_alert_db_failure", extra={"error_class": type(exc).__name__})
        if session.in_transaction():
            session.rollback()
        raise ServiceUnavailableError(
            "Database is unavailable.",
            code="DATABASE_UNAVAILABLE",
        ) from exc
