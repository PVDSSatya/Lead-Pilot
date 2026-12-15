"""Administrative suppression, erasure, privacy export, and retention API router."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Body, Depends
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.auth import AuthenticatedReviewer, require_admin, require_csrf
from app.config import Settings, get_settings
from app.db.session import get_db
from app.domain.errors import ServiceUnavailableError
from app.domain.models import (
    ContactExportResponse,
    EraseContactRequest,
    EraseContactResponse,
    RetentionSweepRequest,
    RetentionSweepResponse,
    SuppressContactRequest,
    SuppressContactResponse,
)
from app.logging_config import request_id_ctx
from app.services.privacy import (
    erase_contact_data,
    export_contact_data,
    purge_expired_retention_data,
    suppress_contact,
)

router = APIRouter(prefix="/v1/admin", tags=["admin"])


@router.post("/contacts/{contact_id}/suppress", response_model=SuppressContactResponse)
def suppress_contact_endpoint(
    contact_id: uuid.UUID,
    body: SuppressContactRequest,
    admin: AuthenticatedReviewer = Depends(require_admin),
    _: AuthenticatedReviewer = Depends(require_csrf),
    db: Session = Depends(get_db),
) -> SuppressContactResponse:
    """Suppress a contact and cancel any unsent follow-up email jobs."""
    req_id = request_id_ctx.get()
    res = suppress_contact(
        db,
        contact_id=contact_id,
        admin=admin,
        reason=body.reason,
        request_id=req_id,
    )
    return SuppressContactResponse(
        contact_id=res.contact_id,
        suppressed=res.suppressed,
        communication_permission=res.communication_permission,
        cancelled_job_ids=res.cancelled_job_ids,
        request_id=req_id,
    )


@router.get("/contacts/{contact_id}/export", response_model=ContactExportResponse)
def export_contact_endpoint(
    contact_id: uuid.UUID,
    admin: AuthenticatedReviewer = Depends(require_admin),
    db: Session = Depends(get_db),
) -> ContactExportResponse:
    """Admin-only privacy data export for a single contact."""
    req_id = request_id_ctx.get()
    res = export_contact_data(db, contact_id=contact_id, admin=admin, request_id=req_id)
    return ContactExportResponse(
        contact_id=res.contact_id,
        email_normalized=res.email_normalized,
        display_name=res.display_name,
        company=res.company,
        hubspot_id=res.hubspot_id,
        communication_permission=res.communication_permission,
        suppressed=res.suppressed,
        erased_at=res.erased_at,
        created_at=res.created_at,
        inquiries=res.inquiries,
        request_id=req_id,
    )


@router.post("/contacts/{contact_id}/erase", response_model=EraseContactResponse)
def erase_contact_endpoint(
    contact_id: uuid.UUID,
    body: EraseContactRequest,
    admin: AuthenticatedReviewer = Depends(require_admin),
    _: AuthenticatedReviewer = Depends(require_csrf),
    db: Session = Depends(get_db),
) -> EraseContactResponse:
    """Erase local PII, cancel queued jobs, and keep minimal suppression tombstone."""
    req_id = request_id_ctx.get()
    res = erase_contact_data(
        db,
        contact_id=contact_id,
        admin=admin,
        reason=body.reason,
        request_id=req_id,
    )
    return EraseContactResponse(
        contact_id=res.contact_id,
        erased_at=res.erased_at,
        suppressed=res.suppressed,
        cancelled_job_ids=res.cancelled_job_ids,
        inquiries_minimized=res.inquiries_minimized,
        external_cleanup_required=res.external_cleanup_required,
        notice="External CRM/email provider deletion requires explicit manual retention handling.",
        request_id=req_id,
    )


@router.post("/maintenance/retention", response_model=RetentionSweepResponse)
def retention_sweep_endpoint(
    body: RetentionSweepRequest = Body(default_factory=RetentionSweepRequest),
    admin: AuthenticatedReviewer = Depends(require_admin),
    _: AuthenticatedReviewer = Depends(require_csrf),
    settings: Settings = Depends(get_settings),
    db: Session = Depends(get_db),
) -> RetentionSweepResponse:
    """Admin-triggered retention sweep removing expired raw inquiry payloads and old audit rows."""
    req_id = request_id_ctx.get()
    try:
        if db.in_transaction():
            db.rollback()
        with db.begin():
            res = purge_expired_retention_data(
                db,
                settings=settings,
                request_id=req_id,
                raw_retention_days=body.raw_retention_days,
                audit_retention_days=body.audit_retention_days,
                actor_type=admin.role.value,
                actor_id=str(admin.reviewer_id),
            )
    except SQLAlchemyError as exc:
        if db.in_transaction():
            db.rollback()
        raise ServiceUnavailableError(
            "Database is unavailable.", code="DATABASE_UNAVAILABLE"
        ) from exc

    return RetentionSweepResponse(
        purged_raw_inquiries=res.purged_raw_inquiries,
        purged_audit_events=res.purged_audit_events,
        raw_cutoff_utc=res.raw_cutoff_utc,
        audit_cutoff_utc=res.audit_cutoff_utc,
        request_id=req_id,
    )
