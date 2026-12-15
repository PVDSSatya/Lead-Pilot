"""PostgreSQL integration tests for /internal/maintenance and /internal/alerts/workflow-error."""

from __future__ import annotations

import uuid
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from app.adapters.llm import DryRunLlmAdapter
from app.auth import SESSION_COOKIE_NAME, hash_password
from app.config import Settings, get_settings
from app.db.models import Approval, Assessment, AuditEvent, Contact, Inquiry, Job, Reviewer
from app.db.session import get_session_factory
from app.main import create_app
from app.services.dispatcher import run_leased_job

pytestmark = pytest.mark.integration


def _cleanup(prefix: str, reviewer_emails: list[str]) -> None:
    with get_session_factory()() as session, session.begin():
        inquiry_ids = list(
            session.scalars(select(Inquiry.id).where(Inquiry.source_event_id.like(f"{prefix}%")))
        )
        if inquiry_ids:
            session.execute(delete(AuditEvent).where(AuditEvent.inquiry_id.in_(inquiry_ids)))
            session.execute(delete(Job).where(Job.inquiry_id.in_(inquiry_ids)))
            session.execute(delete(Approval).where(Approval.inquiry_id.in_(inquiry_ids)))
            session.execute(delete(Assessment).where(Assessment.inquiry_id.in_(inquiry_ids)))
            session.execute(delete(Inquiry).where(Inquiry.id.in_(inquiry_ids)))
        session.execute(delete(Contact).where(Contact.email_normalized.like(f"{prefix}%")))
        if reviewer_emails:
            rev_ids = list(
                session.scalars(select(Reviewer.id).where(Reviewer.email.in_(reviewer_emails)))
            )
            if rev_ids:
                session.execute(
                    delete(AuditEvent).where(AuditEvent.actor_id.in_([str(r) for r in rev_ids]))
                )
                session.execute(delete(Reviewer).where(Reviewer.id.in_(rev_ids)))
        session.execute(
            delete(AuditEvent).where(
                AuditEvent.actor_id.in_(["n8n", "maintenance"]),
                AuditEvent.correlation_id.like(f"%{prefix}%"),
            )
        )


@pytest.fixture()
def maint_ctx() -> Generator[dict[str, Any], None, None]:
    run_id = uuid.uuid4().hex[:10]
    prefix = f"mnt-{run_id}-"
    settings = get_settings()
    app = create_app(settings)

    deferred: dict[uuid.UUID, datetime] = {}
    with get_session_factory()() as session, session.begin():
        for job in session.scalars(select(Job).where(Job.status.in_(["queued", "retry_wait"]))):
            deferred[job.id] = job.run_after
            job.run_after = datetime.now(UTC) + timedelta(hours=1)

        reviewer_email = f"{prefix}reviewer@example.com"
        password = f"MntPass!{run_id}"
        session.add(
            Reviewer(
                email=reviewer_email,
                password_hash=hash_password(password),
                role="reviewer",
                active=True,
            )
        )

    try:
        with TestClient(app) as client:
            yield {
                "client": client,
                "settings": settings,
                "prefix": prefix,
                "reviewer_email": reviewer_email,
                "password": password,
                "src_headers": {
                    "Authorization": f"Bearer {settings.intake_source_token.get_secret_value()}",
                    "X-Request-ID": f"req-src-{prefix}",
                },
                "svc_headers": {
                    "Authorization": f"Bearer {settings.n8n_service_token.get_secret_value()}",
                    "X-Request-ID": f"req-svc-{prefix}",
                },
            }
    finally:
        _cleanup(prefix, [f"{prefix}reviewer@example.com"])
        if deferred:
            with get_session_factory()() as session, session.begin():
                for j_id, orig_run_after in deferred.items():
                    j_obj = session.get(Job, j_id)
                    if j_obj is not None:
                        j_obj.run_after = orig_run_after


