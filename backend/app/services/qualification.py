"""AI qualification, evidence verification, deterministic scoring, and reply drafting."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from app.adapters.llm import (
    LlmAdapter,
    LlmConfigurationError,
    LlmMalformedOrRefusalError,
    build_sanitized_extraction_input,
)
from app.domain.scoring import (
    DraftOutput,
    build_safe_fallback_draft,
    detect_prompt_injection,
    verify_and_score_extraction,
)
from app.domain.states import CommunicationPermission, InquiryStatus

_SIMPLE_NAME_TOKEN_RE = re.compile(r"^[A-Za-z][A-Za-z'-]{0,40}$")


@dataclass(frozen=True, slots=True)
class QualificationOutcome:
    """Complete qualification assessment output ready for fenced DB persistence."""

    rubric_version: str
    model_id: str | None
    prompt_version: str | None
    prompt_tokens: int
    completion_tokens: int
    facts: dict[str, str]
    evidence: list[dict[str, str]]
    score_parts: dict[str, int] | None
    score: int | None
    tier: str | None
    flags: list[str]
    proposed_payload: dict[str, Any]
    target_status: InquiryStatus
    outcome: str


def _unknown_facts() -> dict[str, str]:
    return {
        "service_fit": "unknown",
        "buying_intent": "unknown",
        "budget_fit": "unknown",
        "timeline_band": "unknown",
        "decision_role": "unknown",
    }


def _build_proposed_crm_payload(
    *,
    contact_email: str,
    contact_name: str | None,
    contact_company: str | None,
    source: str,
    score: int | None,
    tier: str | None,
    icp_config: dict[str, Any],
) -> dict[str, Any]:
    allowed = set(
        icp_config.get(
            "hubspot_allowed_properties",
            [
                "email",
                "firstname",
                "lastname",
                "company",
                "leadpilot_score",
                "leadpilot_tier",
                "leadpilot_source",
            ],
        )
    )
    crm: dict[str, Any] = {}
    if "email" in allowed:
        crm["email"] = contact_email

    # Do not guess ambiguous multi-token name splits; split only clear 2-word names.
    if contact_name:
        tokens = contact_name.strip().split()
        if (
            len(tokens) == 2
            and _SIMPLE_NAME_TOKEN_RE.fullmatch(tokens[0])
            and _SIMPLE_NAME_TOKEN_RE.fullmatch(tokens[1])
        ):
            if "firstname" in allowed:
                crm["firstname"] = tokens[0]
            if "lastname" in allowed:
                crm["lastname"] = tokens[1]

    if contact_company and "company" in allowed:
        crm["company"] = contact_company
    if score is not None and "leadpilot_score" in allowed:
        crm["leadpilot_score"] = score
    if tier is not None and "leadpilot_tier" in allowed:
        crm["leadpilot_tier"] = tier
    if source and "leadpilot_source" in allowed:
        crm["leadpilot_source"] = source

    return crm


def _build_proposed_payload(
    *,
    contact_email: str,
    contact_name: str | None,
    contact_company: str | None,
    communication_permission: str,
    suppressed: bool,
    source: str,
    score: int | None,
    tier: str | None,
    draft: DraftOutput,
    icp_config: dict[str, Any],
) -> dict[str, Any]:
    crm = _build_proposed_crm_payload(
        contact_email=contact_email,
        contact_name=contact_name,
        contact_company=contact_company,
        source=source,
        score=score,
        tier=tier,
        icp_config=icp_config,
    )
    can_preview_email = (
        not suppressed and communication_permission != CommunicationPermission.DENIED.value
    )
    email_block: dict[str, str] | None = (
        {
            "to": contact_email,
            "subject": draft.subject,
            "body": draft.body,
        }
        if can_preview_email
        else None
    )
    return {"crm": crm, "email": email_block}


def build_manual_fallback_outcome(
    *,
    contact_email: str,
    contact_name: str | None,
    contact_company: str | None,
    communication_permission: str,
    suppressed: bool,
    source: str,
    icp_config: dict[str, Any],
    flags: list[str],
    model_id: str | None = None,
    prompt_version: str | None = None,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    outcome_label: str = "manual_fallback_needs_review",
) -> QualificationOutcome:
    """Build a safe un-scored manual-review assessment with generic fallback draft."""
    fallback_draft = build_safe_fallback_draft(contact_name)
    proposed = _build_proposed_payload(
        contact_email=contact_email,
        contact_name=contact_name,
        contact_company=contact_company,
        communication_permission=communication_permission,
        suppressed=suppressed,
        source=source,
        score=None,
        tier=None,
        draft=fallback_draft,
        icp_config=icp_config,
    )
    return QualificationOutcome(
        rubric_version=str(icp_config.get("version", "ICP-001")),
        model_id=model_id,
        prompt_version=prompt_version,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        facts=_unknown_facts(),
        evidence=[],
        score_parts=None,
        score=None,
        tier=None,
        flags=flags[:20],
        proposed_payload=proposed,
        target_status=InquiryStatus.NEEDS_REVIEW,
        outcome=outcome_label,
    )


def qualify_inquiry_payload(
    *,
    raw_payload: dict[str, Any],
    source: str,
    contact_email: str,
    contact_name: str | None,
    contact_company: str | None,
    communication_permission: str,
    suppressed: bool,
    icp_config: dict[str, Any],
    llm_adapter: LlmAdapter,
) -> QualificationOutcome:
    """Run AI extraction, evidence verification, deterministic scoring, and reply drafting.

    Must execute outside any database transaction. Transient provider errors propagate so the
    dispatcher can schedule bounded retries; refusals, malformed outputs, and prompt injections
    produce deterministic manual-review fallbacks without side effects.
    """
    inquiry_fields, icp_summary = build_sanitized_extraction_input(raw_payload, icp_config)

    if detect_prompt_injection(inquiry_fields):
        return build_manual_fallback_outcome(
            contact_email=contact_email,
            contact_name=contact_name,
            contact_company=contact_company,
            communication_permission=communication_permission,
            suppressed=suppressed,
            source=source,
            icp_config=icp_config,
            flags=["suspected_prompt_injection", "manual_review_required"],
            model_id="guard-heuristic-v1",
            prompt_version="extract-v1",
            outcome_label="injection_quarantined_to_needs_review",
        )

    try:
        extraction_res = llm_adapter.extract_facts(
            inquiry_fields=inquiry_fields,
            icp_config=icp_summary,
        )
    except (LlmMalformedOrRefusalError, LlmConfigurationError) as exc:
        return build_manual_fallback_outcome(
            contact_email=contact_email,
            contact_name=contact_name,
            contact_company=contact_company,
            communication_permission=communication_permission,
            suppressed=suppressed,
            source=source,
            icp_config=icp_config,
            flags=["llm_fallback_manual_review", exc.code.lower()],
            outcome_label="llm_fallback_needs_review",
        )

    verified = verify_and_score_extraction(
        extraction_res.output,
        canonical_fields=inquiry_fields,
        icp_config=icp_config,
    )

    if "suspected_prompt_injection" in verified.flags:
        return build_manual_fallback_outcome(
            contact_email=contact_email,
            contact_name=contact_name,
            contact_company=contact_company,
            communication_permission=communication_permission,
            suppressed=suppressed,
            source=source,
            icp_config=icp_config,
            flags=["suspected_prompt_injection", "manual_review_required"],
            model_id=extraction_res.metadata.model_id,
            prompt_version=extraction_res.metadata.prompt_version,
            prompt_tokens=extraction_res.metadata.prompt_tokens,
            completion_tokens=extraction_res.metadata.completion_tokens,
            outcome_label="injection_flagged_needs_review",
        )

    flags = list(verified.flags)
    needs_review = verified.needs_review
    total_prompt_tokens = extraction_res.metadata.prompt_tokens
    total_completion_tokens = extraction_res.metadata.completion_tokens
    prompt_version = extraction_res.metadata.prompt_version

    try:
        draft_res = llm_adapter.generate_draft(
            inquiry_fields=inquiry_fields,
            verified_facts=verified.facts,
            flags=flags,
        )
        draft = draft_res.output
        total_prompt_tokens += draft_res.metadata.prompt_tokens
        total_completion_tokens += draft_res.metadata.completion_tokens
        prompt_version = (
            f"{extraction_res.metadata.prompt_version}+{draft_res.metadata.prompt_version}"
        )
    except (LlmMalformedOrRefusalError, LlmConfigurationError):
        draft = build_safe_fallback_draft(contact_name)
        if "draft_fallback_used" not in flags:
            flags.append("draft_fallback_used")
        needs_review = True

    proposed = _build_proposed_payload(
        contact_email=contact_email,
        contact_name=contact_name,
        contact_company=contact_company,
        communication_permission=communication_permission,
        suppressed=suppressed,
        source=source,
        score=verified.score,
        tier=verified.tier,
        draft=draft,
        icp_config=icp_config,
    )

    target_status = InquiryStatus.NEEDS_REVIEW if needs_review else InquiryStatus.PENDING_REVIEW
    outcome_label = "qualified_needs_review" if needs_review else "qualified_pending_review"
    return QualificationOutcome(
        rubric_version=str(icp_config.get("version", "ICP-001")),
        model_id=extraction_res.metadata.model_id,
        prompt_version=prompt_version,
        prompt_tokens=total_prompt_tokens,
        completion_tokens=total_completion_tokens,
        facts=verified.facts,
        evidence=verified.evidence,
        score_parts=verified.score_parts,
        score=verified.score,
        tier=verified.tier,
        flags=flags[:20],
        proposed_payload=proposed,
        target_status=target_status,
        outcome=outcome_label,
    )
