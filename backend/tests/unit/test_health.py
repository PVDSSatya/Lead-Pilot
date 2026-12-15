"""Unit tests for FastAPI health, readiness, headers, and error contracts."""

from __future__ import annotations

from collections.abc import Generator
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.db.session import get_db
from app.main import create_app

pytestmark = pytest.mark.unit

_TEST_SECRET = "unit_test_secret_token_0123456789_abcdef"


def _make_settings() -> Settings:
    return Settings(
        app_env="test",
        app_base_url="http://localhost:8000",
        database_url="postgresql+psycopg://leadpilot:unit_test_pw@localhost:5432/leadpilot",
        n8n_service_token=_TEST_SECRET,
        session_secret=_TEST_SECRET,
        intake_source_token=_TEST_SECRET,
    )


def _dummy_db() -> Generator[object, None, None]:
    yield object()


def test_healthz_returns_dry_run_status_and_security_headers() -> None:
    app = create_app(_make_settings())
    client = TestClient(app)

    response = client.get("/healthz", headers={"X-Request-ID": "req-unit-001"})
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["dry_run"] == {"crm": True, "email": True, "llm": True}
    assert body["external_actions_paused"] is False
    assert body["request_id"] == "req-unit-001"

    assert response.headers["X-Request-ID"] == "req-unit-001"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["X-Frame-Options"] == "DENY"
    assert response.headers["Referrer-Policy"] == "no-referrer"
    assert response.headers["Cache-Control"] == "no-store"


def test_invalid_request_id_header_is_replaced_with_uuid() -> None:
    app = create_app(_make_settings())
    client = TestClient(app)

    response = client.get("/healthz", headers={"X-Request-ID": "bad id with spaces"})
    assert response.status_code == 200
    req_id = response.json()["request_id"]
    assert req_id != "bad id with spaces"
    assert len(req_id) == 36


def test_readyz_returns_200_when_db_ok_and_503_when_unavailable() -> None:
    app = create_app(_make_settings())
    app.dependency_overrides[get_db] = _dummy_db
    client = TestClient(app)

    with patch("app.api.health.check_database_readiness", return_value=True):
        ok_resp = client.get("/readyz")
    assert ok_resp.status_code == 200
    assert ok_resp.json()["status"] == "ready"

    with patch("app.api.health.check_database_readiness", return_value=False):
        fail_resp = client.get("/readyz", headers={"X-Request-ID": "req-db-down"})
    assert fail_resp.status_code == 503
    assert fail_resp.json() == {
        "error": {
            "code": "DATABASE_UNAVAILABLE",
            "message": "Database is unavailable.",
        },
        "request_id": "req-db-down",
    }
    assert fail_resp.headers["X-Request-ID"] == "req-db-down"


def test_not_found_uses_standard_error_contract() -> None:
    app = create_app(_make_settings())
    client = TestClient(app)

    response = client.get("/does-not-exist", headers={"X-Request-ID": "req-404"})
    assert response.status_code == 404
    assert response.json() == {
        "error": {"code": "NOT_FOUND", "message": "Not Found"},
        "request_id": "req-404",
    }


def test_intake_body_size_limit_rejects_oversized_content_length() -> None:
    app = create_app(_make_settings())
    client = TestClient(app)

    response = client.post(
        "/v1/intake",
        headers={"Content-Length": "40000", "X-Request-ID": "req-big"},
        content=b"{}",
    )
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "PAYLOAD_TOO_LARGE"
    assert response.json()["request_id"] == "req-big"
