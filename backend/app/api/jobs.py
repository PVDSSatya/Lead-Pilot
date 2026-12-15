"""Internal leased job worker API router and admin job reconciliation router."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Body, Depends
from sqlalchemy.orm import Session

from app.auth import AuthenticatedReviewer, require_admin, require_csrf, require_service_token
from app.config import Settings, get_settings
from app.db.session import get_db
from app.domain.models import (
    ClaimedJobItem,
    ClaimJobsRequest,
    ClaimJobsResponse,
    MaintenanceRequest,
    MaintenanceResponse,
    ReconcileJobRequest,
    ReconcileJobResponse,
    RunJobRequest,
    RunJobResponse,
    WorkflowAlertRequest,
    WorkflowAlertResponse,
)
from app.logging_config import request_id_ctx
from app.services.dispatcher import claim_due_jobs, reconcile_job, run_leased_job
from app.services.maintenance import record_workflow_alert, run_maintenance

router = APIRouter(prefix="/internal", tags=["jobs"])
v1_jobs_router = APIRouter(prefix="/v1/jobs", tags=["jobs"])


@router.post(
    "/jobs/claim",
    response_model=ClaimJobsResponse,
    dependencies=[Depends(require_service_token)],
)
def claim_jobs_endpoint(
    body: ClaimJobsRequest,
    settings: Settings = Depends(get_settings),
    db: Session = Depends(get_db),
) -> ClaimJobsResponse:
    """Claim due jobs atomically with bounded PostgreSQL SKIP LOCKED leases."""
    req_id = request_id_ctx.get()
    claimed = claim_due_jobs(
        db,
        settings=settings,
        kinds=body.types,
        limit=body.limit,
        request_id=req_id,
    )
    return ClaimJobsResponse(
        jobs=[
            ClaimedJobItem(
                id=item.id,
                inquiry_id=item.inquiry_id,
                revision=item.revision,
                kind=item.kind,
                action_key=item.action_key,
                attempts=item.attempts,
                max_attempts=item.max_attempts,
                lease_token=item.lease_token,
                leased_until=item.leased_until,
            )
            for item in claimed
        ],
        request_id=req_id,
    )


@router.post(
    "/jobs/{job_id}/run",
    response_model=RunJobResponse,
    dependencies=[Depends(require_service_token)],
)
def run_job_endpoint(
    job_id: uuid.UUID,
    body: RunJobRequest,
    settings: Settings = Depends(get_settings),
    db: Session = Depends(get_db),
) -> RunJobResponse:
    """Validate active lease, execute bounded job work, and commit fenced result."""
    req_id = request_id_ctx.get()
    result = run_leased_job(
        db,
        settings=settings,
        job_id=job_id,
        lease_token=body.lease_token,
        request_id=req_id,
    )
    return RunJobResponse(
        job_id=result.job_id,
        inquiry_id=result.inquiry_id,
        job_status=result.job_status,
        inquiry_status=result.inquiry_status,
        outcome=result.outcome,
        score=result.score,
        tier=result.tier,
        request_id=req_id,
    )


@router.post(
    "/maintenance",
    response_model=MaintenanceResponse,
    dependencies=[Depends(require_service_token)],
)
def maintenance_endpoint(
    body: MaintenanceRequest = Body(default_factory=MaintenanceRequest),
    settings: Settings = Depends(get_settings),
    db: Session = Depends(get_db),
) -> MaintenanceResponse:
    """Run scheduled approval expiry, lease recovery, and threshold alerts."""
    req_id = request_id_ctx.get()
    res = run_maintenance(
        db,
        settings=settings,
        run_retention=body.run_retention,
        include_digest=body.include_digest,
        request_id=req_id,
    )
    return MaintenanceResponse(
        expired_approvals=res.expired_approvals,
        recovered_leases=res.recovered_leases,
        unknown_jobs_count=res.unknown_jobs_count,
        stale_due_jobs_count=res.stale_due_jobs_count,
        purged_raw_inquiries=res.purged_raw_inquiries,
        purged_audit_events=res.purged_audit_events,
        alerts=res.alerts,
        counts_summary=res.counts_summary,
        request_id=req_id,
    )


@router.post(
    "/alerts/workflow-error",
    response_model=WorkflowAlertResponse,
    dependencies=[Depends(require_service_token)],
)
def workflow_alert_endpoint(
    body: WorkflowAlertRequest,
    settings: Settings = Depends(get_settings),
    db: Session = Depends(get_db),
) -> WorkflowAlertResponse:
    """Record a redacted n8n workflow error or job alert without PII."""
    req_id = request_id_ctx.get()
    alert_id = record_workflow_alert(
        db,
        settings=settings,
        workflow_id=body.workflow_id,
        execution_id=body.execution_id,
        error_category=body.error_category,
        job_id=body.job_id,
        inquiry_id=body.inquiry_id,
        timestamp=body.timestamp,
        request_id=req_id,
    )
    return WorkflowAlertResponse(
        recorded=True,
        alert_id=alert_id,
        request_id=req_id,
    )


@v1_jobs_router.post(
    "/{job_id}/reconcile",
    response_model=ReconcileJobResponse,
)
def reconcile_job_endpoint(
    job_id: uuid.UUID,
    body: ReconcileJobRequest,
    admin: AuthenticatedReviewer = Depends(require_admin),
    _: AuthenticatedReviewer = Depends(require_csrf),
    settings: Settings = Depends(get_settings),
    db: Session = Depends(get_db),
) -> ReconcileJobResponse:
    """Admin reconciliation for unknown/failed/retryable jobs."""
    req_id = request_id_ctx.get()
    res = reconcile_job(
        db,
        settings=settings,
        job_id=job_id,
        admin=admin,
        req=body,
        request_id=req_id,
    )
    return ReconcileJobResponse(
        job_id=res.job_id,
        inquiry_id=res.inquiry_id,
        job_status=res.job_status,
        inquiry_status=res.inquiry_status,
        inquiry_revision=res.inquiry_revision,
        action_key=res.action_key,
        outcome=res.outcome,
        request_id=req_id,
    )
