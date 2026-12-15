"""Input normalization, strict request contracts, and intake validation rules."""

from __future__ import annotations

import re
from collections.abc import Sequence
from decimal import Decimal
from typing import Annotated, Any, Literal

from email_validator import EmailNotValidError, validate_email
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator, model_validator

from app.domain.states import CommunicationPermission

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_MESSAGE_BAD_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_SOURCE_RE = re.compile(r"^[a-z0-9_-]{1,64}$")
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")

_UNSUBSCRIBE_RE = re.compile(
    r"\b("
    r"unsubscribe|opt[\s-]?out|"
    r"remove\s+me\s+from\s+(?:your\s+|all\s+)?(?:list|lists|emails?|communications?)|"
    r"stop\s+(?:emailing|contacting)\s+me|"
    r"do\s+not\s+contact"
    r")\b",
    re.IGNORECASE,
)
_URL_RE = re.compile(r"https?://", re.IGNORECASE)

_MAX_BUDGET = Decimal("1000000000")


def normalize_email_address(raw_email: str) -> str:
    """Validate and normalize an email address per MVP policy.

    Trims whitespace, checks RFC syntax without DNS/MX lookups, converts IDN
    domains to lowercase ASCII punycode, and lowercases the local part while
    preserving dots and plus tags.
    """
    if not isinstance(raw_email, str):
        raise ValueError("Email must be a string.")
    trimmed = raw_email.strip()
    if not trimmed or len(trimmed) > 254 or _CONTROL_CHAR_RE.search(trimmed):
        raise ValueError("Email address is invalid.")
    try:
        info = validate_email(trimmed, check_deliverability=False, allow_smtputf8=True)
    except EmailNotValidError as exc:
        raise ValueError("Email address is invalid.") from exc
    domain_ascii = info.ascii_domain.lower()
    normalized = f"{info.local_part.lower()}@{domain_ascii}"
    if len(normalized) > 254:
        raise ValueError("Email address exceeds 254 characters.")
    return normalized


def _reject_bool_for_int(value: Any) -> Any:
    if isinstance(value, bool):
        raise ValueError("Boolean is not allowed for integer fields.")
    if isinstance(value, float) and not value.is_integer():
        raise ValueError("Value must be a whole integer.")
    return value


def _reject_bool_for_decimal(value: Any) -> Any:
    if isinstance(value, bool):
        raise ValueError("Boolean is not allowed for decimal fields.")
    return value


def _strip_single_line(value: Any, *, field_name: str, allow_empty: bool = False) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string.")
    cleaned = value.strip()
    if _CONTROL_CHAR_RE.search(cleaned):
        raise ValueError(f"{field_name} contains disallowed control characters.")
    if not cleaned:
        if allow_empty:
            return None
        raise ValueError(f"{field_name} must not be empty.")
    return cleaned


def _strip_required_single_line(value: Any, *, field_name: str) -> str:
    cleaned = _strip_single_line(value, field_name=field_name, allow_empty=False)
    if cleaned is None:
        raise ValueError(f"{field_name} must not be empty.")
    return cleaned


StrictTimelineInt = Annotated[int, BeforeValidator(_reject_bool_for_int)]
StrictBudgetDecimal = Annotated[Decimal, BeforeValidator(_reject_bool_for_decimal)]