def test_internal_maintenance_expires_recovers_and_surfaces_alerts(
    maint_ctx: dict[str, Any],
) -> None:
    client: TestClient = maint_ctx["client"]
    settings: Settings = maint_ctx["settings"]
    prefix: str = maint_ctx["prefix"]

    # Auth required on maintenance and alert endpoints.
    assert client.post("/internal/maintenance", json={}).status_code == 401
    assert (
        client.post(
            "/internal/alerts/workflow-error",
            json={"workflow_id": "wf-test", "error_category": "test"},
        ).status_code
        == 401
    )

    # Create two leads: one expired approved lead and one stuck leased qualify job.
    r1 = client.post(
        "/v1/intake",
        headers=maint_ctx["src_headers"],
        json={
            "source": "website",
            "source_event_id": f"{prefix}exp",
            "name": "Maint Exp",
            "email": f"{prefix}exp@example.com",
            "company": "Maint Corp",
            "message": "Need website automation quote.",
            "budget_amount": 2000,
            "budget_currency": "USD",
            "timeline_days": 15,
            "communication_permission": "allowed",
            "privacy_notice_version": "2026-12-v1",
        },
    )
    assert r1.status_code == 202
    inq_exp_id = uuid.UUID(r1.json()["inquiry_id"])

    claimed_q = client.post(
        "/internal/jobs/claim",
        headers=maint_ctx["svc_headers"],
        json={"types": ["qualify"], "limit": 10},
    ).json()["jobs"]
    q_match = next(j for j in claimed_q if uuid.UUID(j["inquiry_id"]) == inq_exp_id)
    with get_session_factory()() as session:
        run_leased_job(
            session,
            settings=settings,
            job_id=uuid.UUID(q_match["id"]),
            lease_token=uuid.UUID(q_match["lease_token"]),
            request_id=f"req-qual-{prefix}",
            llm_adapter=DryRunLlmAdapter(prompts_dir=settings.prompts_dir),
        )

    r_login = client.post(
        "/v1/auth/login",
        json={"email": maint_ctx["reviewer_email"], "password": maint_ctx["password"]},
    )
    assert r_login.status_code == 200 and SESSION_COOKIE_NAME in client.cookies
    csrf = {"X-CSRF-Token": r_login.json()["csrf_token"]}
    r_dec = client.post(
        f"/v1/inquiries/{inq_exp_id}/decision",
        headers=csrf,
        json={
            "expected_revision": 1,
            "decision": "approve",
            "approve_crm": True,
            "approve_email": False,
            "reason": "Approve for maintenance expiry check",
        },
    )
    assert r_dec.status_code == 200

    # Expire approval & create second inquiry with expired qualify lease + stale due condition.
    r2 = client.post(
        "/v1/intake",
        headers=maint_ctx["src_headers"],
        json={
            "source": "website",
            "source_event_id": f"{prefix}lease",
            "name": "Maint Lease",
            "email": f"{prefix}lease@example.com",
            "company": "Lease Corp",
            "message": "Need quote soon.",
            "communication_permission": "unknown",
            "privacy_notice_version": "2026-12-v1",
        },
    )
    assert r2.status_code == 202
    inq_lease_id = uuid.UUID(r2.json()["inquiry_id"])

    with get_session_factory()() as session, session.begin():
        appr = session.scalar(select(Approval).where(Approval.inquiry_id == inq_exp_id))
        assert appr is not None
        appr.decided_at = datetime.now(UTC) - timedelta(hours=3)
        appr.expires_at = datetime.now(UTC) - timedelta(minutes=5)

        q_lease = session.scalar(select(Job).where(Job.inquiry_id == inq_lease_id))
        assert q_lease is not None
        q_lease.status = "leased"
        q_lease.attempts = 1
        q_lease.lease_token = uuid.uuid4()
        q_lease.leased_until = datetime.now(UTC) - timedelta(seconds=30)

    r_maint = client.post(
        "/internal/maintenance",
        headers=maint_ctx["svc_headers"],
        json={"run_retention": False, "include_digest": True},
    )
    assert r_maint.status_code == 200
    body = r_maint.json()
    assert body["expired_approvals"] >= 1
    assert body["recovered_leases"] >= 1
    assert body["counts_summary"]["total_inquiries"] >= 2

    # Workflow alert endpoint rejects extra unexpected fields (no raw PII leakage).
    r_bad_alert = client.post(
        "/internal/alerts/workflow-error",
        headers=maint_ctx["svc_headers"],
        json={
            "workflow_id": "leadpilot-wf-01-intake",
            "error_category": "test",
            "raw_email_body": "secret PII should fail 422",
        },
    )
    assert r_bad_alert.status_code == 422

    r_ok_alert = client.post(
        "/internal/alerts/workflow-error",
        headers=maint_ctx["svc_headers"],
        json={
            "workflow_id": "leadpilot-wf-03-dispatch-approved",
            "execution_id": f"exec-{prefix}",
            "error_category": "dispatch_unknown",
            "inquiry_id": str(inq_exp_id),
            "timestamp": datetime.now(UTC).isoformat(),
        },
    )
    assert r_ok_alert.status_code == 200
    assert r_ok_alert.json()["recorded"] is True
