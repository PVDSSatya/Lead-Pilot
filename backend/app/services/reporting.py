"""Reporting aggregations, latency calculations, job monitoring, and formula-safe CSV export."""

from __future__ import annotations

import csv
import io
import logging
import math
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from statistics import median
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.auth import AuthenticatedReviewer
from app.db.models import Approval, Assessment, AuditEvent, Contact, Inquiry, Job
from app.db.repositories import record_audit_event
from app.domain.errors import ServiceUnavailableError
from app.domain.states import InquiryStatus, JobKind, JobStatus

logger = logging.getLogger(__name__)

_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def sanitize_csv_cell(value: Any) -> str:
    """Neutralize spreadsheet formula prefixes and normalize embedded newlines."""
    if value is None:
        return ""
    text_val = str(value).replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    if not text_val:
        return ""
    stripped = text_val.lstrip()
    if text_val[0] in _FORMULA_PREFIXES or (stripped and stripped[0] in _FORMULA_PREFIXES):
        return "'" + text_val
    return text_val


@dataclass(frozen=True, slots=True)
class ReportMetricsData:
    total_submissions: int
    valid_unique_inquiries: int
    unique_contacts: int
    exact_replays: int
    invalid_rejected: int
    quarantined: int
    review_backlog: int
    approved: int
    rejected: int
    expired: int
    crm_synced: int
    completed: int
    failed: int
    tiers: dict[str, int]
    statuses: dict[str, int]
    crm_outcomes: dict[str, int]
    email_outcomes: dict[str, int]
    oldest_due_job_age_seconds: float | None
    unknown_jobs_count: int
    dead_jobs_count: int
    intake_to_review_ready_p95_seconds: float | None
    elapsed_review_wait_median_seconds: float | None
    alerts: list[str]


@dataclass(frozen=True, slots=True)
class JobMonitorRow:
    job: Job
    inquiry_source_event_id: str
    inquiry_status: str


