"""Server-rendered accessible Jinja2 reviewer UI routes."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qs, urlencode

from fastapi import APIRouter, Depends, Query, Request, Response, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy.orm import Session

from app.adapters.hubspot import DEFAULT_ALLOWED_CRM_PROPERTIES
from app.auth import (
    AuthenticatedReviewer,
    _cookie_secure_flag,
    authenticate_reviewer_credentials,
    clear_session_cookie,
    create_session_token,
    get_optional_reviewer,
    set_session_cookie,
    verify_csrf_token_value,
)
from app.auth_oidc import (
    OIDC_STATE_COOKIE_NAME,
    complete_oidc_callback,
    start_oidc_authorization,
)
from app.config import Settings, get_settings
from app.db.repositories import record_audit_event
from app.db.session import get_db
from app.domain.errors import (
    AppError,
    AuthenticationError,
    ForbiddenError,
    PayloadTooLargeError,
)
from app.domain.models import (
    DecisionRequest,
    ProposalDraftInput,
    ProposalEditRequest,
    ProposalEvidenceInput,
    ReconcileJobRequest,
)
from app.domain.scoring import load_icp_config
from app.domain.states import (
    ApprovalDecision,
    InquiryStatus,
    JobKind,
    JobStatus,
    LeadTier,
    ReviewerRole,
)
from app.logging_config import request_id_ctx
from app.services.approvals import (
    decide_inquiry,
    edit_inquiry_proposal,
    get_inquiry_detail,
    list_inquiries_queue,
)
from app.services.dispatcher import reconcile_job
from app.services.privacy import purge_expired_retention_data
from app.services.reporting import compute_report_metrics, list_monitor_jobs

router = APIRouter(include_in_schema=False)

_TEMPLATES_DIR = Path(__file__).resolve().parents[1] / "templates"
_JINJA_ENV = Environment(
    loader=FileSystemLoader(str(_TEMPLATES_DIR)),
    autoescape=select_autoescape(enabled_extensions=("html", "xml"), default_for_string=True),
)
templates = Jinja2Templates(env=_JINJA_ENV)

_MAX_FORM_BYTES = 65_536
_QUEUE_STATUSES = tuple(s.value for s in InquiryStatus)


async def _parse_urlencoded_form(request: Request) -> dict[str, str]:
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > _MAX_FORM_BYTES:
            raise PayloadTooLargeError("Form submission exceeds size limit.")
        chunks.append(chunk)
    raw = b"".join(chunks).decode("utf-8", errors="replace")
    parsed = parse_qs(raw, keep_blank_values=True)
    return {k: vals[0] if vals else "" for k, vals in parsed.items()}


def _base_template_ctx(
    request: Request,
    *,
    settings: Settings,
    reviewer: AuthenticatedReviewer | None = None,
) -> dict[str, Any]:
    return {
        "request": request,
        "reviewer": reviewer,
        "oidc_enabled": settings.oidc_enabled,
        "allow_local_password_login": settings.allow_local_password_login,
        "dry_run": {
            "crm": settings.crm_dry_run,
            "email": settings.email_dry_run,
            "llm": settings.llm_dry_run,
        },
    }


@router.get("/login", response_class=HTMLResponse)
def login_page(
    request: Request,
    reviewer: AuthenticatedReviewer | None = Depends(get_optional_reviewer),
    settings: Settings = Depends(get_settings),
) -> Response:
    if reviewer is not None:
        return RedirectResponse(url="/review", status_code=status.HTTP_303_SEE_OTHER)
    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context=_base_template_ctx(request, settings=settings),
    )


@router.post("/login", response_class=HTMLResponse)
async def login_submit(
    request: Request,
    settings: Settings = Depends(get_settings),
    db: Session = Depends(get_db),
) -> Response:
    if not settings.allow_local_password_login:
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            status_code=status.HTTP_403_FORBIDDEN,
            context={
                **_base_template_ctx(request, settings=settings),
                "error": "Local password sign-in is disabled; use SSO.",
            },
        )
    form = await _parse_urlencoded_form(request)
    email = form.get("email", "")
    password = form.get("password", "")
    req_id = request_id_ctx.get()

    try:
        if db.in_transaction():
            db.rollback()
        with db.begin():
            reviewer_row = authenticate_reviewer_credentials(db, email=email, password=password)
            record_audit_event(
                db,
                actor_type=reviewer_row.role,
                actor_id=str(reviewer_row.id),
                event_type="reviewer_signed_in",
                correlation_id=req_id,
                metadata={"method": "ui_form"},
            )
    except AuthenticationError:
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            status_code=status.HTTP_401_UNAUTHORIZED,
            context={
                **_base_template_ctx(request, settings=settings),
                "error": "Invalid email or password.",
                "email_value": email,
            },
        )

    token, _ = create_session_token(reviewer_row.id, settings)
    redirect = RedirectResponse(url="/review", status_code=status.HTTP_303_SEE_OTHER)
    set_session_cookie(redirect, token, settings)
    return redirect


@router.post("/logout")
async def logout_submit(
    request: Request,
    reviewer: AuthenticatedReviewer | None = Depends(get_optional_reviewer),
    settings: Settings = Depends(get_settings),
) -> Response:
    if reviewer is None:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    form = await _parse_urlencoded_form(request)
    verify_csrf_token_value(form.get("csrf_token"), reviewer)
    redirect = RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    clear_session_cookie(redirect, settings)
    return redirect


@router.get("/auth/oidc/login")
def oidc_login_redirect(settings: Settings = Depends(get_settings)) -> Response:
    """Start external OIDC PKCE sign-in flow and bind state/nonce cookie."""
    auth_url, signed_state = start_oidc_authorization(settings)
    redirect = RedirectResponse(url=auth_url, status_code=status.HTTP_302_FOUND)
    redirect.set_cookie(
        key=OIDC_STATE_COOKIE_NAME,
        value=signed_state,
        max_age=300,
        httponly=True,
        samesite="lax",
        secure=_cookie_secure_flag(settings),
        path="/auth/oidc",
    )
    return redirect


@router.get("/auth/oidc/callback")
def oidc_callback_endpoint(
    request: Request,
    code: str = Query(min_length=1, max_length=2048),
    state: str = Query(min_length=1, max_length=512),
    settings: Settings = Depends(get_settings),
    db: Session = Depends(get_db),
) -> Response:
    """Verify OIDC callback, PKCE, ID token signature, Admin MFA, and set session."""
    req_id = request_id_ctx.get()
    state_cookie = request.cookies.get(OIDC_STATE_COOKIE_NAME)
    reviewer_row = complete_oidc_callback(
        db,
        settings=settings,
        code=code,
        state=state,
        state_cookie=state_cookie,
        request_id=req_id,
    )
    token, _ = create_session_token(reviewer_row.id, settings)
    redirect = RedirectResponse(url="/review", status_code=status.HTTP_303_SEE_OTHER)
    redirect.delete_cookie(key=OIDC_STATE_COOKIE_NAME, path="/auth/oidc")
    set_session_cookie(redirect, token, settings)
    return redirect


@router.get("/review", response_class=HTMLResponse)
def review_queue_page(
    request: Request,
    status_filter: str | None = Query(default=None, alias="status"),
    tier_filter: str | None = Query(default=None, alias="tier"),
    source_filter: str | None = Query(default=None, alias="source", max_length=64),
    sort: Literal["newest", "oldest", "tier"] = Query(default="newest"),
    reviewer: AuthenticatedReviewer | None = Depends(get_optional_reviewer),
    settings: Settings = Depends(get_settings),
    db: Session = Depends(get_db),
) -> Response:
    if reviewer is None:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    valid_status = status_filter if status_filter in _QUEUE_STATUSES else None
    valid_tier = tier_filter if tier_filter in tuple(t.value for t in LeadTier) else None
    clean_source = (
        source_filter.strip().lower() if source_filter and source_filter.strip() else None
    )

    items, total = list_inquiries_queue(
        db,
        status=valid_status,
        tier=valid_tier,
        source=clean_source,
        sort=sort,
        limit=50,
        offset=0,
    )
    return templates.TemplateResponse(
        request=request,
        name="queue.html",
        context={
            **_base_template_ctx(request, settings=settings, reviewer=reviewer),
            "items": items,
            "total": total,
            "statuses": _QUEUE_STATUSES,
            "selected_status": valid_status or "",
            "selected_tier": valid_tier or "",
            "selected_source": clean_source or "",
            "selected_sort": sort,
        },
    )


@router.get("/review/{inquiry_id}", response_class=HTMLResponse)
def review_detail_page(
    request: Request,
    inquiry_id: uuid.UUID,
    notice: str | None = Query(default=None),
    reviewer: AuthenticatedReviewer | None = Depends(get_optional_reviewer),
    settings: Settings = Depends(get_settings),
    db: Session = Depends(get_db),
) -> Response:
    if reviewer is None:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    detail = get_inquiry_detail(db, inquiry_id=inquiry_id, settings=settings)
    notice_text = (
        "Saved new proposal revision."
        if notice == "saved"
        else "Decision recorded."
        if notice == "decided"
        else None
    )
    return templates.TemplateResponse(
        request=request,
        name="detail.html",
        context={
            **_base_template_ctx(request, settings=settings, reviewer=reviewer),
            "detail": detail,
            "notice": notice_text,
            "error": None,
        },
    )


@router.post("/review/{inquiry_id}/proposal", response_class=HTMLResponse)
async def review_edit_proposal_submit(
    request: Request,
    inquiry_id: uuid.UUID,
    reviewer: AuthenticatedReviewer | None = Depends(get_optional_reviewer),
    settings: Settings = Depends(get_settings),
    db: Session = Depends(get_db),
) -> Response:
    if reviewer is None:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    form = await _parse_urlencoded_form(request)
    verify_csrf_token_value(form.get("csrf_token"), reviewer)

    req_id = request_id_ctx.get()
    detail = get_inquiry_detail(db, inquiry_id=inquiry_id, settings=settings)
    existing_evidence = (
        list(detail.current_assessment.evidence or [])
        if detail.current_assessment is not None
        else []
    )
    facts = {
        "service_fit": form.get("service_fit", "unknown"),
        "buying_intent": form.get("buying_intent", "unknown"),
        "budget_fit": form.get("budget_fit", "unknown"),
        "timeline_band": form.get("timeline_band", "unknown"),
        "decision_role": form.get("decision_role", "unknown"),
    }
    evidence_items: list[ProposalEvidenceInput] = []
    reviewer_note = form.get("reviewer_note", "").strip()
    supported: set[str] = set()
    for item in existing_evidence:
        if not isinstance(item, dict):
            continue
        fact_name = str(item.get("fact", ""))
        field_name = str(item.get("field", ""))
        if fact_name in facts and facts[fact_name] != "unknown" and field_name != "reviewer_note":
            evidence_items.append(
                ProposalEvidenceInput(
                    fact=fact_name,
                    field=field_name,
                    excerpt=str(item.get("excerpt", "")),
                )
            )
            supported.add(fact_name)
    if reviewer_note:
        for factor, val in facts.items():
            if val != "unknown" and factor not in supported and len(evidence_items) < 10:
                evidence_items.append(
                    ProposalEvidenceInput(
                        fact=factor,
                        field="reviewer_note",
                        excerpt=reviewer_note[:300],
                    )
                )

    crm_payload = {
        "firstname": form.get("crm_firstname", "").strip() or None,
        "lastname": form.get("crm_lastname", "").strip() or None,
        "company": form.get("crm_company", "").strip() or None,
    }
    draft_subject = form.get("draft_subject", "").strip()
    draft_body = form.get("draft_body", "").strip()
    email_draft = (
        ProposalDraftInput(subject=draft_subject, body=draft_body)
        if draft_subject and draft_body
        else None
    )

    try:
        expected_rev = int(form.get("expected_revision", "0"))
        edit_req = ProposalEditRequest(
            expected_revision=expected_rev,
            facts=facts,
            evidence=evidence_items[:10],
            crm_payload=crm_payload,
            email_draft=email_draft,
            edit_reason=form.get("edit_reason", ""),
        )
        edit_inquiry_proposal(
            db,
            settings=settings,
            inquiry_id=inquiry_id,
            reviewer=reviewer,
            edit_req=edit_req,
            request_id=req_id,
        )
    except (ValueError, AppError) as exc:
        err_msg = exc.message if isinstance(exc, AppError) else str(exc)
        status_code = (
            exc.status_code if isinstance(exc, AppError) else status.HTTP_422_UNPROCESSABLE_CONTENT
        )
        fresh_detail = get_inquiry_detail(db, inquiry_id=inquiry_id)
        return templates.TemplateResponse(
            request=request,
            name="detail.html",
            status_code=status_code,
            context={
                **_base_template_ctx(request, settings=settings, reviewer=reviewer),
                "detail": fresh_detail,
                "notice": None,
                "error": err_msg,
            },
        )

    return RedirectResponse(
        url=f"/review/{inquiry_id}?notice=saved",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/review/{inquiry_id}/decision", response_class=HTMLResponse)
async def review_decision_submit(
    request: Request,
    inquiry_id: uuid.UUID,
    reviewer: AuthenticatedReviewer | None = Depends(get_optional_reviewer),
    settings: Settings = Depends(get_settings),
    db: Session = Depends(get_db),
) -> Response:
    if reviewer is None:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    form = await _parse_urlencoded_form(request)
    verify_csrf_token_value(form.get("csrf_token"), reviewer)

    req_id = request_id_ctx.get()
    try:
        expected_rev = int(form.get("expected_revision", "0"))
        decision_val = ApprovalDecision(form.get("decision", ""))
        decision_req = DecisionRequest(
            expected_revision=expected_rev,
            decision=decision_val,
            approve_crm=form.get("approve_crm") == "true",
            approve_email=form.get("approve_email") == "true",
            reason=form.get("reason", ""),
        )
        decide_inquiry(
            db,
            settings=settings,
            inquiry_id=inquiry_id,
            reviewer=reviewer,
            decision_req=decision_req,
            request_id=req_id,
        )
    except (ValueError, AppError) as exc:
        err_msg = exc.message if isinstance(exc, AppError) else str(exc)
        status_code = (
            exc.status_code if isinstance(exc, AppError) else status.HTTP_422_UNPROCESSABLE_CONTENT
        )
        fresh_detail = get_inquiry_detail(db, inquiry_id=inquiry_id)
        return templates.TemplateResponse(
            request=request,
            name="detail.html",
            status_code=status_code,
            context={
                **_base_template_ctx(request, settings=settings, reviewer=reviewer),
                "detail": fresh_detail,
                "notice": None,
                "error": err_msg,
            },
        )

    return RedirectResponse(
        url=f"/review/{inquiry_id}?notice=decided",
        status_code=status.HTTP_303_SEE_OTHER,
    )


def _parse_utc_date_bound(raw: str | None, *, end_of_day: bool) -> datetime | None:
    if not raw or not raw.strip():
        return None
    try:
        dt = datetime.strptime(raw.strip(), "%Y-%m-%d").replace(tzinfo=UTC)
    except ValueError:
        return None
    if end_of_day:
        return dt.replace(hour=23, minute=59, second=59, microsecond=999999)
    return dt


@router.get("/reports", response_class=HTMLResponse)
def reports_page(
    request: Request,
    from_date: str | None = Query(default=None),
    to_date: str | None = Query(default=None),
    source: str | None = Query(default=None, max_length=64),
    tier: str | None = Query(default=None, max_length=16),
    reviewer: AuthenticatedReviewer | None = Depends(get_optional_reviewer),
    settings: Settings = Depends(get_settings),
    db: Session = Depends(get_db),
) -> Response:
    if reviewer is None:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    from_dt = _parse_utc_date_bound(from_date, end_of_day=False)
    to_dt = _parse_utc_date_bound(to_date, end_of_day=True)
    clean_source = source.strip().lower() if source and source.strip() else None
    clean_tier = tier if tier in tuple(t.value for t in LeadTier) else None

    metrics = compute_report_metrics(
        db,
        from_dt=from_dt,
        to_dt=to_dt,
        source=clean_source,
        tier=clean_tier,
    )
    query_params: dict[str, str] = {}
    if from_dt is not None:
        query_params["from"] = from_dt.isoformat()
    if to_dt is not None:
        query_params["to"] = to_dt.isoformat()
    if clean_source:
        query_params["source"] = clean_source
    if clean_tier:
        query_params["tier"] = clean_tier

    return templates.TemplateResponse(
        request=request,
        name="reports.html",
        context={
            **_base_template_ctx(request, settings=settings, reviewer=reviewer),
            "metrics": metrics,
            "from_date": from_date or "",
            "to_date": to_date or "",
            "selected_source": clean_source or "",
            "selected_tier": clean_tier or "",
            "export_query": urlencode(query_params),
        },
    )


@router.get("/jobs", response_class=HTMLResponse)
def jobs_monitor_page(
    request: Request,
    status_filter: str | None = Query(default=None, alias="status"),
    kind_filter: str | None = Query(default=None, alias="kind"),
    notice: str | None = Query(default=None),
    reviewer: AuthenticatedReviewer | None = Depends(get_optional_reviewer),
    settings: Settings = Depends(get_settings),
    db: Session = Depends(get_db),
) -> Response:
    if reviewer is None:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    job_statuses = tuple(s.value for s in JobStatus)
    job_kinds = tuple(k.value for k in JobKind)
    valid_status = status_filter if status_filter in job_statuses else None
    valid_kind = kind_filter if kind_filter in job_kinds else None
    rows = list_monitor_jobs(db, status_filter=valid_status, kind_filter=valid_kind)

    return templates.TemplateResponse(
        request=request,
        name="jobs.html",
        context={
            **_base_template_ctx(request, settings=settings, reviewer=reviewer),
            "rows": rows,
            "job_statuses": job_statuses,
            "job_kinds": job_kinds,
            "selected_status": valid_status or "",
            "selected_kind": valid_kind or "",
            "notice": "Job reconciliation applied." if notice == "reconciled" else None,
            "error": None,
        },
    )


@router.post("/jobs/{job_id}/reconcile", response_class=HTMLResponse)
async def jobs_reconcile_submit(
    request: Request,
    job_id: uuid.UUID,
    reviewer: AuthenticatedReviewer | None = Depends(get_optional_reviewer),
    settings: Settings = Depends(get_settings),
    db: Session = Depends(get_db),
) -> Response:
    if reviewer is None:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    if reviewer.role != ReviewerRole.ADMIN:
        raise ForbiddenError("Administrator privileges required.", code="FORBIDDEN")

    form = await _parse_urlencoded_form(request)
    verify_csrf_token_value(form.get("csrf_token"), reviewer)
    req_id = request_id_ctx.get()

    try:
        action = form.get("action", "")
        if action not in ("confirm_succeeded", "confirm_failed", "retry_now", "reopen_review"):
            raise ValueError("Invalid reconciliation action.")
        reconcile_req = ReconcileJobRequest(
            action=action,  # type: ignore[arg-type]
            reason=form.get("reason", "Operator reconciliation"),
        )
        reconcile_job(
            db,
            settings=settings,
            job_id=job_id,
            admin=reviewer,
            req=reconcile_req,
            request_id=req_id,
        )
    except (ValueError, AppError) as exc:
        err_msg = exc.message if isinstance(exc, AppError) else str(exc)
        status_code = (
            exc.status_code if isinstance(exc, AppError) else status.HTTP_422_UNPROCESSABLE_CONTENT
        )
        rows = list_monitor_jobs(db)
        return templates.TemplateResponse(
            request=request,
            name="jobs.html",
            status_code=status_code,
            context={
                **_base_template_ctx(request, settings=settings, reviewer=reviewer),
                "rows": rows,
                "job_statuses": tuple(s.value for s in JobStatus),
                "job_kinds": tuple(k.value for k in JobKind),
                "selected_status": "",
                "selected_kind": "",
                "notice": None,
                "error": err_msg,
            },
        )

    return RedirectResponse(url="/jobs?notice=reconciled", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/settings", response_class=HTMLResponse)
def settings_page(
    request: Request,
    notice: str | None = Query(default=None),
    reviewer: AuthenticatedReviewer | None = Depends(get_optional_reviewer),
    settings: Settings = Depends(get_settings),
) -> Response:
    if reviewer is None:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    icp = load_icp_config(settings.config_dir, "ICP-001")
    return templates.TemplateResponse(
        request=request,
        name="settings.html",
        context={
            **_base_template_ctx(request, settings=settings, reviewer=reviewer),
            "summary": settings.safe_summary(),
            "email_from": str(settings.email_from),
            "icp": icp,
            "crm_allowlist": sorted(DEFAULT_ALLOWED_CRM_PROPERTIES),
            "notice": "Retention sweep completed." if notice == "retention" else None,
            "error": None,
        },
    )


@router.post("/settings/retention", response_class=HTMLResponse)
async def settings_retention_submit(
    request: Request,
    reviewer: AuthenticatedReviewer | None = Depends(get_optional_reviewer),
    settings: Settings = Depends(get_settings),
    db: Session = Depends(get_db),
) -> Response:
    if reviewer is None:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    if reviewer.role != ReviewerRole.ADMIN:
        raise ForbiddenError("Administrator privileges required.", code="FORBIDDEN")

    form = await _parse_urlencoded_form(request)
    verify_csrf_token_value(form.get("csrf_token"), reviewer)
    req_id = request_id_ctx.get()

    if db.in_transaction():
        db.rollback()
    with db.begin():
        purge_expired_retention_data(
            db,
            settings=settings,
            request_id=req_id,
            actor_type=reviewer.role.value,
            actor_id=str(reviewer.reviewer_id),
        )
    return RedirectResponse(url="/settings?notice=retention", status_code=status.HTTP_303_SEE_OTHER)
