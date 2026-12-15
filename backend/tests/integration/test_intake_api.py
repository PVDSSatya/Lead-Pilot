"""Integration tests for durable intake, dedupe, replay, conflict, and quarantine."""

from __future__ import annotations

import uuid
from collections.abc import Generator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select

from app.config import Settings, get_settings
from app.db.models import AuditEvent, Contact, Inquiry, Job
from app.db.session import get_session_factory
from app.main import create_app

pytestmark = pytest.mark.integration


def _cleanup_test_records(source_prefix: str, email_prefix: str) -> None:
    session_factory = get_session_factory()
    with session_factory() as session, session.begin():
        inquiry_ids = list(
            session.scalars(
                select(Inquiry.id).where(Inquiry.source_event_id.like(f"{source_prefix}%"))
            )
        )
        if inquiry_ids:
            session.execute(delete(AuditEvent).where(AuditEvent.inquiry_id.in_(inquiry_ids)))
            session.execute(delete(Job).where(Job.inquiry_id.in_(inquiry_ids)))
            session.execute(delete(Inquiry).where(Inquiry.id.in_(inquiry_ids)))
        session.execute(delete(Contact).where(Contact.email_normalized.like(f"{email_prefix}%")))


@pytest.fixture()
def intake_test_ctx() -> Generator[tuple[TestClient, dict[str, str], str, str], None, None]:
    run_id = uuid.uuid4().hex[:10]
    source_prefix = f"int-{run_id}-"
    email_prefix = f"int-{run_id}-"

    settings = get_settings()
    app = create_app(settings)
    client = TestClient(app)
    headers = {
        "Authorization": f"Bearer {settings.intake_source_token.get_secret_value()}",
        "X-Request-ID": f"req-{run_id}",
    }
    try:
        yield client, headers, source_prefix, email_prefix
    finally:
        _cleanup_test_records(source_prefix, email_prefix)


def _payload(
    source_prefix: str, email_prefix: str, event_suffix: str, **overrides: object
) -> dict[str, object]:
    data: dict[str, object] = {
        "source": "website",
        "source_event_id": f"{source_prefix}{event_suffix}",
        "name": "Alex Integration",
        "email": f"{email_prefix}lead@example.com",
        "company": "Integration Studio",
        "message": "We need a quote for AI workflow integration within 30 days.",
        "budget_amount": 2500,
        "budget_currency": "USD",
        "timeline_days": 20,
        "decision_role": "decision_maker",
        "communication_permission": "allowed",
        "privacy_notice_version": "2026-12-v1",
    }
    data.update(overrides)
    return data


def test_t01_valid_intake_persists_inquiry_contact_job_and_audit(
    intake_test_ctx: tuple[TestClient, dict[str, str], str, str],
) -> None:
    client, headers, src_p, mail_p = intake_test_ctx
    resp = client.post("/v1/intake", headers=headers, json=_payload(src_p, mail_p, "t01"))

    assert resp.status_code == 202
    body = resp.json()
    assert body["status"] == "queued"
    assert body["duplicate_event"] is False
    assert body["request_id"] == headers["X-Request-ID"]
    inquiry_id = uuid.UUID(body["inquiry_id"])

    with get_session_factory()() as session:
        inquiry = session.get(Inquiry, inquiry_id)
        assert inquiry is not None
        assert inquiry.status == "queued"
        assert inquiry.revision == 1

        job = session.scalar(select(Job).where(Job.inquiry_id == inquiry_id))
        assert job is not None
        assert job.kind == "qualify"
        assert job.status == "queued"
        assert job.action_key == f"qualify:{inquiry_id}:1"

        events = list(
            session.scalars(select(AuditEvent).where(AuditEvent.inquiry_id == inquiry_id))
        )
        assert len(events) == 1
        assert events[0].event_type == "intake_accepted"


def test_t02_t03_exact_replay_and_changed_payload_conflict(
    intake_test_ctx: tuple[TestClient, dict[str, str], str, str],
) -> None:
    client, headers, src_p, mail_p = intake_test_ctx
    first_payload = _payload(src_p, mail_p, "t02")

    r1 = client.post("/v1/intake", headers=headers, json=first_payload)
    assert r1.status_code == 202
    inquiry_id = r1.json()["inquiry_id"]

    # Exact replay (with equivalent decimal representation & whitespace)
    replay_payload = {
        **first_payload,
        "email": f"  {str(first_payload['email']).upper()}  ",
        "budget_amount": "2500.00",
    }
    r2 = client.post("/v1/intake", headers=headers, json=replay_payload)
    assert r2.status_code == 202
    assert r2.json()["inquiry_id"] == inquiry_id
    assert r2.json()["duplicate_event"] is True

    # Changed payload with DIFFERENT email must return 409 and NOT create conflicting contact!
    conflicting_email = f"{mail_p}rogue@example.com"
    r3 = client.post(
        "/v1/intake",
        headers=headers,
        json={**first_payload, "email": conflicting_email, "budget_amount": 9999},
    )
    assert r3.status_code == 409
    assert r3.json()["error"]["code"] == "DUPLICATE_EVENT_CONFLICT"

    with get_session_factory()() as session:
        rogue_contact = session.scalar(
            select(Contact).where(Contact.email_normalized == conflicting_email)
        )
        assert rogue_contact is None
        job_count = session.scalar(
            select(func.count()).select_from(Job).where(Job.inquiry_id == uuid.UUID(inquiry_id))
        )
        assert job_count == 1
        audit_types = list(
            session.scalars(
                select(AuditEvent.event_type)
                .where(AuditEvent.inquiry_id == uuid.UUID(inquiry_id))
                .order_by(AuditEvent.id)
            )
        )
        assert audit_types == ["intake_accepted", "intake_replayed", "intake_conflict"]


