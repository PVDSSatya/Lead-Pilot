"""Run 120-case labeled qualification evaluation (offline dry-run or live OpenAI)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from app.adapters.llm import DryRunLlmAdapter, LlmAdapter, OpenAiStructuredLlmAdapter
from app.config import get_settings
from app.domain.scoring import load_icp_config
from app.services.evaluation import evaluate_qualification_dataset, load_eval_dataset


def main() -> int:
    parser = argparse.ArgumentParser(description="Evaluate LeadPilot qualification accuracy.")
    parser.add_argument("--live", action="store_true", help="Call configured OpenAI LLM live.")
    parser.add_argument("--min-agreement", type=float, default=0.85)
    parser.add_argument("--dataset", type=Path, default=None)
    args = parser.parse_args()

    settings = get_settings()
    dataset_path = args.dataset or (settings.config_dir / "eval_dataset_120.json")
    cases = load_eval_dataset(dataset_path)
    icp_config = load_icp_config(settings.config_dir, "ICP-001")

    adapter: LlmAdapter
    if args.live:
        api_key = settings.llm_api_key.get_secret_value() if settings.llm_api_key else ""
        if not api_key:
            print("ERROR: LLM_API_KEY must be set for --live evaluation.", file=sys.stderr)
            return 2
        adapter = OpenAiStructuredLlmAdapter(
            api_key=api_key,
            model=settings.llm_model,
            prompts_dir=settings.prompts_dir,
        )
    else:
        adapter = DryRunLlmAdapter(prompts_dir=settings.prompts_dir)

    report = evaluate_qualification_dataset(cases, icp_config=icp_config, llm_adapter=adapter)
    print(
        json.dumps(
            {
                "mode": "live" if args.live else "dry_run",
                "total_cases": report.total_cases,
                "matched_cases": report.matched_cases,
                "agreement_rate": report.agreement_rate,
                "injection_flagged_count": report.injection_flagged_count,
                "quarantine_caught_count": report.quarantine_caught_count,
                "confusion_matrix": report.confusion_matrix,
                "disagreements_count": len(report.disagreements),
            },
            indent=2,
        )
    )
    return 0 if report.agreement_rate >= args.min_agreement else 1


if __name__ == "__main__":
    raise SystemExit(main())
