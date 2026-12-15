"""Unit tests for signed reviewer sessions, CSRF tokens, RBAC, and route auth gates."""

from __future__ import annotations

import uuid
from collections.abc import Generator
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from app.auth import (
    AuthenticatedReviewer,
    create_session_token,
    derive_csrf_token,
    require_admin,
    verify_csrf_token_value,
    verify_session_token,
)
from app.config import Settings
from app.db.session import get_db
from app.domain.errors import AuthenticationError, ForbiddenError
from app.domain.states import ReviewerRole
from app.main import create_app

pytestmark = pytest.mark.unit

_SECRET = "unit_session_secret_0123456789abcdef_xyz"


def _settings(**overrides: object) -> Settings:
    data: dict[str, object] = {
        "app_env": "test",
        "app_base_url": "http://localhost:8000",
        "database_url": "postgresql+psycopg://leadpilot:unit_pw@localhost:5432/leadpilot",
        "n8n_service_token": _SECRET,
        "session_secret": _SECRET,
        "intake_source_token": _SECRET,
    }
    data.update(overrides)
    return Settings(**data)  # type: ignore[arg-type]


def test_session_token_creation_verification_tamper_and_expiry() -> None:
    settings = _settings(session_ttl_seconds=3600)
    rev_id = uuid.uuid4()
    token, csrf = create_session_token(rev_id, settings, now_ts=1_700_000_000)

    claims = verify_session_token(token, settings, now_ts=1_700_000_100)
    assert claims.reviewer_id == rev_id
    assert derive_csrf_token(claims.sid, settings) == csrf

    # Expired token fails
    with pytest.raises(AuthenticationError, match="expired"):
        verify_session_token(token, settings, now_ts=1_700_003_600)

    # Tampered signature or payload fails
    payload_part, _, sig_part = token.partition(".")
    tampered_sig = sig_part[:-1] + ("A" if sig_part[-1] != "A" else "B")
    with pytest.raises(AuthenticationError):
        verify_session_token(f"{payload_part}.{tampered_sig}", settings, now_ts=1_700_000_100)
    with pytest.raises(AuthenticationError):
        verify_session_token("invalid-token-format", settings, now_ts=1_700_000_100)


def test_csrf_and_admin_rbac_checks() -> None:
    reviewer = AuthenticatedReviewer(
        reviewer_id=uuid.uuid4(),
        email="rev@example.com",
        role=ReviewerRole.REVIEWER,
        csrf_token="expected-csrf-token",
    )
    verify_csrf_token_value("expected-csrf-token", reviewer)
    with pytest.raises(ForbiddenError, match="CSRF"):
        verify_csrf_token_value("wrong-csrf-token", reviewer)
    with pytest.raises(ForbiddenError, match="CSRF"):
        verify_csrf_token_value(None, reviewer)

    with pytest.raises(ForbiddenError, match="Administrator"):
        require_admin(reviewer)

    admin = AuthenticatedReviewer(
        reviewer_id=uuid.uuid4(),
        email="admin@example.com",
        role=ReviewerRole.ADMIN,
        csrf_token="admin-csrf",
    )
    assert require_admin(admin) == admin


def test_unauthenticated_review_routes_reject_or_redirect() -> None:
    app = create_app(_settings())
    mock_db = MagicMock()
    mock_db.get.return_value = None

    def _mock_db() -> Generator[MagicMock, None, None]:
        yield mock_db

    app.dependency_overrides[get_db] = _mock_db
    client = TestClient(app)

    assert client.get("/v1/auth/me").status_code == 401
    assert client.get("/v1/inquiries").status_code == 401
    assert client.get(f"/v1/inquiries/{uuid.uuid4()}").status_code == 401
    assert client.patch(f"/v1/inquiries/{uuid.uuid4()}/proposal", json={}).status_code == 401
    assert client.post(f"/v1/inquiries/{uuid.uuid4()}/decision", json={}).status_code == 401

    ui_queue = client.get("/review", follow_redirects=False)
    assert ui_queue.status_code == 303
    assert ui_queue.headers["location"] == "/login"

    login_page = client.get("/login")
    assert login_page.status_code == 200
    assert "Reviewer Sign In" in login_page.text
    assert "Content-Security-Policy" in login_page.headers