def test_t04_same_email_new_event_creates_single_contact_two_inquiries(
    intake_test_ctx: tuple[TestClient, dict[str, str], str, str],
) -> None:
    client, headers, src_p, mail_p = intake_test_ctx
    email_base = f"{mail_p}repeat.user+sales@example.com"

    r1 = client.post(
        "/v1/intake",
        headers=headers,
        json=_payload(src_p, mail_p, "t04-a", email=email_base),
    )
    r2 = client.post(
        "/v1/intake",
        headers=headers,
        json=_payload(src_p, mail_p, "t04-b", email=f"  {email_base.upper()} "),
    )
    assert r1.status_code == 202
    assert r2.status_code == 202
    assert r1.json()["inquiry_id"] != r2.json()["inquiry_id"]

    with get_session_factory()() as session:
        contacts = list(
            session.scalars(select(Contact).where(Contact.email_normalized == email_base))
        )
        assert len(contacts) == 1
        inquiries = list(
            session.scalars(select(Inquiry).where(Inquiry.contact_id == contacts[0].id))
        )
        assert len(inquiries) == 2


def test_t05_validation_failure_records_redacted_audit_without_pii(
    intake_test_ctx: tuple[TestClient, dict[str, str], str, str],
) -> None:
    client, headers, src_p, mail_p = intake_test_ctx
    req_id = f"req-reject-{uuid.uuid4().hex[:8]}"
    bad_email = "bad-email-without-domain"

    resp = client.post(
        "/v1/intake",
        headers={**headers, "X-Request-ID": req_id},
        json=_payload(src_p, mail_p, "t05", email=bad_email),
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "INVALID_EMAIL"

    with get_session_factory()() as session:
        try:
            event = session.scalar(select(AuditEvent).where(AuditEvent.correlation_id == req_id))
            assert event is not None
            assert event.event_type == "intake_rejected"
            assert event.inquiry_id is None
            assert event.event_metadata["error_code"] == "INVALID_EMAIL"
            assert "email" in event.event_metadata["invalid_fields"]
            assert bad_email not in repr(event.event_metadata)
        finally:
            if event is not None:
                session.execute(delete(AuditEvent).where(AuditEvent.id == event.id))
                session.commit()


def test_quarantine_and_suppression_cannot_be_cleared_by_new_inquiry(
    intake_test_ctx: tuple[TestClient, dict[str, str], str, str],
) -> None:
    client, headers, src_p, mail_p = intake_test_ctx
    email = f"{mail_p}optout@example.org"

    # First submission is an unsubscribe -> quarantined & suppressed=True, permission='denied'
    r1 = client.post(
        "/v1/intake",
        headers=headers,
        json=_payload(
            src_p,
            mail_p,
            "unsub-1",
            email=email,
            message="UNSUBSCRIBE - stop emailing me immediately.",
            communication_permission="allowed",
        ),
    )
    assert r1.status_code == 202
    assert r1.json()["status"] == "quarantined"
    q_id = uuid.UUID(r1.json()["inquiry_id"])

    # Second normal submission attempting to pass communication_permission="allowed"
    r2 = client.post(
        "/v1/intake",
        headers=headers,
        json=_payload(
            src_p,
            mail_p,
            "followup-2",
            email=email,
            communication_permission="allowed",
        ),
    )
    assert r2.status_code == 202

    with get_session_factory()() as session:
        # Quarantine must not enqueue a qualify job
        q_job = session.scalar(select(Job).where(Job.inquiry_id == q_id))
        assert q_job is None

        # Contact suppression & denied permission must remain intact
        contact = session.scalar(select(Contact).where(Contact.email_normalized == email))
        assert contact is not None
        assert contact.suppressed is True
        assert contact.communication_permission == "denied"


def test_t06_unreachable_postgres_returns_503_without_false_ack() -> None:
    base = get_settings()
    broken_settings = Settings(
        app_env="test",
        app_base_url=base.app_base_url,
        database_url=(
            "postgresql+psycopg://leadpilot:wrong_pw@127.0.0.1:59999/leadpilot?connect_timeout=1"
        ),
        n8n_service_token=base.n8n_service_token.get_secret_value(),
        session_secret=base.session_secret.get_secret_value(),
        intake_source_token=base.intake_source_token.get_secret_value(),
    )
    app = create_app(broken_settings)
    client = TestClient(app)

    resp = client.post(
        "/v1/intake",
        headers={
            "Authorization": f"Bearer {broken_settings.intake_source_token.get_secret_value()}",
            "X-Request-ID": "req-t06-db-down",
        },
        json=_payload("t06-", "t06-", "dbdown"),
    )
    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "DATABASE_UNAVAILABLE"
    assert resp.json()["request_id"] == "req-t06-db-down"
