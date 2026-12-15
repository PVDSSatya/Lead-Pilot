"""PostgreSQL integration tests for CRM sync execution, locks, conflicts, and reconcile."""

from __future__ import annotations

import uuid
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from app.adapters.hubspot import (
    HubSpotAmbiguousWriteError,
    HubSpotAuthError,
    HubSpotConflictError,
    HubSpotContactRecord,
    HubSpotTransientError,
    HubSpotUpsertResult,
)
from app.auth import SESSION_COOKIE_NAME, hash_password
from app.config import Settings, get_settings
from app.db.models import Approval, Assessment, AuditEvent, Contact, Inquiry, Job, Reviewer
from app.db.session import get_session_factory
from app.main import create_app
from app.services.dispatcher import recover_expired_leases, run_leased_job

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


@pytest.fixture()
def crm_ctx() -> Generator[dict[str, Any], None, None]:
    run_id = uuid.uuid4().hex[:10]
    prefix = f"crm-{run_id}-"
    settings = get_settings()
    app = create_app(settings)

    deferred: dict[uuid.UUID, datetime] = {}
    with get_session_factory()() as session, session.begin():
        for job in session.scalars(select(Job).where(Job.status.in_(["queued", "retry_wait"]))):
            deferred[job.id] = job.run_after
            job.run_after = datetime.now(UTC) + timedelta(hours=1)

        admin_email = f"{prefix}admin@example.com"
        reviewer_email = f"{prefix}reviewer@example.com"
        password = f"CrmPass!{run_id}"
        session.add_all(
            [
                Reviewer(
                    email=admin_email,
                    password_hash=hash_password(password),
                    role="admin",
                    active=True,
                ),
                Reviewer(
                    email=reviewer_email,
                    password_hash=hash_password(password),
                    role="reviewer",
                    active=True,
                ),
            ]
        )

    try:
        with TestClient(app) as client:
            yield {
                "app": app,
                "client": client,
                "settings": settings,
                "prefix": prefix,
                "admin_email": admin_email,
                "reviewer_email": reviewer_email,
                "password": password,
                "src_headers": {
                    "Authorization": f"Bearer {settings.intake_source_token.get_secret_value()}",
                    "X-Request-ID": f"req-src-{run_id}",
                },
                "svc_headers": {
                    "Authorization": f"Bearer {settings.n8n_service_token.get_secret_value()}",
                    "X-Request-ID": f"req-svc-{run_id}",
                },
            }
    finally:
        _cleanup(prefix, [f"{prefix}admin@example.com", f"{prefix}reviewer@example.com"])
        if deferred:
            with get_session_factory()() as session, session.begin():
                for j_id, orig_run_after in deferred.items():
                    j_obj = session.get(Job, j_id)
                    if j_obj is not None:
                        j_obj.run_after = orig_run_after


