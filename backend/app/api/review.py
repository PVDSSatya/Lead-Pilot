"""Reviewer authentication, review queue, proposal editing, and approval decision APIs."""

from __future__ import annotations

import uuid
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.orm import Session

from app.auth import (
    AuthenticatedReviewer,
    authenticate_reviewer_credentials,
    clear_session_cookie,
    create_session_token,
    require_csrf,
    require_reviewer,
    set_session_cookie,
)
from app.config import Settings, get_settings
from app.db.repositories import record_audit_event
from app.db.session import get_db
from app.domain.errors import ForbiddenError
from app.domain.models import (
    DecisionRequest,
    DecisionResponse,
    InquiryListResponse,
    LoginRequest,
    LoginResponse,
    ProposalEditRequest,
    ReviewerSummary,
)
from app.domain.states import InquiryStatus, LeadTier, ReviewerRole
from app.logging_config import request_id_ctx
from app.services.approvals import (
    InquiryDetailData,
    decide_inquiry,
    edit_inquiry_proposal,
    get_inquiry_detail,
    list_inquiries_queue,
)

router = APIRouter(prefix="/v1", tags=["review"])


def serialize_inquiry_detail(detail: InquiryDetailData, *, request_id: str) -> dict[str, Any]:
    """Serialize InquiryDetailData cleanly without exposing credentials."""
    inq = detail.inquiry
    contact = detail.contact
    cur = detail.current_assessment
    app_obj = detail.current_approval

    return {
        "inquiry": {
            "id": str(inq.id),
            "source": inq.source,
            "source_event_id": inq.source_event_id,
            "status": inq.status,
            "revision": inq.revision,
            "privacy_notice_version": inq.privacy_notice_version,
            "raw_payload": inq.raw_payload,
            "received_at": inq.received_at.isoformat(),
            "review_ready_at": inq.review_ready_at.isoformat() if inq.review_ready_at else None,
            "updated_at": inq.updated_at.isoformat(),
        },
        "contact": {
            "id": str(contact.id),
            "email_normalized": contact.email_normalized,
            "display_name": contact.display_name,
            "company": contact.company,
            "hubspot_id": contact.hubspot_id,
            "communication_permission": contact.communication_permission,
            "suppressed": contact.suppressed,
            "erased_at": contact.erased_at.isoformat() if contact.erased_at else None,
        },
        "crm_lookup_summary": detail.crm_lookup_summary,
        "current_assessment": (
            {
                "id": str(cur.id),
                "revision": cur.revision,
                "rubric_version": cur.rubric_version,
                "model_id": cur.model_id,
                "prompt_version": cur.prompt_version,
                "facts": cur.facts,
                "evidence": cur.evidence,
                "score_parts": cur.score_parts,
                "score": cur.score,
                "tier": cur.tier,
                "flags": cur.flags,
                "proposed_payload": cur.proposed_payload,
                "edited_by": str(cur.edited_by) if cur.edited_by else None,
                "edited_by_email": detail.edited_by_email,
                "created_at": cur.created_at.isoformat(),
            }
            if cur is not None
            else None
        ),
        "assessment_revisions": [
            {
                "revision": a.revision,
                "score": a.score,
                "tier": a.tier,
                "model_id": a.model_id,
                "edited_by": str(a.edited_by) if a.edited_by else None,
                "created_at": a.created_at.isoformat(),
            }
            for a in detail.assessments
        ],
        "current_approval": (
            {
                "id": str(app_obj.id),
                "revision": app_obj.revision,
                "decision": app_obj.decision,
                "approve_crm": app_obj.approve_crm,
                "approve_email": app_obj.approve_email,
                "snapshot_hash": app_obj.snapshot_hash,
                "reason": app_obj.reason,
                "decided_at": app_obj.decided_at.isoformat(),
                "expires_at": app_obj.expires_at.isoformat(),
                "revoked_at": app_obj.revoked_at.isoformat() if app_obj.revoked_at else None,
            }
            if app_obj is not None
            else None
        ),
        "jobs": [
            {
                "id": str(j.id),
                "revision": j.revision,
                "kind": j.kind,
                "action_key": j.action_key,
                "status": j.status,
                "attempts": j.attempts,
                "max_attempts": j.max_attempts,
                "run_after": j.run_after.isoformat(),
                "provider_reference": j.provider_reference,
                "outcome": j.outcome,
                "last_error_code": j.last_error_code,
            }
            for j in detail.jobs
        ],
        "audit_events": [
            {
                "id": ev.id,
                "actor_type": ev.actor_type,
                "actor_id": ev.actor_id,
                "event_type": ev.event_type,
                "correlation_id": ev.correlation_id,
                "metadata": ev.event_metadata,
                "created_at": ev.created_at.isoformat(),
            }
            for ev in detail.audit_events
        ],
        "request_id": request_id,
    }