def _p95(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    rank = max(math.ceil(0.95 * len(ordered)) - 1, 0)
    return round(ordered[rank], 3)


def _filtered_inquiries_query(
    *,
    from_dt: datetime | None,
    to_dt: datetime | None,
    source: str | None,
    tier: str | None,
    status: str | None,
) -> Any:
    stmt = (
        select(Inquiry, Assessment, Contact)
        .outerjoin(
            Assessment,
            (Assessment.inquiry_id == Inquiry.id) & (Assessment.revision == Inquiry.revision),
        )
        .join(Contact, Contact.id == Inquiry.contact_id)
    )

    if from_dt is not None:
        stmt = stmt.where(Inquiry.received_at >= from_dt)
    if to_dt is not None:
        stmt = stmt.where(Inquiry.received_at <= to_dt)
    if source:
        stmt = stmt.where(Inquiry.source == source.strip())
    if tier:
        stmt = stmt.where(Assessment.tier == tier.strip().lower())
    if status:
        stmt = stmt.where(Inquiry.status == status.strip())
    return stmt


def compute_report_metrics(
    session: Session,
    *,
    from_dt: datetime | None = None,
    to_dt: datetime | None = None,
    source: str | None = None,
    tier: str | None = None,
    status: str | None = None,
) -> ReportMetricsData:
    """Compute distinct inquiry metrics, outcomes, latencies, and operational alerts."""
    try:
        rows = session.execute(
            _filtered_inquiries_query(
                from_dt=from_dt,
                to_dt=to_dt,
                source=source,
                tier=tier,
                status=status,
            )
        ).all()

        seen_inquiries: dict[uuid.UUID, tuple[Inquiry, Assessment | None]] = {}
        unique_contact_ids: set[uuid.UUID] = set()
        for inq, ass, _contact in rows:
            if inq.id not in seen_inquiries:
                seen_inquiries[inq.id] = (inq, ass)
                unique_contact_ids.add(inq.contact_id)

        status_counts: dict[str, int] = {s.value: 0 for s in InquiryStatus}
        tiers = {"hot": 0, "warm": 0, "cold": 0, "unscored": 0}
        intake_latencies: list[float] = []

        for inq, ass in seen_inquiries.values():
            status_counts[inq.status] = status_counts.get(inq.status, 0) + 1
            if ass is not None and ass.tier in ("hot", "warm", "cold"):
                tiers[ass.tier] += 1
            else:
                tiers["unscored"] += 1
            if inq.review_ready_at is not None:
                intake_latencies.append(
                    max((inq.review_ready_at - inq.received_at).total_seconds(), 0.0)
                )

        inquiry_ids = list(seen_inquiries.keys())

        # Audit counts in UTC window (replays and invalid rejections stay distinct).
        audit_stmt = select(AuditEvent).where(
            AuditEvent.event_type.in_(["intake_rejected", "intake_replayed"])
        )
        if from_dt is not None:
            audit_stmt = audit_stmt.where(AuditEvent.created_at >= from_dt)
        if to_dt is not None:
            audit_stmt = audit_stmt.where(AuditEvent.created_at <= to_dt)
        audit_events = list(session.scalars(audit_stmt))
        invalid_rejected = 0
        exact_replays = 0
        for ev in audit_events:
            if ev.event_type == "intake_rejected":
                ev_source = (ev.event_metadata or {}).get("source")
                if source and ev_source and str(ev_source) != source.strip():
                    continue
                invalid_rejected += 1
            elif ev.event_type == "intake_replayed":
                if source and ev.actor_id and ev.actor_id != source.strip():
                    continue
                if (tier or status) and ev.inquiry_id not in seen_inquiries:
                    continue
                exact_replays += 1

        crm_outcomes = {"succeeded": 0, "dry_run": 0, "failed_or_dead": 0}
        email_outcomes = {
            "accepted": 0,
            "dry_run": 0,
            "unknown": 0,
            "cancelled_suppressed": 0,
            "failed_or_dead": 0,
        }
        review_wait_seconds: list[float] = []

        if inquiry_ids:
            jobs = list(
                session.scalars(
                    select(Job).where(
                        Job.inquiry_id.in_(inquiry_ids),
                        Job.kind.in_([JobKind.CRM_SYNC.value, JobKind.EMAIL_SEND.value]),
                    )
                )
            )
            for j in jobs:
                if j.kind == JobKind.CRM_SYNC.value:
                    if j.outcome and j.outcome.startswith("dry_run"):
                        crm_outcomes["dry_run"] += 1
                    elif j.status == JobStatus.SUCCEEDED.value:
                        crm_outcomes["succeeded"] += 1
                    elif j.status in (JobStatus.DEAD.value, JobStatus.UNKNOWN.value):
                        crm_outcomes["failed_or_dead"] += 1
                elif j.kind == JobKind.EMAIL_SEND.value:
                    if j.outcome and j.outcome.startswith("dry_run"):
                        email_outcomes["dry_run"] += 1
                    elif j.status == JobStatus.SUCCEEDED.value:
                        email_outcomes["accepted"] += 1
                    elif j.status == JobStatus.UNKNOWN.value:
                        email_outcomes["unknown"] += 1
                    elif j.outcome == "cancelled_suppressed":
                        email_outcomes["cancelled_suppressed"] += 1
                    elif j.status == JobStatus.DEAD.value:
                        email_outcomes["failed_or_dead"] += 1

            approvals = list(
                session.scalars(select(Approval).where(Approval.inquiry_id.in_(inquiry_ids)))
            )
            for appr in approvals:
                pair = seen_inquiries.get(appr.inquiry_id)
                if pair is not None and pair[0].review_ready_at is not None:
                    wait_s = max((appr.decided_at - pair[0].review_ready_at).total_seconds(), 0.0)
                    review_wait_seconds.append(wait_s)

        now = datetime.now(UTC)
        oldest_due_at = session.scalar(
            select(func.min(Job.run_after)).where(
                Job.status.in_([JobStatus.QUEUED.value, JobStatus.RETRY_WAIT.value]),
                Job.run_after <= now,
            )
        )
        oldest_due_age = (
            round(max((now - oldest_due_at).total_seconds(), 0.0), 2)
            if oldest_due_at is not None
            else None
        )
        unknown_jobs_count = int(
            session.scalar(
                select(func.count()).select_from(Job).where(Job.status == JobStatus.UNKNOWN.value)
            )
            or 0
        )
        dead_jobs_count = int(
            session.scalar(
                select(func.count()).select_from(Job).where(Job.status == JobStatus.DEAD.value)
            )
            or 0
        )

        # Alert conditions aligned with TECHNICAL_DOCUMENTATION.md Section 12.
        alerts: list[str] = []
        if oldest_due_age is not None and oldest_due_age > 300:
            alerts.append(f"oldest_due_job_age_exceeds_5m:{int(oldest_due_age)}s")
        if unknown_jobs_count > 0:
            alerts.append(f"unknown_external_jobs_present:{unknown_jobs_count}")

        window_15m = now - timedelta(minutes=15)
        recent_jobs_total = int(
            session.scalar(
                select(func.count()).select_from(Job).where(Job.updated_at >= window_15m)
            )
            or 0
        )
        recent_jobs_failed = int(
            session.scalar(
                select(func.count())
                .select_from(Job)
                .where(
                    Job.updated_at >= window_15m,
                    Job.status.in_([JobStatus.DEAD.value, JobStatus.UNKNOWN.value]),
                )
            )
            or 0
        )
        if recent_jobs_total >= 10 and (recent_jobs_failed / recent_jobs_total) > 0.05:
            alerts.append(
                f"high_provider_failure_rate_15m:{recent_jobs_failed}/{recent_jobs_total}"
            )

        valid_count = len(seen_inquiries)
        return ReportMetricsData(
            total_submissions=valid_count + invalid_rejected + exact_replays,
            valid_unique_inquiries=valid_count,
            unique_contacts=len(unique_contact_ids),
            exact_replays=exact_replays,
            invalid_rejected=invalid_rejected,
            quarantined=status_counts.get(InquiryStatus.QUARANTINED.value, 0),
            review_backlog=(
                status_counts.get(InquiryStatus.PENDING_REVIEW.value, 0)
                + status_counts.get(InquiryStatus.NEEDS_REVIEW.value, 0)
            ),
            approved=status_counts.get(InquiryStatus.APPROVED.value, 0),
            rejected=status_counts.get(InquiryStatus.REJECTED.value, 0),
            expired=status_counts.get(InquiryStatus.EXPIRED.value, 0),
            crm_synced=status_counts.get(InquiryStatus.CRM_SYNCED.value, 0),
            completed=status_counts.get(InquiryStatus.COMPLETED.value, 0),
            failed=status_counts.get(InquiryStatus.FAILED.value, 0),
            tiers=tiers,
            statuses=status_counts,
            crm_outcomes=crm_outcomes,
            email_outcomes=email_outcomes,
            oldest_due_job_age_seconds=oldest_due_age,
            unknown_jobs_count=unknown_jobs_count,
            dead_jobs_count=dead_jobs_count,
            intake_to_review_ready_p95_seconds=_p95(intake_latencies),
            elapsed_review_wait_median_seconds=(
                round(float(median(review_wait_seconds)), 3) if review_wait_seconds else None
            ),
            alerts=alerts,
        )
    except SQLAlchemyError as exc:
        logger.error("reporting_db_failure", extra={"error_class": type(exc).__name__})
        raise ServiceUnavailableError(
            "Database is unavailable.",
            code="DATABASE_UNAVAILABLE",
        ) from exc


def build_safe_csv_export(
    session: Session,
    *,
    admin: AuthenticatedReviewer,
    from_dt: datetime | None = None,
    to_dt: datetime | None = None,
    source: str | None = None,
    tier: str | None = None,
    status: str | None = None,
    request_id: str,
) -> str:
    """Export spreadsheet-safe report CSV (formula-escaped) and append an audit event."""
    try:
        if session.in_transaction():
            session.rollback()

        with session.begin():
            stmt = _filtered_inquiries_query(
                from_dt=from_dt,
                to_dt=to_dt,
                source=source,
                tier=tier,
                status=status,
            ).order_by(Inquiry.received_at.desc(), Inquiry.id.desc())
            rows = session.execute(stmt).all()

            inquiry_ids = [inq.id for inq, _, _ in rows]
            approvals_by_key: dict[tuple[uuid.UUID, int], Approval] = {}
            jobs_by_inq: dict[tuple[uuid.UUID, str], Job] = {}

            if inquiry_ids:
                for appr in session.scalars(
                    select(Approval).where(Approval.inquiry_id.in_(inquiry_ids))
                ):
                    approvals_by_key[(appr.inquiry_id, appr.revision)] = appr
                for job in session.scalars(
                    select(Job)
                    .where(
                        Job.inquiry_id.in_(inquiry_ids),
                        Job.kind.in_([JobKind.CRM_SYNC.value, JobKind.EMAIL_SEND.value]),
                    )
                    .order_by(Job.created_at.desc())
                ):
                    jobs_by_inq.setdefault((job.inquiry_id, job.kind), job)

            buf = io.StringIO()
            writer = csv.writer(buf, lineterminator="\n")
            writer.writerow(
                [
                    "inquiry_id",
                    "source",
                    "source_event_id",
                    "received_at_utc",
                    "status",
                    "revision",
                    "tier",
                    "score",
                    "company",
                    "decision",
                    "approve_crm",
                    "approve_email",
                    "crm_outcome",
                    "email_outcome",
                ]
            )

            seen_ids: set[uuid.UUID] = set()
            exported_count = 0
            for inq, ass, contact in rows:
                if inq.id in seen_ids:
                    continue
                seen_ids.add(inq.id)
                row_appr = approvals_by_key.get((inq.id, inq.revision))
                crm_job = jobs_by_inq.get((inq.id, JobKind.CRM_SYNC.value))
                email_job = jobs_by_inq.get((inq.id, JobKind.EMAIL_SEND.value))
                writer.writerow(
                    [
                        sanitize_csv_cell(inq.id),
                        sanitize_csv_cell(inq.source),
                        sanitize_csv_cell(inq.source_event_id),
                        sanitize_csv_cell(inq.received_at.astimezone(UTC).isoformat()),
                        sanitize_csv_cell(inq.status),
                        sanitize_csv_cell(inq.revision),
                        sanitize_csv_cell(ass.tier if ass else ""),
                        sanitize_csv_cell(ass.score if ass and ass.score is not None else ""),
                        sanitize_csv_cell(contact.company if contact and contact.company else ""),
                        sanitize_csv_cell(row_appr.decision if row_appr else ""),
                        sanitize_csv_cell(row_appr.approve_crm if row_appr else ""),
                        sanitize_csv_cell(row_appr.approve_email if row_appr else ""),
                        sanitize_csv_cell((crm_job.outcome or crm_job.status) if crm_job else ""),
                        sanitize_csv_cell(
                            (email_job.outcome or email_job.status) if email_job else ""
                        ),
                    ]
                )
                exported_count += 1

            record_audit_event(
                session,
                actor_type=admin.role.value,
                actor_id=str(admin.reviewer_id),
                event_type="reports_csv_exported",
                correlation_id=request_id,
                metadata={
                    "exported_rows": exported_count,
                    "source_filter": source,
                    "tier_filter": tier,
                    "status_filter": status,
                },
            )
            return buf.getvalue()
    except SQLAlchemyError as exc:
        logger.error("csv_export_db_failure", extra={"error_class": type(exc).__name__})
        if session.in_transaction():
            session.rollback()
        raise ServiceUnavailableError(
            "Database is unavailable.",
            code="DATABASE_UNAVAILABLE",
        ) from exc


def list_monitor_jobs(
    session: Session,
    *,
    status_filter: str | None = None,
    kind_filter: str | None = None,
    limit: int = 100,
) -> list[JobMonitorRow]:
    """List recent jobs and operator attention items for the UI Job Monitor."""
    stmt = (
        select(Job, Inquiry.source_event_id, Inquiry.status)
        .join(Inquiry, Inquiry.id == Job.inquiry_id)
        .order_by(Job.updated_at.desc(), Job.created_at.desc())
        .limit(min(max(limit, 1), 250))
    )
    if status_filter:
        stmt = stmt.where(Job.status == status_filter.strip())
    if kind_filter:
        stmt = stmt.where(Job.kind == kind_filter.strip())

    rows = session.execute(stmt).all()
    return [
        JobMonitorRow(job=job, inquiry_source_event_id=ev_id, inquiry_status=inq_status)
        for job, ev_id, inq_status in rows
    ]
