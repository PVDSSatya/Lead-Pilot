"""Integration tests for idempotent synthetic demo seeding and live /readyz probe."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.auth import verify_password
from app.config import Settings, get_settings
from app.db.models import Approval, Assessment, Contact, IcpVersion, Inquiry, Job, Reviewer
from app.db.seed import seed_demo_data
from app.main import create_app

pytestmark = pytest.mark.integration


def test_seed_demo_data_is_idempotent_and_valid(db_session: Session) -> None:
    settings = get_settings()

    first = seed_demo_data(db_session, settings)
    db_session.flush()

    assert session_count(db_session, IcpVersion) >= 1
    assert session_count(db_session, Reviewer) >= 2
    assert session_count(db_session, Contact) >= 7
    assert session_count(db_session, Inquiry) >= 7
    assert session_count(db_session, Assessment) >= 5
    assert session_count(db_session, Approval) >= 1
    assert session_count(db_session, Job) >= 1

    if first.generated_reviewer_passwords:
        for email, pwd in first.generated_reviewer_passwords.items():
            reviewer = db_session.scalar(select(Reviewer).where(Reviewer.email == email))
            assert reviewer is not None and reviewer.password_hash is not None
            assert verify_password(reviewer.password_hash, pwd) is True

    second = seed_demo_data(db_session, settings)
    assert second.icp_versions_created == 0
    assert second.reviewers_created == 0
    assert second.contacts_created == 0
    assert second.inquiries_created == 0
    assert second.assessments_created == 0
    assert second.approvals_created == 0
    assert second.jobs_created == 0
    assert second.audit_events_created == 0


def test_seed_demo_data_refuses_production_environment(db_session: Session) -> None:
    prod_settings = Settings(
        app_env="production",
        app_base_url="https://leadpilot.example.com",
        database_url=get_settings().sqlalchemy_database_url(),
        n8n_service_token="prod_secret_token_with_more_than_32_characters_0123",
        session_secret="prod_session_secret_with_more_than_32_characters_0123",
        intake_source_token="prod_source_token_with_more_than_32_characters_0123",
    )
    with pytest.raises(RuntimeError, match="Refusing to seed"):
        seed_demo_data(db_session, prod_settings)


def test_readyz_against_live_postgres() -> None:
    app = create_app(get_settings())
    client = TestClient(app)

    response = client.get("/readyz", headers={"X-Request-ID": "req-live-readyz"})
    assert response.status_code == 200
    assert response.json() == {
        "status": "ready",
        "database": "ok",
        "request_id": "req-live-readyz",
    }


def session_count(db_session: Session, model: type[object]) -> int:
    return int(db_session.scalar(select(func.count()).select_from(model)) or 0)
