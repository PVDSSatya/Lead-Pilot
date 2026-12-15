"""Unit tests for logging redaction, Argon2id password hashing, canonical JSON, and auth."""

from __future__ import annotations

import json
import logging

import pytest

from app.auth import (
    extract_bearer_token,
    hash_password,
    verify_constant_time_token,
    verify_password,
)
from app.domain.errors import AuthenticationError
from app.domain.models import canonical_json_dumps, sha256_canonical
from app.domain.validation import normalize_email_address
from app.logging_config import JsonRedactingFormatter, request_id_ctx

pytestmark = pytest.mark.unit


def test_json_redacting_formatter_scrubs_secrets_and_pii() -> None:
    formatter = JsonRedactingFormatter()
    token = request_id_ctx.set("req-log-test")
    try:
        record = logging.LogRecord(
            name="leadpilot.test",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="Auth Bearer super-secret-jwt dsn postgresql+psycopg://leadpilot:my_pw@postgres:5432/db",
            args=(),
            exc_info=None,
        )
        record.email = "alice@example.com"
        record.api_key = "sk-live-123"
        record.nested = {"password": "pw", "safe_count": 3}

        rendered = json.loads(formatter.format(record))
        assert rendered["request_id"] == "req-log-test"
        assert rendered["email"] == "[REDACTED]"
        assert rendered["api_key"] == "[REDACTED]"
        assert rendered["nested"] == {"password": "[REDACTED]", "safe_count": 3}
        assert "super-secret-jwt" not in rendered["message"]
        assert "my_pw" not in rendered["message"]
    finally:
        request_id_ctx.reset(token)


def test_argon2id_password_hashing_and_verification() -> None:
    hashed = hash_password("StrongTestPass!23")
    assert hashed.startswith("$argon2id$")
    assert verify_password(hashed, "StrongTestPass!23") is True
    assert verify_password(hashed, "WrongPassword!23") is False
    assert verify_password("not-a-valid-hash", "StrongTestPass!23") is False

    with pytest.raises(ValueError, match="at least 8"):
        hash_password("short")


def test_bearer_extraction_and_constant_time_comparison() -> None:
    assert extract_bearer_token("Bearer abc123") == "abc123"
    assert verify_constant_time_token("abc123", "abc123") is True
    assert verify_constant_time_token("abc123", "abc124") is False

    with pytest.raises(AuthenticationError):
        extract_bearer_token(None)
    with pytest.raises(AuthenticationError):
        extract_bearer_token("Basic abc123")


def test_canonical_json_and_sha256_are_deterministic() -> None:
    a = {"b": 2, "a": "hello", "nested": {"z": True, "a": None}}
    b = {"nested": {"a": None, "z": True}, "a": "hello", "b": 2}
    assert canonical_json_dumps(a) == canonical_json_dumps(b)
    digest = sha256_canonical(a)
    assert len(digest) == 64
    assert digest == sha256_canonical(b)


def test_email_normalization_preserves_plus_tags_and_dots() -> None:
    assert (
        normalize_email_address("  Alex.Example+sales@Example.COM ")
        == "alex.example+sales@example.com"
    )
    assert normalize_email_address("User@Bücher.example") == "user@xn--bcher-kva.example"

    with pytest.raises(ValueError):
        normalize_email_address("not-an-email")
