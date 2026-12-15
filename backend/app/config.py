"""Validated environment configuration for LeadPilot AI."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from pydantic import AnyHttpUrl, EmailStr, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

AppEnv = Literal["development", "test", "staging", "production"]
EmailProvider = Literal["smtp", "disabled"]
LlmProvider = Literal["openai", "mock"]

_PLACEHOLDER_MARKERS = ("change_me", "replace_me", "placeholder", "your_secret")
_BACKEND_ROOT = Path(__file__).resolve().parents[1]


def _resolve_asset_dir(folder_name: str) -> Path:
    for base in (_BACKEND_ROOT, _BACKEND_ROOT.parent):
        candidate = base / folder_name
        if candidate.is_dir():
            return candidate
    return Path("/app") / folder_name


_DEFAULT_ENV_FILE = _BACKEND_ROOT.parent / "infra" / ".env"


def _looks_like_placeholder(value: str) -> bool:
    lowered = value.strip().lower()
    if not lowered:
        return True
    return any(marker in lowered for marker in _PLACEHOLDER_MARKERS)


class Settings(BaseSettings):
    """Application settings loaded from environment variables with strict validation."""

    model_config = SettingsConfigDict(
        env_file=str(_DEFAULT_ENV_FILE) if _DEFAULT_ENV_FILE.exists() else None,
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_env: AppEnv = "development"
    app_base_url: AnyHttpUrl = Field(default="http://localhost:8000")  # type: ignore[assignment]
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"

    database_url: SecretStr

    n8n_service_token: SecretStr
    session_secret: SecretStr
    intake_source_token: SecretStr

    llm_provider: LlmProvider = "openai"
    llm_model: str = Field(default="gpt-4o-mini", min_length=1, max_length=128)
    llm_api_key: SecretStr | None = None
    llm_dry_run: bool = True

    hubspot_token: SecretStr | None = None
    crm_dry_run: bool = True

    email_dry_run: bool = True
    external_actions_paused: bool = False
    email_provider: EmailProvider = "smtp"
    smtp_host: str = Field(default="mailpit", min_length=1, max_length=255)
    smtp_port: int = Field(default=1025, ge=1, le=65535)
    smtp_username: str = ""
    smtp_password: SecretStr | None = None
    email_from: EmailStr = "demo@example.com"

    # --- OIDC SSO & Admin MFA (recommended before public pilot) ---
    oidc_enabled: bool = False
    oidc_issuer: str | None = None
    oidc_client_id: str | None = None
    oidc_client_secret: SecretStr | None = None
    oidc_redirect_uri: AnyHttpUrl | None = None
    oidc_authorize_url: str | None = None
    oidc_token_url: str | None = None
    oidc_jwks_url: str | None = None
    oidc_require_admin_mfa: bool = True
    allow_local_password_login: bool = True

    # --- External Incident Paging Alerts ---
    alert_webhook_url: str | None = None
    alert_webhook_secret: SecretStr | None = None
    alert_dry_run: bool = True

    approval_ttl_hours: int = Field(default=48, ge=1, le=720)
    session_ttl_seconds: int = Field(default=28_800, ge=300, le=604_800)
    raw_data_retention_days: int = Field(default=90, ge=1, le=3650)
    audit_retention_days: int = Field(default=180, ge=1, le=3650)
    job_lease_seconds: int = Field(default=120, ge=10, le=3600)
    job_max_attempts: int = Field(default=5, ge=1, le=20)

    max_intake_body_bytes: int = Field(default=32_768, ge=1024, le=1_048_576)
    allowed_intake_sources: tuple[str, ...] = ("website", "webhook", "api")

    config_dir: Path = Field(default_factory=lambda: _resolve_asset_dir("config"))
    prompts_dir: Path = Field(default_factory=lambda: _resolve_asset_dir("prompts"))

    @model_validator(mode="after")
    def _validate_security_and_consistency(self) -> Settings:
        db_url = self.database_url.get_secret_value().strip()
        if not (db_url.startswith("postgresql+psycopg://") or db_url.startswith("postgresql://")):
            raise ValueError("DATABASE_URL must use postgresql+psycopg:// or postgresql:// scheme.")
        if _looks_like_placeholder(db_url):
            raise ValueError("DATABASE_URL contains an unreplaced placeholder value.")

        for field_name in ("n8n_service_token", "session_secret", "intake_source_token"):
            secret: SecretStr = getattr(self, field_name)
            raw = secret.get_secret_value()
            if _looks_like_placeholder(raw):
                raise ValueError(
                    f"{field_name.upper()} must be replaced with a generated secret value."
                )

        if self.audit_retention_days < self.raw_data_retention_days:
            raise ValueError("AUDIT_RETENTION_DAYS must be >= RAW_DATA_RETENTION_DAYS.")

        if self.oidc_enabled:
            required_oidc = (
                ("OIDC_ISSUER", self.oidc_issuer),
                ("OIDC_CLIENT_ID", self.oidc_client_id),
                ("OIDC_REDIRECT_URI", self.oidc_redirect_uri),
                ("OIDC_AUTHORIZE_URL", self.oidc_authorize_url),
                ("OIDC_TOKEN_URL", self.oidc_token_url),
                ("OIDC_JWKS_URL", self.oidc_jwks_url),
            )
            for name, val in required_oidc:
                if val is None or not str(val).strip():
                    raise ValueError(f"{name} is required when OIDC_ENABLED=true.")
            if (
                self.oidc_client_secret is None
                or not self.oidc_client_secret.get_secret_value().strip()
            ):
                raise ValueError("OIDC_CLIENT_SECRET is required when OIDC_ENABLED=true.")

        if self.app_env in ("staging", "production"):
            if not str(self.app_base_url).startswith("https://"):
                raise ValueError("APP_BASE_URL must use https:// in staging and production.")

            if not self.allow_local_password_login and not self.oidc_enabled:
                raise ValueError(
                    "Either OIDC_ENABLED or ALLOW_LOCAL_PASSWORD_LOGIN must be enabled."
                )

            if self.oidc_enabled:
                for name, val in (
                    ("OIDC_ISSUER", self.oidc_issuer),
                    ("OIDC_REDIRECT_URI", self.oidc_redirect_uri),
                    ("OIDC_AUTHORIZE_URL", self.oidc_authorize_url),
                    ("OIDC_TOKEN_URL", self.oidc_token_url),
                    ("OIDC_JWKS_URL", self.oidc_jwks_url),
                ):
                    if not str(val).startswith("https://"):
                        raise ValueError(f"{name} must use https:// in {self.app_env}.")

            if (
                self.alert_webhook_url
                and not self.alert_dry_run
                and not self.alert_webhook_url.startswith("https://")
            ):
                raise ValueError("ALERT_WEBHOOK_URL must use https:// in staging and production.")

            for field_name in ("n8n_service_token", "session_secret", "intake_source_token"):
                raw = getattr(self, field_name).get_secret_value()
                if len(raw) < 32:
                    raise ValueError(
                        f"{field_name.upper()} must be at least 32 characters in {self.app_env}."
                    )

            if not self.crm_dry_run and (
                self.hubspot_token is None or not self.hubspot_token.get_secret_value().strip()
            ):
                raise ValueError("HUBSPOT_TOKEN is required when CRM_DRY_RUN=false.")

            if not self.llm_dry_run and (
                self.llm_api_key is None or not self.llm_api_key.get_secret_value().strip()
            ):
                raise ValueError("LLM_API_KEY is required when LLM_DRY_RUN=false.")

            if not self.email_dry_run:
                if self.email_provider == "disabled":
                    raise ValueError("EMAIL_PROVIDER cannot be disabled when EMAIL_DRY_RUN=false.")
                sender_domain = str(self.email_from).rsplit("@", maxsplit=1)[-1].lower()
                if sender_domain in ("example.com", "example.org", "example.net"):
                    raise ValueError(
                        "EMAIL_FROM must use a verified non-example sender domain "
                        "when EMAIL_DRY_RUN=false."
                    )

        return self

    def sqlalchemy_database_url(self) -> str:
        """Return the validated PostgreSQL connection URL for SQLAlchemy/Alembic."""
        return self.database_url.get_secret_value()

    def safe_summary(self) -> dict[str, Any]:
        """Return non-sensitive operational configuration summary for diagnostics."""
        return {
            "app_env": self.app_env,
            "app_base_url": str(self.app_base_url),
            "crm_dry_run": self.crm_dry_run,
            "email_dry_run": self.email_dry_run,
            "llm_dry_run": self.llm_dry_run,
            "external_actions_paused": self.external_actions_paused,
            "email_provider": self.email_provider,
            "llm_provider": self.llm_provider,
            "llm_model": self.llm_model,
            "oidc_enabled": self.oidc_enabled,
            "oidc_require_admin_mfa": self.oidc_require_admin_mfa,
            "allow_local_password_login": self.allow_local_password_login,
            "alert_dry_run": self.alert_dry_run,
            "alert_webhook_configured": bool(self.alert_webhook_url),
            "approval_ttl_hours": self.approval_ttl_hours,
            "raw_data_retention_days": self.raw_data_retention_days,
            "audit_retention_days": self.audit_retention_days,
            "job_lease_seconds": self.job_lease_seconds,
            "job_max_attempts": self.job_max_attempts,
        }


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached validated application settings."""
    return Settings()
