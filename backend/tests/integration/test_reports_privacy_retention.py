"""PostgreSQL integration tests for reporting, CSV export (T22), erasure (T23), and retention."""

from __future__ import annotations

import uuid
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from app.adapters.hubspot import DryRunHubSpotAdapter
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
        session.execute(delete(AuditEvent).where(AuditEvent.correlation_id.like(f"%{prefix}%")))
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
def rep_ctx() -> Generator[dict[str, Any], None, None]:
    run_id = uuid.uuid4().hex[:10]
    prefix = f"rep-{run_id}-"
    settings = get_settings()
    app = create_app(settings)

    deferred: dict[uuid.UUID, datetime] = {}
    created_contact_ids: list[uuid.UUID] = []
    with get_session_factory()() as session, session.begin():
        for job in session.scalars(select(Job).where(Job.status.in_(["queued", "retry_wait"]))):
            deferred[job.id] = job.run_after
            job.run_after = datetime.now(UTC) + timedelta(hours=1)

        admin_email = f"{prefix}admin@example.com"
        reviewer_email = f"{prefix}reviewer@example.com"
        password = f"RepPass!{run_id}"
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
                "client": client,
                "settings": settings,
                "prefix": prefix,
                "run_id": run_id,
                "admin_email": admin_email,
                "reviewer_email": reviewer_email,
                "password": password,
                "created_contact_ids": created_contact_ids,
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
        _cleanup(prefix, [f"{prefix}admin@example.com", f"{prefix}reviewer@example.com"])
        if created_contact_ids:
            with get_session_factory()() as session, session.begin():
                session.execute(
                    delete(Contact).where(
                        Contact.id.in_(created_contact_ids),
                        Contact.email_normalized.is_(None),
                    )
                )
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


def test_t22_reports_metrics_and_formula_safe_csv_export(rep_ctx: dict[str, Any]) -> None:
    client: TestClient = rep_ctx["client"]
    settings: Settings = rep_ctx["settings"]
    prefix: str = rep_ctx["prefix"]

    # Create inquiry with formula-injection payload in company and replay it once.
    payload = {
        "source": "website",
        "source_event_id": f"{prefix}csv1",
        "name": "Formula Lead",
        "email": f"{prefix}csv1@example.com",
        "company": "=CMD|'/C calc'!A0",
        "message": "We need a quote for website automation.",
        "budget_amount": 2500,
        "budget_currency": "USD",
        "timeline_days": 15,
        "communication_permission": "allowed",
        "privacy_notice_version": "2026-12-v1",
    }
    r1 = client.post("/v1/intake", headers=rep_ctx["src_headers"], json=payload)
    assert r1.status_code == 202
    inq_id = uuid.UUID(r1.json()["inquiry_id"])

    r_replay = client.post("/v1/intake", headers=rep_ctx["src_headers"], json=payload)
    assert r_replay.status_code == 202 and r_replay.json()["duplicate_event"] is True

    # Qualify, approve CRM-only, and complete dry-run CRM sync.
    claimed_q = client.post(
        "/internal/jobs/claim",
        headers=rep_ctx["svc_headers"],
        json={"types": ["qualify"], "limit": 10},
    ).json()["jobs"]
    q_match = next(j for j in claimed_q if uuid.UUID(j["inquiry_id"]) == inq_id)
    with get_session_factory()() as session:
        run_leased_job(
            session,
            settings=settings,
            job_id=uuid.UUID(q_match["id"]),
            lease_token=uuid.UUID(q_match["lease_token"]),
            request_id=f"req-qual-{prefix}",
            llm_adapter=DryRunLlmAdapter(prompts_dir=settings.prompts_dir),
        )

    rev_csrf = _login(client, rep_ctx["reviewer_email"], rep_ctx["password"])
    r_dec = client.post(
        f"/v1/inquiries/{inq_id}/decision",
        headers=rev_csrf,
        json={
            "expected_revision": 1,
            "decision": "approve",
            "approve_crm": True,
            "approve_email": False,
            "reason": "Approve for reporting verification",
        },
    )
    assert r_dec.status_code == 200
    crm_job_id = uuid.UUID(r_dec.json()["queued_job_ids"][0])

    claimed_crm = client.post(
        "/internal/jobs/claim",
        headers=rep_ctx["svc_headers"],
        json={"types": ["crm_sync"], "limit": 10},
    ).json()["jobs"]
    c_match = next(j for j in claimed_crm if uuid.UUID(j["id"]) == crm_job_id)
    with get_session_factory()() as session:
        run_leased_job(
            session,
            settings=settings,
            job_id=crm_job_id,
            lease_token=uuid.UUID(c_match["lease_token"]),
            request_id=f"req-crm-{prefix}",
            hubspot_adapter=DryRunHubSpotAdapter(),
        )

    # Reviewer can read /v1/reports + UI screens, but cannot export CSV (403).
    r_rep = client.get("/v1/reports", params={"source": "website"})
    assert r_rep.status_code == 200
    rep_json = r_rep.json()
    assert rep_json["valid_unique_inquiries"] >= 1
    assert rep_json["exact_replays"] >= 1
    assert rep_json["crm_outcomes"]["dry_run"] >= 1
    assert rep_json["intake_to_review_ready_p95_seconds"] is not None

    assert client.get("/v1/reports/export").status_code == 403
    assert client.get("/reports").status_code == 200
    assert client.get("/jobs").status_code == 200
    settings_html = client.get("/settings").text
    assert "ICP-001" in settings_html
    assert settings.session_secret.get_secret_value() not in settings_html

    # Admin exports CSV -> formula payload is prefixed with apostrophe.
    _login(client, rep_ctx["admin_email"], rep_ctx["password"])
    r_csv = client.get("/v1/reports/export", params={"source": "website"})
    assert r_csv.status_code == 200
    assert r_csv.headers["content-type"].startswith("text/csv")
    assert f"{prefix}csv1" in r_csv.text
    assert "'=CMD|'/C calc'!A0" in r_csv.text


