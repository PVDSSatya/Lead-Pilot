"""Reporting metrics and formula-safe CSV export API router."""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.orm import Session

from app.auth import AuthenticatedReviewer, require_admin, require_reviewer
from app.db.session import get_db
from app.domain.models import ReportMetricsResponse
from app.logging_config import request_id_ctx
from app.services.reporting import build_safe_csv_export, compute_report_metrics

router = APIRouter(prefix="/v1", tags=["reports"])


def _ensure_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


@router.get(
    "/reports",
    response_model=ReportMetricsResponse,
    dependencies=[Depends(require_reviewer)],
)
def get_reports_endpoint(
    from_dt: datetime | None = Query(default=None, alias="from"),
    to_dt: datetime | None = Query(default=None, alias="to"),
    source: str | None = Query(default=None, max_length=64),
    tier: str | None = Query(default=None, max_length=16),
    status_filter: str | None = Query(default=None, alias="status", max_length=32),
    db: Session = Depends(get_db),
) -> ReportMetricsResponse:
    """Return distinct inquiry counts, delivery outcomes, latencies, and active alerts."""
    req_id = request_id_ctx.get()
    data = compute_report_metrics(
        db,
        from_dt=_ensure_utc(from_dt),
        to_dt=_ensure_utc(to_dt),
        source=source,
        tier=tier,
        status=status_filter,
    )
    return ReportMetricsResponse(
        total_submissions=data.total_submissions,
        valid_unique_inquiries=data.valid_unique_inquiries,
        unique_contacts=data.unique_contacts,
        exact_replays=data.exact_replays,
        invalid_rejected=data.invalid_rejected,
        quarantined=data.quarantined,
        review_backlog=data.review_backlog,
        approved=data.approved,
        rejected=data.rejected,
        expired=data.expired,
        crm_synced=data.crm_synced,
        completed=data.completed,
        failed=data.failed,
        tiers=data.tiers,
        statuses=data.statuses,
        crm_outcomes=data.crm_outcomes,
        email_outcomes=data.email_outcomes,
        oldest_due_job_age_seconds=data.oldest_due_job_age_seconds,
        unknown_jobs_count=data.unknown_jobs_count,
        dead_jobs_count=data.dead_jobs_count,
        intake_to_review_ready_p95_seconds=data.intake_to_review_ready_p95_seconds,
        elapsed_review_wait_median_seconds=data.elapsed_review_wait_median_seconds,
        alerts=data.alerts,
        request_id=req_id,
    )


@router.get("/reports/export")
def export_reports_csv_endpoint(
    from_dt: datetime | None = Query(default=None, alias="from"),
    to_dt: datetime | None = Query(default=None, alias="to"),
    source: str | None = Query(default=None, max_length=64),
    tier: str | None = Query(default=None, max_length=16),
    status_filter: str | None = Query(default=None, alias="status", max_length=32),
    admin: AuthenticatedReviewer = Depends(require_admin),
    db: Session = Depends(get_db),
) -> Response:
    """Admin-only formula-escaped CSV export of distinct filtered inquiries and outcomes."""
    req_id = request_id_ctx.get()
    csv_body = build_safe_csv_export(
        db,
        admin=admin,
        from_dt=_ensure_utc(from_dt),
        to_dt=_ensure_utc(to_dt),
        source=source,
        tier=tier,
        status=status_filter,
        request_id=req_id,
    )
    return Response(
        content=csv_body,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="leadpilot-report.csv"'},
    )