class IntakeRequest(BaseModel):
    """Strict inbound lead intake payload contract (mass-assignment protected)."""

    model_config = ConfigDict(extra="forbid")

    source: str = Field(min_length=1, max_length=64)
    source_event_id: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=120)
    email: str = Field(min_length=3, max_length=254)
    company: str | None = Field(default=None, max_length=160)
    message: str = Field(min_length=1, max_length=5000)
    budget_amount: StrictBudgetDecimal | None = Field(default=None)
    budget_currency: str | None = Field(default=None, max_length=3)
    timeline_days: StrictTimelineInt | None = Field(default=None, ge=0, le=3650)
    decision_role: Literal["decision_maker", "influencer", "unknown"] | None = None
    communication_permission: CommunicationPermission = CommunicationPermission.UNKNOWN
    privacy_notice_version: str | None = Field(default=None, max_length=64)

    @field_validator("source", mode="before")
    @classmethod
    def _validate_source_format(cls, value: Any) -> str:
        cleaned = _strip_required_single_line(value, field_name="source")
        lowered = cleaned.lower()
        if not _SOURCE_RE.fullmatch(lowered):
            raise ValueError("source must contain only lowercase alphanumeric, '_' or '-' chars.")
        return lowered

    @field_validator("source_event_id", mode="before")
    @classmethod
    def _validate_source_event_id(cls, value: Any) -> str:
        return _strip_required_single_line(value, field_name="source_event_id")

    @field_validator("name", mode="before")
    @classmethod
    def _validate_name(cls, value: Any) -> str:
        return _strip_required_single_line(value, field_name="name")

    @field_validator("email", mode="before")
    @classmethod
    def _validate_email_field(cls, value: Any) -> str:
        if not isinstance(value, str):
            raise ValueError("Email address is invalid.")
        return normalize_email_address(value)

    @field_validator("company", mode="before")
    @classmethod
    def _validate_company(cls, value: Any) -> str | None:
        return _strip_single_line(value, field_name="company", allow_empty=True)

    @field_validator("message", mode="before")
    @classmethod
    def _validate_message(cls, value: Any) -> str:
        if not isinstance(value, str):
            raise ValueError("message must be a string.")
        cleaned = value.strip()
        if _MESSAGE_BAD_CONTROL_RE.search(cleaned):
            raise ValueError("message contains disallowed control characters.")
        if not cleaned:
            raise ValueError("message must not be empty.")
        return cleaned

    @field_validator("budget_amount")
    @classmethod
    def _validate_budget_amount(cls, value: Decimal | None) -> Decimal | None:
        if value is None:
            return None
        if not value.is_finite():
            raise ValueError("budget_amount must be finite.")
        if value < Decimal("0") or value > _MAX_BUDGET:
            raise ValueError("budget_amount must be between 0 and 1000000000.")
        return value

    @field_validator("budget_currency", mode="before")
    @classmethod
    def _validate_budget_currency(cls, value: Any) -> str | None:
        cleaned = _strip_single_line(value, field_name="budget_currency", allow_empty=True)
        if cleaned is None:
            return None
        upper = cleaned.upper()
        if not _CURRENCY_RE.fullmatch(upper):
            raise ValueError("budget_currency must be a 3-letter ISO currency code.")
        return upper

    @field_validator("privacy_notice_version", mode="before")
    @classmethod
    def _validate_privacy_notice_version(cls, value: Any) -> str | None:
        return _strip_single_line(value, field_name="privacy_notice_version", allow_empty=True)

    @model_validator(mode="after")
    def _validate_budget_currency_pair(self) -> IntakeRequest:
        if self.budget_amount is not None and self.budget_currency is None:
            raise ValueError("budget_currency is required when budget_amount is provided.")
        return self

    def to_canonical_payload(self) -> dict[str, Any]:
        """Return deterministic JSON-safe dictionary used for request_hash and raw_payload."""
        budget_json: int | str | None
        if self.budget_amount is None:
            budget_json = None
        elif self.budget_amount == self.budget_amount.to_integral_value():
            budget_json = int(self.budget_amount)
        else:
            budget_json = format(self.budget_amount.normalize(), "f")

        return {
            "source": self.source,
            "source_event_id": self.source_event_id,
            "name": self.name,
            "email": self.email,
            "company": self.company,
            "message": self.message,
            "budget_amount": budget_json,
            "budget_currency": self.budget_currency,
            "timeline_days": self.timeline_days,
            "decision_role": self.decision_role,
            "communication_permission": self.communication_permission.value,
            "privacy_notice_version": self.privacy_notice_version,
        }


def is_allowed_source(source: str, allowed_sources: Sequence[str]) -> bool:
    """Verify normalized source is in the configured allowlist."""
    return source in {s.strip().lower() for s in allowed_sources}


def detect_quarantine_reason(intake: IntakeRequest) -> str | None:
    """Detect explicit unsubscribe/opt-out or obvious link-spam signals for quarantine."""
    if _UNSUBSCRIBE_RE.search(intake.message):
        return "explicit_unsubscribe_request"
    if len(_URL_RE.findall(intake.message)) >= 4:
        return "excessive_links_spam"
    return None


def classify_validation_error(errors: Sequence[Any]) -> tuple[str, str, list[str]]:
    """Map Pydantic validation errors to a safe error code, message, and field list."""
    fields: list[str] = []
    has_email_error = False
    for err in errors:
        loc = err.get("loc", ())
        field_name = ".".join(str(part) for part in loc if part != "body") or "payload"
        if field_name not in fields:
            fields.append(field_name)
        if "email" in loc:
            has_email_error = True

    if has_email_error:
        return ("INVALID_EMAIL", "Email is invalid.", fields)
    return ("VALIDATION_ERROR", "Intake payload validation failed.", fields)
