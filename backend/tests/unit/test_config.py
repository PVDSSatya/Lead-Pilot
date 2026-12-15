"""Unit tests for validated settings and ICP configuration loading."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.config import Settings
from app.domain.scoring import load_icp_config
from tests.conftest import CONFIG_DIR

pytestmark = pytest.mark.unit

_VALID_SECRET = "a_very_secure_random_test_secret_token_32_plus_chars"


def _base_kwargs(**overrides: object) -> dict[str, object]:
    data: dict[str, object] = {
        "app_env": "development",
        "app_base_url": "http://localhost:8000",
        "database_url": "postgresql+psycopg://leadpilot:test_db_pw@localhost:5432/leadpilot",
        "n8n_service_token": _VALID_SECRET,
        "session_secret": _VALID_SECRET,
        "intake_source_token": _VALID_SECRET,
    }
    data.update(overrides)
    return data


def test_settings_default_dry_run_flags_enabled() -> None:
    settings = Settings(**_base_kwargs())  # type: ignore[arg-type]
    assert settings.crm_dry_run is True
    assert settings.email_dry_run is True
    assert settings.llm_dry_run is True
    assert settings.external_actions_paused is False


def test_settings_reject_placeholder_secrets() -> None:
    with pytest.raises(ValidationError, match=r"placeholder|generated secret"):
        Settings(**_base_kwargs(session_secret="CHANGE_ME_SESSION_SECRET"))  # type: ignore[arg-type]

    with pytest.raises(ValidationError, match="placeholder"):
        Settings(
            **_base_kwargs(
                database_url="postgresql+psycopg://leadpilot:CHANGE_ME@postgres:5432/leadpilot"
            )  # type: ignore[arg-type]
        )


def test_settings_reject_non_postgres_database_url() -> None:
    with pytest.raises(ValidationError, match="postgresql"):
        Settings(**_base_kwargs(database_url="sqlite:///./local.db"))  # type: ignore[arg-type]


def test_settings_enforce_production_https_and_secret_lengths() -> None:
    with pytest.raises(ValidationError, match="https://"):
        Settings(
            **_base_kwargs(app_env="production", app_base_url="http://leadpilot.example.com")  # type: ignore[arg-type]
        )

    with pytest.raises(ValidationError, match="at least 32 characters"):
        Settings(
            **_base_kwargs(
                app_env="production",
                app_base_url="https://leadpilot.example.com",
                session_secret="short_secret",
            )  # type: ignore[arg-type]
        )


def test_settings_require_provider_tokens_when_dry_run_disabled_in_prod() -> None:
    with pytest.raises(ValidationError, match="HUBSPOT_TOKEN"):
        Settings(
            **_base_kwargs(
                app_env="production",
                app_base_url="https://leadpilot.example.com",
                crm_dry_run=False,
            )  # type: ignore[arg-type]
        )

    with pytest.raises(ValidationError, match="LLM_API_KEY"):
        Settings(
            **_base_kwargs(
                app_env="production",
                app_base_url="https://leadpilot.example.com",
                llm_dry_run=False,
            )  # type: ignore[arg-type]
        )


def test_settings_safe_summary_masks_secrets() -> None:
    settings = Settings(**_base_kwargs(hubspot_token="pat-secret-value"))  # type: ignore[arg-type]
    summary = settings.safe_summary()
    rendered = f"{summary!r} {settings!r}"
    assert _VALID_SECRET not in rendered
    assert "test_db_pw" not in rendered
    assert "pat-secret-value" not in rendered


def test_settings_reject_audit_retention_shorter_than_raw_retention() -> None:
    with pytest.raises(ValidationError, match="AUDIT_RETENTION_DAYS"):
        Settings(
            **_base_kwargs(raw_data_retention_days=90, audit_retention_days=30)  # type: ignore[arg-type]
        )


def test_load_icp_config_reads_icp_001() -> None:
    icp = load_icp_config(CONFIG_DIR, "ICP-001")
    assert icp["version"] == "ICP-001"
    assert icp["minimum_budget_amount"] == 1000
    assert icp["tiers"]["hot_min"] == 75
    assert icp["tiers"]["warm_min"] == 45
