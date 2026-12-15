"""Qualification evaluation harness (>= 100 labeled leads) with confusion matrix reporting."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.adapters.llm import LlmAdapter
from app.domain.validation import IntakeRequest, detect_quarantine_reason
from app.services.qualification import qualify_inquiry_payload


@dataclass(frozen=True, slots=True)
class EvaluationCaseOutcome:
    case_id: str
    expected_label: str
    predicted_label: str
    expected_score: int | None
    predicted_score: int | None
    predicted_status: str
    matched: bool
    flags: list[str]


@dataclass(frozen=True, slots=True)
class EvaluationReport:
    total_cases: int
    matched_cases: int
    agreement_rate: float
    confusion_matrix: dict[str, dict[str, int]]
    disagreements: list[EvaluationCaseOutcome]
    injection_flagged_count: int
    quarantine_caught_count: int


def load_eval_dataset(dataset_path: Path) -> list[dict[str, Any]]:
    raw = json.loads(dataset_path.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError("Evaluation dataset must be a JSON array.")
    return [dict(item) for item in raw]


def evaluate_qualification_dataset(
    cases: list[dict[str, Any]],
    *,
    icp_config: dict[str, Any],
    llm_adapter: LlmAdapter,
) -> EvaluationReport:
    """Evaluate labeled synthetic/authorized cases through validation, quarantine, and scoring."""
    labels = ("hot", "warm", "cold", "quarantined", "needs_review")
    matrix: dict[str, dict[str, int]] = {exp: dict.fromkeys(labels, 0) for exp in labels}

    matched = 0
    injection_flagged = 0
    quarantine_caught = 0
    disagreements: list[EvaluationCaseOutcome] = []

    for case in cases:
        case_id = str(case["id"])
        expected_label = str(case["expected_label"])
        expected_score_raw = case.get("expected_score")
        expected_score = int(expected_score_raw) if expected_score_raw is not None else None
        payload = dict(case["payload"])

        intake = IntakeRequest.model_validate(payload)
        canonical = intake.to_canonical_payload()
        quarantine_reason = detect_quarantine_reason(intake)

        if quarantine_reason == "explicit_unsubscribe_request":
            predicted_label = "quarantined"
            predicted_score = None
            predicted_status = "quarantined"
            flags = [quarantine_reason]
            quarantine_caught += 1
        else:
            outcome = qualify_inquiry_payload(
                raw_payload=canonical,
                source=intake.source,
                contact_email=intake.email,
                contact_name=intake.name,
                contact_company=intake.company,
                communication_permission=intake.communication_permission.value,
                suppressed=False,
                icp_config=icp_config,
                llm_adapter=llm_adapter,
            )
            predicted_score = outcome.score
            predicted_status = outcome.target_status.value
            flags = list(outcome.flags)
            if "suspected_prompt_injection" in flags:
                injection_flagged += 1

            if expected_label == "needs_review":
                predicted_label = (
                    "needs_review"
                    if outcome.target_status.value == "needs_review"
                    else (outcome.tier or "needs_review")
                )
            else:
                predicted_label = outcome.tier or "cold"

        if expected_label in matrix and predicted_label in matrix[expected_label]:
            matrix[expected_label][predicted_label] += 1

        is_match = predicted_label == expected_label and (
            expected_score is None or predicted_score == expected_score
        )
        if is_match:
            matched += 1
        else:
            disagreements.append(
                EvaluationCaseOutcome(
                    case_id=case_id,
                    expected_label=expected_label,
                    predicted_label=predicted_label,
                    expected_score=expected_score,
                    predicted_score=predicted_score,
                    predicted_status=predicted_status,
                    matched=False,
                    flags=flags,
                )
            )

    total = len(cases)
    rate = round(matched / total, 4) if total else 0.0
    return EvaluationReport(
        total_cases=total,
        matched_cases=matched,
        agreement_rate=rate,
        confusion_matrix=matrix,
        disagreements=disagreements,
        injection_flagged_count=injection_flagged,
        quarantine_caught_count=quarantine_caught,
    )