@router.post("/auth/login", response_model=LoginResponse)
def login_json(
    body: LoginRequest,
    response: Response,
    settings: Settings = Depends(get_settings),
    db: Session = Depends(get_db),
) -> LoginResponse:
    """Authenticate local reviewer/admin and set signed HttpOnly session cookie."""
    if not settings.allow_local_password_login:
        raise ForbiddenError(
            "Local password sign-in is disabled; use single sign-on.",
            code="LOCAL_LOGIN_DISABLED",
        )
    req_id = request_id_ctx.get()
    if db.in_transaction():
        db.rollback()
    with db.begin():
        reviewer = authenticate_reviewer_credentials(db, email=body.email, password=body.password)
        record_audit_event(
            db,
            actor_type=reviewer.role,
            actor_id=str(reviewer.id),
            event_type="reviewer_signed_in",
            correlation_id=req_id,
            metadata={"method": "api"},
        )
    token, csrf_token = create_session_token(reviewer.id, settings)
    set_session_cookie(response, token, settings)
    return LoginResponse(
        reviewer=ReviewerSummary(
            id=reviewer.id,
            email=reviewer.email,
            role=ReviewerRole(reviewer.role),
        ),
        csrf_token=csrf_token,
        request_id=req_id,
    )


@router.post("/auth/logout")
def logout_json(
    response: Response,
    reviewer: AuthenticatedReviewer = Depends(require_csrf),
    settings: Settings = Depends(get_settings),
) -> dict[str, str]:
    """Clear authenticated reviewer session cookie."""
    clear_session_cookie(response, settings)
    return {"status": "logged_out", "request_id": request_id_ctx.get()}


@router.get("/auth/me", response_model=LoginResponse)
def auth_me(reviewer: AuthenticatedReviewer = Depends(require_reviewer)) -> LoginResponse:
    """Return authenticated reviewer identity and session CSRF token."""
    return LoginResponse(
        reviewer=ReviewerSummary(
            id=reviewer.reviewer_id,
            email=reviewer.email,
            role=reviewer.role,
        ),
        csrf_token=reviewer.csrf_token,
        request_id=request_id_ctx.get(),
    )


@router.get("/inquiries", response_model=InquiryListResponse)
def list_inquiries_endpoint(
    status: InquiryStatus | None = Query(default=None),
    tier: LeadTier | None = Query(default=None),
    source: str | None = Query(default=None, max_length=64),
    sort: Literal["newest", "oldest", "tier"] = Query(default="newest"),
    limit: int = Query(default=25, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    _: AuthenticatedReviewer = Depends(require_reviewer),
    db: Session = Depends(get_db),
) -> InquiryListResponse:
    """List inquiries with optional status, tier, source filters and sorting."""
    items, total = list_inquiries_queue(
        db,
        status=status.value if status else None,
        tier=tier.value if tier else None,
        source=source.strip().lower() if source else None,
        sort=sort,
        limit=limit,
        offset=offset,
    )
    return InquiryListResponse(
        items=items,
        total=total,
        limit=limit,
        offset=offset,
        request_id=request_id_ctx.get(),
    )


@router.get("/inquiries/{inquiry_id}")
def get_inquiry_detail_endpoint(
    inquiry_id: uuid.UUID,
    _: AuthenticatedReviewer = Depends(require_reviewer),
    settings: Settings = Depends(get_settings),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Return full inquiry, contact, proposal, approval, job, and audit detail."""
    detail = get_inquiry_detail(db, inquiry_id=inquiry_id, settings=settings)
    return serialize_inquiry_detail(detail, request_id=request_id_ctx.get())


@router.patch("/inquiries/{inquiry_id}/proposal")
def edit_proposal_endpoint(
    inquiry_id: uuid.UUID,
    body: ProposalEditRequest,
    reviewer: AuthenticatedReviewer = Depends(require_csrf),
    settings: Settings = Depends(get_settings),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Save reviewer edits/manual fallback facts and create a new assessment revision."""
    detail = edit_inquiry_proposal(
        db,
        settings=settings,
        inquiry_id=inquiry_id,
        reviewer=reviewer,
        edit_req=body,
        request_id=request_id_ctx.get(),
    )
    return serialize_inquiry_detail(detail, request_id=request_id_ctx.get())


@router.post("/inquiries/{inquiry_id}/decision", response_model=DecisionResponse)
def decide_inquiry_endpoint(
    inquiry_id: uuid.UUID,
    body: DecisionRequest,
    reviewer: AuthenticatedReviewer = Depends(require_csrf),
    settings: Settings = Depends(get_settings),
    db: Session = Depends(get_db),
) -> DecisionResponse:
    """Record immutable approve/reject decision and enqueue approved CRM/email jobs."""
    req_id = request_id_ctx.get()
    res = decide_inquiry(
        db,
        settings=settings,
        inquiry_id=inquiry_id,
        reviewer=reviewer,
        decision_req=body,
        request_id=req_id,
    )
    return DecisionResponse(
        approval_id=res.approval_id,
        inquiry_id=res.inquiry_id,
        revision=res.revision,
        decision=res.decision,
        inquiry_status=res.inquiry_status,
        approve_crm=res.approve_crm,
        approve_email=res.approve_email,
        snapshot_hash=res.snapshot_hash,
        expires_at=res.expires_at,
        queued_job_ids=res.queued_job_ids,
        request_id=req_id,
    )
