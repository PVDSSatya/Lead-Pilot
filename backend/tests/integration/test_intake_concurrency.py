"""Real PostgreSQL concurrency tests for replay, conflict rollback, and intake bursts."""

from __future__ import annotations

import time
import uuid
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select

from app.config import get_settings
from app.db.models import AuditEvent, Contact, Inquiry, Job
from app.db.session import get_session_factory
from app.main import create_app

pytestmark = pytest.mark.integration


def _cleanup_prefix(prefix: str) -> None:
    with get_session_factory()() as session, session.begin():
        inquiry_ids = list(
            session.scalars(select(Inquiry.id).where(Inquiry.source_event_id.like(f"{prefix}%")))
        )
        if inquiry_ids:
            session.execute(delete(AuditEvent).where(AuditEvent.inquiry_id.in_(inquiry_ids)))
            session.execute(delete(Job).where(Job.inquiry_id.in_(inquiry_ids)))
            session.execute(delete(Inquiry).where(Inquiry.id.in_(inquiry_ids)))
        session.execute(delete(Contact).where(Contact.email_normalized.like(f"{prefix}%")))


@pytest.fixture()
def concurrent_run_prefix() -> Generator[str, None, None]:
    prefix = f"conc-{uuid.uuid4().hex[:10]}-"
    try:
        yield prefix
    finally:
        _cleanup_prefix(prefix)


def test_t02_concurrent_identical_replay_creates_one_inquiry_and_one_job(
    concurrent_run_prefix: str,
) -> None:
    settings = get_settings()
    app = create_app(settings)
    token = settings.intake_source_token.get_secret_value()

    payload = {
        "source": "website",
        "source_event_id": f"{concurrent_run_prefix}same-event",
        "name": "Concurrent Replay",
        "email": f"{concurrent_run_prefix}replay@example.com",
        "company": "Concurrency Lab",
        "message": "Need a quote for inbound lead automation.",
        "budget_amount": 3000,
        "budget_currency": "USD",
        "timeline_days": 15,
        "decision_role": "decision_maker",
        "communication_permission": "allowed",
        "privacy_notice_version": "2026-12-v1",
    }

    def _submit(idx: int) -> tuple[int, dict[str, object]]:
        client = TestClient(app)
        resp = client.post(
            "/v1/intake",
            headers={
                "Authorization": f"Bearer {token}",
                "X-Request-ID": f"req-replay-{idx}",
            },
            json=payload,
        )
        return resp.status_code, resp.json()

    with TestClient(app), ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(_submit, range(10)))

    assert all(status_code == 202 for status_code, _ in results)
    inquiry_ids = {body["inquiry_id"] for _, body in results}
    assert len(inquiry_ids) == 1
    assert sum(1 for _, body in results if body["duplicate_event"] is False) == 1
    assert sum(1 for _, body in results if body["duplicate_event"] is True) == 9

    inquiry_uuid = uuid.UUID(str(next(iter(inquiry_ids))))
    with get_session_factory()() as session:
        contacts_count = session.scalar(
            select(func.count())
            .select_from(Contact)
            .where(Contact.email_normalized == payload["email"])
        )
        inquiries_count = session.scalar(
            select(func.count())
            .select_from(Inquiry)
            .where(Inquiry.source_event_id == payload["source_event_id"])
        )
        jobs_count = session.scalar(
            select(func.count()).select_from(Job).where(Job.inquiry_id == inquiry_uuid)
        )
        assert contacts_count == 1
        assert inquiries_count == 1
        assert jobs_count == 1


