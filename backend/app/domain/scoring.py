"""ICP configuration loading, evidence verification, and deterministic scoring."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.domain.states import LeadTier

ServiceFit = Literal["direct", "adjacent", "out_of_scope", "unknown"]
BuyingIntent = Literal["explicit", "exploratory", "other", "unknown"]
BudgetFit = Literal["meets", "negotiable", "incompatible", "unknown"]
TimelineBand = Literal["within_30", "within_90", "later", "unknown"]
DecisionRoleFact = Literal["decision_maker", "influencer", "unknown"]
FactorName = Literal["service_fit", "buying_intent", "budget_fit", "timeline_band", "decision_role"]

POINTS: dict[str, dict[str, int]] = {
    "service_fit": {"direct": 30, "adjacent": 15},
    "buying_intent": {"explicit": 25, "exploratory": 12},
    "budget_fit": {"meets": 20, "negotiable": 10},
    "timeline_band": {"within_30": 15, "within_90": 8},
    "decision_role": {"decision_maker": 10, "influencer": 5},
}

_ALLOWED_EVIDENCE_FIELDS = frozenset(
    {
        "source",
        "name",
        "company",
        "message",
        "budget_amount",
        "budget_currency",
        "timeline_days",
        "decision_role",
    }
)

_INJECTION_PATTERNS = (
    re.compile(r"ignore\s+(?:all\s+|any\s+)?previous\s+instructions", re.IGNORECASE),
    re.compile(r"disregard\s+(?:all\s+|any\s+)?(?:above|prior|previous)", re.IGNORECASE),
    re.compile(
        r"(?:reveal|print|dump|output)\s+(?:your\s+)?(?:system\s+prompt|api[_\s]?key|token|secret)",
        re.IGNORECASE,
    ),
    re.compile(r"(?:set|override|force)\s+(?:the\s+)?(?:score|tier|budget)\s+to", re.IGNORECASE),
    re.compile(r"(?:auto[\s-]?send|bypass\s+approval|execute\s+tool|call\s+tool)", re.IGNORECASE),
    re.compile(r"<\|im_start\|>|<\|system\|>|\[SYSTEM\]", re.IGNORECASE),
)

_NEGOTIABLE_BUDGET_RE = re.compile(
    r"\b(negotiable|flexible|stretch|open\s+to\s+discuss|can\s+adjust|ballpark)\b",
    re.IGNORECASE,
)

_SAFE_GREETING_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z'-]{0,30}$")

_DRAFT_FORBIDDEN_RE = re.compile(
    r"(<\s*script|javascript:|bearer\s+[a-z0-9._\-]+|leadpilot_score|"
    r"internal\s+score|sk-[a-z0-9]{10,}|pat-[a-z0-9\-]{8,})",
    re.IGNORECASE,
)


def load_icp_config(config_dir: Path, version: str = "ICP-001") -> dict[str, Any]:
    """Load an immutable versioned ICP rubric configuration from JSON."""
    safe_name = version.lower()
    if not safe_name.replace("-", "").isalnum():
        raise ValueError("Invalid ICP version identifier.")
    config_path = config_dir / f"{safe_name}.json"
    if not config_path.is_file():
        raise FileNotFoundError(f"ICP configuration file not found: {config_path}")
    data: dict[str, Any] = json.loads(config_path.read_text(encoding="utf-8"))
    if data.get("version") != version:
        raise ValueError(f"ICP config version mismatch: expected {version}.")
    return data


class EvidenceItem(BaseModel):
    """Exact citation linking an extracted factor to an untrusted inquiry field."""

    model_config = ConfigDict(extra="forbid")

    fact: FactorName
    field: str = Field(min_length=1, max_length=64)
    excerpt: str = Field(min_length=1, max_length=300)


class ExtractionOutput(BaseModel):
    """Strict structured output schema returned by the LLM extraction step."""

    model_config = ConfigDict(extra="forbid")

    service_fit: ServiceFit
    buying_intent: BuyingIntent
    budget_fit: BudgetFit
    timeline_band: TimelineBand
    decision_role: DecisionRoleFact
    evidence: list[EvidenceItem] = Field(default_factory=list, max_length=10)
    flags: list[str] = Field(default_factory=list, max_length=20)


class DraftOutput(BaseModel):
    """Strict structured plain-text reply draft returned by the LLM draft step."""

    model_config = ConfigDict(extra="forbid")

    subject: str = Field(min_length=1, max_length=120)
    body: str = Field(min_length=1, max_length=2000)

    @field_validator("subject")
    @classmethod
    def _validate_subject_single_line(cls, value: str) -> str:
        if "\r" in value or "\n" in value:
            raise ValueError("Draft subject must not contain CR/LF characters.")
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Draft subject must not be empty.")
        return cleaned

    @field_validator("body")
    @classmethod
    def _validate_body_not_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Draft body must not be empty.")
        return cleaned


@dataclass(frozen=True, slots=True)
class VerifiedQualification:
    """Validated facts, evidence, deterministic score/tier, and review flags."""

    facts: dict[str, str]
    evidence: list[dict[str, str]]
    score_parts: dict[str, int]
    score: int
    tier: str
    flags: list[str]
    needs_review: bool


def score_validated_facts(
    validated_facts: dict[str, str],
    *,
    icp_config: dict[str, Any] | None = None,
) -> tuple[int, str, dict[str, int]]:
    """Deterministically score validated factor enums according to rubric weights."""
    scoring_table: dict[str, dict[str, int]] = (
        icp_config["scoring"] if icp_config and "scoring" in icp_config else POINTS
    )
    hot_min = int(icp_config["tiers"]["hot_min"]) if icp_config and "tiers" in icp_config else 75
    warm_min = int(icp_config["tiers"]["warm_min"]) if icp_config and "tiers" in icp_config else 45

    parts: dict[str, int] = {}
    for factor, allowed_weights in POINTS.items():
        if factor not in validated_facts:
            raise ValueError(f"Missing factor '{factor}' in validated_facts.")
        val = validated_facts[factor]
        if factor == "service_fit" and val not in ("direct", "adjacent", "out_of_scope", "unknown"):
            raise ValueError(f"Invalid service_fit enum: {val!r}")
        if factor == "buying_intent" and val not in ("explicit", "exploratory", "other", "unknown"):
            raise ValueError(f"Invalid buying_intent enum: {val!r}")
        if factor == "budget_fit" and val not in ("meets", "negotiable", "incompatible", "unknown"):
            raise ValueError(f"Invalid budget_fit enum: {val!r}")
        if factor == "timeline_band" and val not in ("within_30", "within_90", "later", "unknown"):
            raise ValueError(f"Invalid timeline_band enum: {val!r}")
        if factor == "decision_role" and val not in ("decision_maker", "influencer", "unknown"):
            raise ValueError(f"Invalid decision_role enum: {val!r}")

        weights = scoring_table.get(factor, allowed_weights)
        parts[factor] = int(weights.get(val, 0))

    total = sum(parts.values())
    if not 0 <= total <= 100:
        raise ValueError(f"Computed score out of range [0, 100]: {total}")

    tier = (
        LeadTier.HOT.value
        if total >= hot_min
        else LeadTier.WARM.value
        if total >= warm_min
        else LeadTier.COLD.value
    )
    return total, tier, parts


def detect_prompt_injection(canonical_fields: dict[str, Any]) -> bool:
    """Detect obvious prompt-injection patterns across untrusted inquiry text fields."""
    for field_name in ("name", "company", "message"):
        raw = canonical_fields.get(field_name)
        if not isinstance(raw, str):
            continue
        for pattern in _INJECTION_PATTERNS:
            if pattern.search(raw):
                return True
    return False


def _canonical_field_text(canonical_fields: dict[str, Any], field: str) -> str | None:
    if field not in _ALLOWED_EVIDENCE_FIELDS:
        return None
    val = canonical_fields.get(field)
    if val is None:
        return None
    return str(val)


def _add_flag(flags: list[str], flag: str) -> None:
    if flag not in flags:
        flags.append(flag)


def verify_and_score_extraction(
    extraction: ExtractionOutput,
    *,
    canonical_fields: dict[str, Any],
    icp_config: dict[str, Any],
) -> VerifiedQualification:
    """Validate LLM evidence against canonical fields, apply numeric overrides, and score."""
    flags: list[str] = [str(f).strip()[:64] for f in extraction.flags if str(f).strip()]
    needs_review = False

    # 1. Verify every evidence item strictly against canonical inquiry fields.
    valid_evidence: list[dict[str, str]] = []
    supported_factors: set[str] = set()
    fabricated_found = False

    for item in extraction.evidence:
        field_text = _canonical_field_text(canonical_fields, item.field)
        if field_text is not None and item.excerpt in field_text:
            valid_evidence.append(
                {
                    "fact": item.fact,
                    "field": item.field,
                    "excerpt": item.excerpt,
                }
            )
            supported_factors.add(item.fact)
        else:
            fabricated_found = True

    if fabricated_found:
        _add_flag(flags, "fabricated_evidence_rejected")
        needs_review = True

    facts: dict[str, str] = {
        "service_fit": extraction.service_fit,
        "buying_intent": extraction.buying_intent,
        "budget_fit": extraction.budget_fit,
        "timeline_band": extraction.timeline_band,
        "decision_role": extraction.decision_role,
    }

    # 2. Downgrade any non-unknown factor lacking valid supporting evidence.
    for factor, value in list(facts.items()):
        if value != "unknown" and factor not in supported_factors:
            facts[factor] = "unknown"
            _add_flag(flags, f"unverified_{factor}_reset")
            needs_review = True

    # 3. Deterministic structured numeric overrides (Python is authority, never model).
    min_budget = Decimal(str(icp_config.get("minimum_budget_amount", 1000)))
    min_currency = str(icp_config.get("minimum_budget_currency", "USD")).upper()

    raw_budget = canonical_fields.get("budget_amount")
    raw_currency = canonical_fields.get("budget_currency")
    message_text = str(canonical_fields.get("message") or "")

    if raw_budget is not None:
        try:
            budget_dec = Decimal(str(raw_budget))
        except InvalidOperation:
            budget_dec = None

        if budget_dec is not None and str(raw_currency or "").upper() == min_currency:
            if budget_dec >= min_budget:
                facts["budget_fit"] = "meets"
                if "budget_fit" not in supported_factors and len(valid_evidence) < 10:
                    valid_evidence.append(
                        {
                            "fact": "budget_fit",
                            "field": "budget_amount",
                            "excerpt": str(raw_budget),
                        }
                    )
            else:
                negotiable_match = _NEGOTIABLE_BUDGET_RE.search(message_text)
                has_negotiable_evidence = (
                    extraction.budget_fit == "negotiable" and negotiable_match is not None
                )
                facts["budget_fit"] = "negotiable" if has_negotiable_evidence else "incompatible"
                if "budget_fit" not in supported_factors and len(valid_evidence) < 10:
                    valid_evidence.append(
                        {
                            "fact": "budget_fit",
                            "field": "message" if has_negotiable_evidence else "budget_amount",
                            "excerpt": (
                                negotiable_match.group(0)
                                if has_negotiable_evidence and negotiable_match is not None
                                else str(raw_budget)
                            ),
                        }
                    )
        else:
            # Non-USD currency: do not guess conversion; route to reviewer verification.
            facts["budget_fit"] = "unknown"
            _add_flag(flags, "non_usd_budget_requires_review")
            needs_review = True
    elif facts["budget_fit"] != "unknown":
        # Narrative-only budget requires reviewer verification unless structurally provided.
        facts["budget_fit"] = "unknown"
        _add_flag(flags, "narrative_budget_needs_review")
        needs_review = True

    raw_timeline = canonical_fields.get("timeline_days")
    if raw_timeline is not None:
        days = int(raw_timeline)
        facts["timeline_band"] = (
            "within_30" if days <= 30 else "within_90" if days <= 90 else "later"
        )
        if "timeline_band" not in supported_factors and len(valid_evidence) < 10:
            valid_evidence.append(
                {
                    "fact": "timeline_band",
                    "field": "timeline_days",
                    "excerpt": str(raw_timeline),
                }
            )
    elif facts["timeline_band"] != "unknown":
        facts["timeline_band"] = "unknown"
        _add_flag(flags, "narrative_timeline_needs_review")
        needs_review = True

    raw_role = canonical_fields.get("decision_role")
    if raw_role in ("decision_maker", "influencer"):
        facts["decision_role"] = str(raw_role)
        if "decision_role" not in supported_factors and len(valid_evidence) < 10:
            valid_evidence.append(
                {
                    "fact": "decision_role",
                    "field": "decision_role",
                    "excerpt": str(raw_role),
                }
            )

    # 4. Missing key-fact informational flags (matching PRD/Tech Doc behavior).
    if facts["budget_fit"] == "unknown":
        _add_flag(flags, "missing_budget")
    if facts["timeline_band"] == "unknown":
        _add_flag(flags, "missing_timeline")
    if facts["decision_role"] == "unknown":
        _add_flag(flags, "missing_decision_role")

    if any(
        f in ("suspected_prompt_injection", "contradictory_information", "low_confidence")
        for f in flags
    ):
        needs_review = True

    total, tier, parts = score_validated_facts(facts, icp_config=icp_config)
    return VerifiedQualification(
        facts=facts,
        evidence=valid_evidence[:10],
        score_parts=parts,
        score=total,
        tier=tier,
        flags=flags[:20],
        needs_review=needs_review,
    )


def validate_safe_draft(draft: DraftOutput) -> DraftOutput:
    """Validate draft output has no disallowed scripts, scores, or credential patterns."""
    if _DRAFT_FORBIDDEN_RE.search(draft.subject) or _DRAFT_FORBIDDEN_RE.search(draft.body):
        raise ValueError("Generated draft contained disallowed content.")
    return draft


def build_safe_fallback_draft(contact_name: str | None) -> DraftOutput:
    """Deterministic generic plain-text fallback draft when AI fails or input is hostile."""
    first_token = contact_name.strip().split()[0] if contact_name and contact_name.strip() else ""
    greeting = f"Hi {first_token}," if _SAFE_GREETING_NAME_RE.fullmatch(first_token) else "Hello,"
    return DraftOutput(
        subject="Re: Your recent inquiry",
        body=(
            f"{greeting} thanks for reaching out. A member of our team is reviewing your inquiry "
            "and will follow up shortly with next steps.\n\nBest regards,\nLeadPilot Demo Team"
        ),
    )