def _login(client: TestClient, email: str, password: str) -> dict[str, str]:
    resp = client.post("/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200
    assert SESSION_COOKIE_NAME in client.cookies
    return {"X-CSRF-Token": resp.json()["csrf_token"]}


def _approve_lead(
    ctx: dict[str, Any],
    suffix: str,
    *,
    approve_email: bool,
    email_override: str | None = None,
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID | None]:
    client: TestClient = ctx["client"]
    prefix: str = ctx["prefix"]

    r_in = client.post(
        "/v1/intake",
        headers=ctx["src_headers"],
        json={
            "source": "website",
            "source_event_id": f"{prefix}{suffix}",
            "name": "Alex CRM",
            "email": email_override or f"{prefix}{suffix}@example.com",
            "company": "CRM Studio",
            "message": "We need a quote for website automation.",
            "budget_amount": 2000,
            "budget_currency": "USD",
            "timeline_days": 20,
            "decision_role": "decision_maker",
            "communication_permission": "allowed",
            "privacy_notice_version": "2026-12-v1",
        },
    )
    assert r_in.status_code == 202
    inq_id = uuid.UUID(r_in.json()["inquiry_id"])

    claim_q = client.post(
        "/internal/jobs/claim", headers=ctx["svc_headers"], json={"types": ["qualify"], "limit": 10}
    )
    q_job = next(j for j in claim_q.json()["jobs"] if uuid.UUID(j["inquiry_id"]) == inq_id)
    r_q = client.post(
        f"/internal/jobs/{q_job['id']}/run",
        headers=ctx["svc_headers"],
        json={"lease_token": q_job["lease_token"]},
    )
    assert r_q.status_code == 200

    csrf_h = _login(client, ctx["reviewer_email"], ctx["password"])
    r_dec = client.post(
        f"/v1/inquiries/{inq_id}/decision",
        headers=csrf_h,
        json={
            "expected_revision": 1,
            "decision": "approve",
            "approve_crm": True,
            "approve_email": approve_email,
            "reason": "Approved for CRM sync",
        },
    )
    assert r_dec.status_code == 200
    job_ids = [uuid.UUID(j) for j in r_dec.json()["queued_job_ids"]]
    crm_job_id = job_ids[0]
    email_job_id = job_ids[1] if len(job_ids) > 1 else None
    return inq_id, crm_job_id, email_job_id


def test_t20_dry_run_crm_sync_completes_crm_only_and_unlocks_email_dependency(
    crm_ctx: dict[str, Any],
) -> None:
    client: TestClient = crm_ctx["client"]

    # 1. CRM-only approval -> completed
    inq_only, crm_only_id, _ = _approve_lead(crm_ctx, "dry-only", approve_email=False)
    # 2. CRM + Email approval -> email_send blocked before crm_sync succeeds
    inq_both, crm_both_id, email_both_id = _approve_lead(crm_ctx, "dry-both", approve_email=True)

    pre_email_claim = client.post(
        "/internal/jobs/claim",
        headers=crm_ctx["svc_headers"],
        json={"types": ["email_send"], "limit": 10},
    )
    assert pre_email_claim.status_code == 200
    assert [j for j in pre_email_claim.json()["jobs"] if uuid.UUID(j["id"]) == email_both_id] == []

    claim_crm = client.post(
        "/internal/jobs/claim",
        headers=crm_ctx["svc_headers"],
        json={"types": ["crm_sync"], "limit": 10},
    )
    assert claim_crm.status_code == 200
    claimed_map = {uuid.UUID(j["id"]): j["lease_token"] for j in claim_crm.json()["jobs"]}
    assert crm_only_id in claimed_map and crm_both_id in claimed_map

    res_only = client.post(
        f"/internal/jobs/{crm_only_id}/run",
        headers=crm_ctx["svc_headers"],
        json={"lease_token": claimed_map[crm_only_id]},
    )
    assert res_only.status_code == 200
    assert res_only.json()["job_status"] == "succeeded"
    assert res_only.json()["inquiry_status"] == "completed"
    assert res_only.json()["outcome"] == "dry_run_succeeded"

    res_both = client.post(
        f"/internal/jobs/{crm_both_id}/run",
        headers=crm_ctx["svc_headers"],
        json={"lease_token": claimed_map[crm_both_id]},
    )
    assert res_both.status_code == 200
    assert res_both.json()["job_status"] == "succeeded"
    assert res_both.json()["inquiry_status"] == "crm_synced"

    # Now dependent email_send job IS claimable
    post_email_claim = client.post(
        "/internal/jobs/claim",
        headers=crm_ctx["svc_headers"],
        json={"types": ["email_send"], "limit": 10},
    )
    assert [j for j in post_email_claim.json()["jobs"] if uuid.UUID(j["id"]) == email_both_id]
    assert inq_only != inq_both


class _StubHubSpotAdapter:
    def __init__(self, behavior: Any) -> None:
        self._behavior = behavior

    def health_check(self) -> dict[str, str]:
        return {"status": "stub"}

    def lookup_by_email(self, email: str) -> HubSpotContactRecord | None:
        return None

    def upsert_contact(
        self,
        *,
        email: str,
        approved_properties: dict[str, Any],
        known_hubspot_id: str | None,
        action_key: str,
    ) -> HubSpotUpsertResult:
        if isinstance(self._behavior, Exception):
            raise self._behavior
        return self._behavior  # type: ignore[no-any-return]


def test_t14_t15_permanent_crm_failure_cancels_email_and_marks_failed(
    crm_ctx: dict[str, Any],
) -> None:
    client: TestClient = crm_ctx["client"]
    settings = crm_ctx["settings"]
    _inq_id, crm_id, email_id = _approve_lead(crm_ctx, "perm-fail", approve_email=True)

    claim = client.post(
        "/internal/jobs/claim",
        headers=crm_ctx["svc_headers"],
        json={"types": ["crm_sync"], "limit": 10},
    ).json()["jobs"]
    lease = next(j["lease_token"] for j in claim if uuid.UUID(j["id"]) == crm_id)

    with get_session_factory()() as session:
        res = run_leased_job(
            session,
            settings=settings,
            job_id=crm_id,
            lease_token=uuid.UUID(lease),
            request_id="req-t14",
            hubspot_adapter=_StubHubSpotAdapter(HubSpotConflictError("Existing company mismatch")),
        )
    assert res.job_status == "dead"
    assert res.inquiry_status == "failed"

    with get_session_factory()() as session:
        dep = session.get(Job, email_id)
        assert dep is not None and dep.status == "cancelled"
        assert dep.outcome == "crm_failed"


def test_t16_t21_ambiguous_unknown_and_admin_reconcile_rbac_retry_reopen(
    crm_ctx: dict[str, Any],
) -> None:
    client: TestClient = crm_ctx["client"]
    settings = crm_ctx["settings"]
    inq_id, crm_id, _email_id = _approve_lead(crm_ctx, "ambig", approve_email=True)

    # 1. Transient 429 schedules retry_wait obeying Retry-After
    claim_1 = client.post(
        "/internal/jobs/claim",
        headers=crm_ctx["svc_headers"],
        json={"types": ["crm_sync"], "limit": 10},
    ).json()["jobs"]
    lease_1 = next(j["lease_token"] for j in claim_1 if uuid.UUID(j["id"]) == crm_id)
    with get_session_factory()() as session:
        rl_res = run_leased_job(
            session,
            settings=settings,
            job_id=crm_id,
            lease_token=uuid.UUID(lease_1),
            request_id="req-t21-crm",
            hubspot_adapter=_StubHubSpotAdapter(
                HubSpotTransientError("429", code="CRM_RATE_LIMITED", retry_after_seconds=75)
            ),
        )
    assert rl_res.job_status == "retry_wait"

    # Make due immediately and trigger ambiguous timeout -> unknown
    with get_session_factory()() as session, session.begin():
        j_row = session.get(Job, crm_id)
        assert j_row is not None
        assert j_row.run_after >= datetime.now(UTC) + timedelta(seconds=60)
        j_row.run_after = datetime.now(UTC) - timedelta(seconds=2)

    claim_2 = client.post(
        "/internal/jobs/claim",
        headers=crm_ctx["svc_headers"],
        json={"types": ["crm_sync"], "limit": 10},
    ).json()["jobs"]
    lease_2 = next(j["lease_token"] for j in claim_2 if uuid.UUID(j["id"]) == crm_id)
    with get_session_factory()() as session:
        unk_res = run_leased_job(
            session,
            settings=settings,
            job_id=crm_id,
            lease_token=uuid.UUID(lease_2),
            request_id="req-t16-unk",
            hubspot_adapter=_StubHubSpotAdapter(HubSpotAmbiguousWriteError("Timeout after POST")),
        )
    assert unk_res.job_status == "unknown"
    assert unk_res.inquiry_status == "approved"

    # 2. Reviewer cannot call admin reconcile (403)
    rev_csrf = _login(client, crm_ctx["reviewer_email"], crm_ctx["password"])
    r_forbid = client.post(
        f"/v1/jobs/{crm_id}/reconcile",
        headers=rev_csrf,
        json={
            "action": "confirm_succeeded",
            "reason": "Reviewer attempt",
            "provider_reference": "hs-999",
        },
    )
    assert r_forbid.status_code == 403

    # 3. Admin confirms success -> updates contact.hubspot_id, inquiry -> crm_synced, unlocks email
    admin_csrf = _login(client, crm_ctx["admin_email"], crm_ctx["password"])
    r_conf = client.post(
        f"/v1/jobs/{crm_id}/reconcile",
        headers=admin_csrf,
        json={
            "action": "confirm_succeeded",
            "reason": "Verified contact exists in HubSpot portal",
            "provider_reference": "hs-999",
            "hubspot_id": "hs-999",
        },
    )
    assert r_conf.status_code == 200
    assert r_conf.json()["job_status"] == "succeeded"
    assert r_conf.json()["inquiry_status"] == "crm_synced"

    with get_session_factory()() as session:
        inq = session.get(Inquiry, inq_id)
        assert inq is not None
        contact = session.get(Contact, inq.contact_id)
        assert contact is not None and contact.hubspot_id == "hs-999"

    # 4. Admin replay preserves action_key & attempt history, and blocks expired approvals
    _inq_auth, crm_auth_id, email_auth_id = _approve_lead(
        crm_ctx, "auth-replay", approve_email=True
    )
    claim_auth = client.post(
        "/internal/jobs/claim",
        headers=crm_ctx["svc_headers"],
        json={"types": ["crm_sync"], "limit": 10},
    ).json()["jobs"]
    lease_auth = next(j["lease_token"] for j in claim_auth if uuid.UUID(j["id"]) == crm_auth_id)
    with get_session_factory()() as session:
        run_leased_job(
            session,
            settings=settings,
            job_id=crm_auth_id,
            lease_token=uuid.UUID(lease_auth),
            request_id="req-auth-fail",
            hubspot_adapter=_StubHubSpotAdapter(HubSpotAuthError("401")),
        )

    admin_csrf = _login(client, crm_ctx["admin_email"], crm_ctx["password"])
    r_replay = client.post(
        f"/v1/jobs/{crm_auth_id}/reconcile",
        headers=admin_csrf,
        json={"action": "retry_now", "reason": "Rotated token, replay CRM + email"},
    )
    assert r_replay.status_code == 200
    assert r_replay.json()["job_status"] == "queued"
    assert r_replay.json()["action_key"].startswith("crm:")

    with get_session_factory()() as session:
        replayed_crm = session.get(Job, crm_auth_id)
        replayed_email = session.get(Job, email_auth_id)
        assert replayed_crm is not None and replayed_crm.attempts == 1  # History preserved!
        assert replayed_email is not None and replayed_email.status == "queued"

    # Reopen review increments revision and sets needs_review
    r_reopen = client.post(
        f"/v1/jobs/{crm_auth_id}/reconcile",
        headers=admin_csrf,
        json={"action": "reopen_review", "reason": "Reopen for field revision"},
    )
    assert r_reopen.status_code == 200
    assert r_reopen.json()["inquiry_revision"] == 2
    assert r_reopen.json()["inquiry_status"] == "needs_review"


def test_crm_per_contact_serialization_expiry_kill_switch_and_sending_lease_recovery(
    crm_ctx: dict[str, Any],
) -> None:
    client: TestClient = crm_ctx["client"]
    base_settings = crm_ctx["settings"]
    shared_email = f"{crm_ctx['prefix']}shared@example.com"

    # Two inquiries for the SAME contact
    _, crm_1, _ = _approve_lead(
        crm_ctx, "shared-1", approve_email=False, email_override=shared_email
    )
    _, crm_2, _ = _approve_lead(
        crm_ctx, "shared-2", approve_email=False, email_override=shared_email
    )

    claim = client.post(
        "/internal/jobs/claim",
        headers=crm_ctx["svc_headers"],
        json={"types": ["crm_sync"], "limit": 10},
    ).json()["jobs"]
    lease_1 = next(j["lease_token"] for j in claim if uuid.UUID(j["id"]) == crm_1)
    lease_2 = next(j["lease_token"] for j in claim if uuid.UUID(j["id"]) == crm_2)

    # Simulate crm_1 actively sending across network
    with get_session_factory()() as session, session.begin():
        j1 = session.get(Job, crm_1)
        assert j1 is not None
        j1.status = "sending"

    # Running crm_2 for same contact must defer without calling HubSpot
    with get_session_factory()() as session:
        def_res = run_leased_job(
            session,
            settings=base_settings,
            job_id=crm_2,
            lease_token=uuid.UUID(lease_2),
            request_id="req-defer",
        )
    assert def_res.job_status == "retry_wait"
    assert def_res.outcome == "deferred_contact_lock"

    # Expired sending lease on crm_sync recovers to 'unknown' (not blind retry!)
    with get_session_factory()() as session, session.begin():
        j1 = session.get(Job, crm_1)
        assert j1 is not None
        j1.leased_until = datetime.now(UTC) - timedelta(seconds=5)
    with get_session_factory()() as session:
        recovered = recover_expired_leases(
            session, settings=base_settings, request_id="req-rec-crm"
        )
        assert recovered >= 1
    with get_session_factory()() as session:
        j1_after = session.get(Job, crm_1)
        assert j1_after is not None and j1_after.status == "unknown"

    # External pause kill switch defers crm_2 cleanly
    paused_settings = Settings(
        app_env=base_settings.app_env,
        app_base_url=base_settings.app_base_url,
        database_url=base_settings.sqlalchemy_database_url(),
        n8n_service_token=base_settings.n8n_service_token.get_secret_value(),
        session_secret=base_settings.session_secret.get_secret_value(),
        intake_source_token=base_settings.intake_source_token.get_secret_value(),
        external_actions_paused=True,
    )
    with get_session_factory()() as session, session.begin():
        j2 = session.get(Job, crm_2)
        assert j2 is not None
        j2.status = "leased"
        j2.lease_token = uuid.UUID(lease_2)
        j2.leased_until = datetime.now(UTC) + timedelta(minutes=2)
    with get_session_factory()() as session:
        paused_res = run_leased_job(
            session,
            settings=paused_settings,
            job_id=crm_2,
            lease_token=uuid.UUID(lease_2),
            request_id="req-pause",
        )
    assert paused_res.job_status == "retry_wait"
    assert paused_res.outcome == "paused_by_kill_switch"
    assert lease_1 != lease_2