def test_t03_concurrent_conflicting_replay_rolls_back_loser_contact(
    concurrent_run_prefix: str,
) -> None:
    settings = get_settings()
    app = create_app(settings)
    token = settings.intake_source_token.get_secret_value()
    event_id = f"{concurrent_run_prefix}conflict-evt"

    def _submit(idx: int) -> tuple[int, str, dict[str, object]]:
        variant = "a" if idx % 2 == 0 else "b"
        email = f"{concurrent_run_prefix}variant-{variant}@example.com"
        payload = {
            "source": "website",
            "source_event_id": event_id,
            "name": f"Variant {variant.upper()}",
            "email": email,
            "company": "Conflict Corp",
            "message": f"Payload variant {variant}",
            "budget_amount": 1000 if variant == "a" else 5000,
            "budget_currency": "USD",
            "timeline_days": 20,
            "decision_role": None,
            "communication_permission": "allowed",
            "privacy_notice_version": "2026-12-v1",
        }
        client = TestClient(app)
        resp = client.post(
            "/v1/intake",
            headers={
                "Authorization": f"Bearer {token}",
                "X-Request-ID": f"req-conf-{idx}",
            },
            json=payload,
        )
        return resp.status_code, variant, resp.json()

    with TestClient(app), ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_submit, range(8)))

    successes = [item for item in results if item[0] == 202]
    conflicts = [item for item in results if item[0] == 409]
    assert len(successes) == 4  # All 4 calls of the winning variant succeed (1 fresh + 3 replays)
    assert len(conflicts) == 4  # All 4 calls of the losing variant fail 409

    winning_variant = successes[0][1]
    losing_variant = "b" if winning_variant == "a" else "a"

    with get_session_factory()() as session:
        losing_contact = session.scalar(
            select(Contact).where(
                Contact.email_normalized
                == f"{concurrent_run_prefix}variant-{losing_variant}@example.com"
            )
        )
        assert losing_contact is None


def test_t24_concurrent_distinct_intakes_dedupe_contacts_without_lost_leads(
    concurrent_run_prefix: str,
) -> None:
    settings = get_settings()
    app = create_app(settings)
    token = settings.intake_source_token.get_secret_value()

    def _submit(idx: int) -> tuple[int, float, dict[str, object]]:
        bucket = idx % 3
        payload = {
            "source": "website",
            "source_event_id": f"{concurrent_run_prefix}burst-{idx}",
            "name": f"Prospect {bucket}",
            "email": f"{concurrent_run_prefix}lead-{bucket}@example.com",
            "company": f"Studio {bucket}",
            "message": f"Concurrent inquiry number {idx} requesting automation quote.",
            "budget_amount": 2000,
            "budget_currency": "USD",
            "timeline_days": 25,
            "decision_role": "influencer",
            "communication_permission": "allowed",
            "privacy_notice_version": "2026-12-v1",
        }
        started = time.perf_counter()
        client = TestClient(app)
        resp = client.post(
            "/v1/intake",
            headers={
                "Authorization": f"Bearer {token}",
                "X-Request-ID": f"req-burst-{idx}",
            },
            json=payload,
        )
        elapsed = time.perf_counter() - started
        return resp.status_code, elapsed, resp.json()

    with TestClient(app), ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(_submit, range(12)))

    assert all(code == 202 for code, _, _ in results)
    assert all(body["duplicate_event"] is False for _, _, body in results)
    unique_inquiry_ids = {body["inquiry_id"] for _, _, body in results}
    assert len(unique_inquiry_ids) == 12
    assert max(elapsed for _, elapsed, _ in results) < 10.0

    with get_session_factory()() as session:
        contacts_count = session.scalar(
            select(func.count())
            .select_from(Contact)
            .where(Contact.email_normalized.like(f"{concurrent_run_prefix}%"))
        )
        inquiries_count = session.scalar(
            select(func.count())
            .select_from(Inquiry)
            .where(Inquiry.source_event_id.like(f"{concurrent_run_prefix}%"))
        )
        jobs_count = session.scalar(
            select(func.count())
            .select_from(Job)
            .where(Job.inquiry_id.in_([uuid.UUID(str(i)) for i in unique_inquiry_ids]))
        )
        assert contacts_count == 3
        assert inquiries_count == 12
        assert jobs_count == 12