def test_t23_privacy_export_erasure_and_retention_purge(rep_ctx: dict[str, Any]) -> None:
    client: TestClient = rep_ctx["client"]
    settings: Settings = rep_ctx["settings"]
    prefix: str = rep_ctx["prefix"]

    # Submit an inquiry, qualify it, approve CRM+Email, then erase contact while email is queued.
    r1 = client.post(
        "/v1/intake",
        headers=rep_ctx["src_headers"],
        json={
            "source": "website",
            "source_event_id": f"{prefix}erase1",
            "name": "Privacy Person",
            "email": f"{prefix}erase1@example.com",
            "company": "Privacy LLC",
            "message": "Please quote automation setup.",
            "budget_amount": 3000,
            "budget_currency": "USD",
            "timeline_days": 10,
            "communication_permission": "allowed",
            "privacy_notice_version": "2026-12-v1",
        },
    )
    assert r1.status_code == 202
    inq_id = uuid.UUID(r1.json()["inquiry_id"])

    claimed_q = client.post(
        "/internal/jobs/claim",
        headers=rep_ctx["svc_headers"],
        json={"types": ["qualify"], "limit": 10},
    ).json()["jobs"]
    q_match = next(j for j in claimed_q if uuid.UUID(j["inquiry_id"]) == inq_id)
    with get_session_factory()() as session:
        run_leased_job(
            session,
            settings=settings,
            job_id=uuid.UUID(q_match["id"]),
            lease_token=uuid.UUID(q_match["lease_token"]),
            request_id=f"req-qual-{prefix}",
            llm_adapter=DryRunLlmAdapter(prompts_dir=settings.prompts_dir),
        )
        inq_row = session.get(Inquiry, inq_id)
        assert inq_row is not None
        contact_id = inq_row.contact_id
        rep_ctx["created_contact_ids"].append(contact_id)

    rev_csrf = _login(client, rep_ctx["reviewer_email"], rep_ctx["password"])
    r_dec = client.post(
        f"/v1/inquiries/{inq_id}/decision",
        headers=rev_csrf,
        json={
            "expected_revision": 1,
            "decision": "approve",
            "approve_crm": True,
            "approve_email": True,
            "reason": "Approve before erasure test",
        },
    )
    assert r_dec.status_code == 200
    crm_job_id, email_job_id = [uuid.UUID(j) for j in r_dec.json()["queued_job_ids"]]

    with get_session_factory()() as session, session.begin():
        c = session.get(Contact, contact_id)
        assert c is not None
        c.hubspot_id = f"hs-{prefix}"

    # Reviewer cannot call privacy export/erase endpoints.
    assert client.get(f"/v1/admin/contacts/{contact_id}/export").status_code == 403
    assert (
        client.post(
            f"/v1/admin/contacts/{contact_id}/erase",
            headers=rev_csrf,
            json={"reason": "GDPR erasure"},
        ).status_code
        == 403
    )

    # Admin exports contact data, then erases PII.
    admin_csrf = _login(client, rep_ctx["admin_email"], rep_ctx["password"])
    r_exp = client.get(f"/v1/admin/contacts/{contact_id}/export")
    assert r_exp.status_code == 200
    assert r_exp.json()["email_normalized"] == f"{prefix}erase1@example.com"
    assert len(r_exp.json()["inquiries"]) == 1

    r_erase = client.post(
        f"/v1/admin/contacts/{contact_id}/erase",
        headers=admin_csrf,
        json={"reason": "GDPR Article 17 erasure request"},
    )
    assert r_erase.status_code == 200
    er_json = r_erase.json()
    assert er_json["suppressed"] is True
    assert er_json["external_cleanup_required"] is True
    assert str(crm_job_id) in er_json["cancelled_job_ids"]
    assert str(email_job_id) in er_json["cancelled_job_ids"]

    with get_session_factory()() as session:
        erased_contact = session.get(Contact, contact_id)
        assert erased_contact is not None
        assert erased_contact.email_normalized is None
        assert erased_contact.display_name is None
        assert erased_contact.company is None
        assert erased_contact.hubspot_id is None
        assert erased_contact.erased_at is not None
        assert erased_contact.suppressed is True

        erased_inq = session.get(Inquiry, inq_id)
        assert erased_inq is not None and erased_inq.raw_payload is None
        j_crm = session.get(Job, crm_job_id)
        j_eml = session.get(Job, email_job_id)
        assert j_crm is not None and j_crm.status == "cancelled"
        assert j_eml is not None and j_eml.status == "cancelled"

    # Retention sweep removes raw_payload past raw_retention_days and old audits.
    r_ret_in = client.post(
        "/v1/intake",
        headers=rep_ctx["src_headers"],
        json={
            "source": "website",
            "source_event_id": f"{prefix}oldraw",
            "name": "Old Prospect",
            "email": f"{prefix}oldraw@example.com",
            "company": "Old Co",
            "message": "Remove me from all lists immediately please.",
            "privacy_notice_version": "2026-12-v1",
        },
    )
    assert r_ret_in.status_code == 202
    old_inq_id = uuid.UUID(r_ret_in.json()["inquiry_id"])
    with get_session_factory()() as session, session.begin():
        old_inq = session.get(Inquiry, old_inq_id)
        assert old_inq is not None and old_inq.status == "quarantined"
        old_inq.received_at = datetime.now(UTC) - timedelta(days=120)
        session.execute(
            AuditEvent.__table__.update()
            .where(AuditEvent.inquiry_id == old_inq_id)
            .values(created_at=datetime.now(UTC) - timedelta(days=200))
        )

    r_sweep = client.post(
        "/v1/admin/maintenance/retention",
        headers=admin_csrf,
        json={"raw_retention_days": 90, "audit_retention_days": 180},
    )
    assert r_sweep.status_code == 200
    assert r_sweep.json()["purged_raw_inquiries"] >= 1
    assert r_sweep.json()["purged_audit_events"] >= 1

    with get_session_factory()() as session:
        purged_inq = session.get(Inquiry, old_inq_id)
        assert purged_inq is not None and purged_inq.raw_payload is None
