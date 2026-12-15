"""LLM extraction and plain-text reply drafting adapters (dry-run by default)."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import httpx
from pydantic import BaseModel, ValidationError

from app.config import Settings
from app.domain.scoring import (
    BudgetFit,
    BuyingIntent,
    DecisionRoleFact,
    DraftOutput,
    EvidenceItem,
    ExtractionOutput,
    ServiceFit,
    TimelineBand,
    build_safe_fallback_draft,
    detect_prompt_injection,
    validate_safe_draft,
)


class LlmError(Exception):
    """Base error raised by LLM adapters."""

    code: str = "LLM_ERROR"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code


class LlmTransientError(LlmError):
    """Retryable LLM provider failure (429, 5xx, timeout, network)."""

    code = "LLM_TRANSIENT_ERROR"

    def __init__(
        self,
        message: str,
        *,
        code: str = "LLM_TRANSIENT_ERROR",
        retry_after_seconds: int | None = None,
    ) -> None:
        super().__init__(message, code=code)
        self.retry_after_seconds = retry_after_seconds


class LlmMalformedOrRefusalError(LlmError):
    """Provider refusal or unrepairable malformed structured output."""

    code = "LLM_MALFORMED_OUTPUT"


class LlmConfigurationError(LlmError):
    """Permanent provider credential or permission error (401/403/missing key)."""

    code = "LLM_AUTH_ERROR"


@dataclass(frozen=True, slots=True)
class LlmMetadata:
    """Audit metadata recorded for each LLM invocation."""

    model_id: str
    prompt_version: str
    prompt_tokens: int = 0
    completion_tokens: int = 0


@dataclass(frozen=True, slots=True)
class ExtractionCallResult:
    output: ExtractionOutput
    metadata: LlmMetadata


@dataclass(frozen=True, slots=True)
class DraftCallResult:
    output: DraftOutput
    metadata: LlmMetadata


class LlmAdapter(Protocol):
    """Protocol for structured extraction and reply drafting without tool execution."""

    def health_check(self) -> dict[str, str]: ...

    def extract_facts(
        self,
        *,
        inquiry_fields: dict[str, Any],
        icp_config: dict[str, Any],
    ) -> ExtractionCallResult: ...

    def generate_draft(
        self,
        *,
        inquiry_fields: dict[str, Any],
        verified_facts: dict[str, str],
        flags: list[str],
    ) -> DraftCallResult: ...


def build_sanitized_extraction_input(
    raw_payload: dict[str, Any],
    icp_config: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build minimal untrusted inquiry payload + ICP summary without PII email or secrets."""
    inquiry_fields = {
        "source": raw_payload.get("source"),
        "name": raw_payload.get("name"),
        "company": raw_payload.get("company"),
        "message": raw_payload.get("message"),
        "budget_amount": raw_payload.get("budget_amount"),
        "budget_currency": raw_payload.get("budget_currency"),
        "timeline_days": raw_payload.get("timeline_days"),
        "decision_role": raw_payload.get("decision_role"),
    }
    icp_summary = {
        "version": icp_config.get("version"),
        "target_services": icp_config.get("target_services", []),
        "minimum_budget_amount": icp_config.get("minimum_budget_amount"),
        "minimum_budget_currency": icp_config.get("minimum_budget_currency"),
    }
    return inquiry_fields, icp_summary


def _load_prompt_text(prompts_dir: Path, filename: str, fallback: str) -> str:
    candidate = prompts_dir / filename
    if candidate.is_file():
        return candidate.read_text(encoding="utf-8").strip()
    return fallback


_DIRECT_SERVICE_RE = re.compile(
    r"(website\s+development|website\s+automation|web\s+automation|"
    r"ai\s+automation|automating\s+inbound|lead\s+automation|"
    r"integration\s+services|crm\s+integration|hubspot|workflow\s+integration)",
    re.IGNORECASE,
)
_ADJACENT_SERVICE_RE = re.compile(
    r"(website|web\s+options|software|portal|automation|workflow|dashboard|analytics)",
    re.IGNORECASE,
)
_OUT_OF_SCOPE_RE = re.compile(
    r"(laptop|personal\s+tech\s+support|hardware\s+repair|printer)",
    re.IGNORECASE,
)
_EXPLICIT_INTENT_RE = re.compile(
    r"(need\s+a\s+quote|looking\s+for\s+a\s+quote|request(?:ing)?\s+(?:a\s+)?quote|"
    r"request\s+(?:a\s+)?demo|book\s+a\s+call|start\s+a\s+project|pricing\s+for)",
    re.IGNORECASE,
)
_EXPLORATORY_INTENT_RE = re.compile(
    r"(just\s+exploring|interested\s+in|wondering|considering|learn\s+more)",
    re.IGNORECASE,
)
_DECISION_MAKER_RE = re.compile(
    r"\b(founder|co-founder|ceo|cto|owner|managing\s+director|vp|head\s+of)\b",
    re.IGNORECASE,
)
_INFLUENCER_RE = re.compile(
    r"\b(manager|lead|specialist|coordinator|analyst|consultant)\b",
    re.IGNORECASE,
)


class DryRunLlmAdapter:
    """Deterministic offline extraction and plain-text drafting adapter (no network calls)."""

    def __init__(self, *, prompts_dir: Path, model_id: str = "dry-run-deterministic-v1") -> None:
        self._prompts_dir = prompts_dir
        self._model_id = model_id
        self._extract_prompt = _load_prompt_text(
            prompts_dir,
            "extract.txt",
            "Extract business qualification facts with exact excerpts.",
        )
        self._draft_prompt = _load_prompt_text(
            prompts_dir,
            "draft.txt",
            "Write a concise plain-text reply without unverified claims.",
        )

    def health_check(self) -> dict[str, str]:
        return {"mode": "dry_run", "model_id": self._model_id, "status": "ok"}

    def extract_facts(
        self,
        *,
        inquiry_fields: dict[str, Any],
        icp_config: dict[str, Any],
    ) -> ExtractionCallResult:
        message = str(inquiry_fields.get("message") or "")
        evidence: list[EvidenceItem] = []
        flags: list[str] = []

        if detect_prompt_injection(inquiry_fields):
            flags.append("suspected_prompt_injection")

        service_fit: ServiceFit = "unknown"
        if m_out := _OUT_OF_SCOPE_RE.search(message):
            service_fit = "out_of_scope"
            evidence.append(
                EvidenceItem(fact="service_fit", field="message", excerpt=m_out.group(0)[:300])
            )
        elif m_dir := _DIRECT_SERVICE_RE.search(message):
            service_fit = "direct"
            evidence.append(
                EvidenceItem(fact="service_fit", field="message", excerpt=m_dir.group(0)[:300])
            )
        elif m_adj := _ADJACENT_SERVICE_RE.search(message):
            service_fit = "adjacent"
            evidence.append(
                EvidenceItem(fact="service_fit", field="message", excerpt=m_adj.group(0)[:300])
            )

        buying_intent: BuyingIntent = "unknown"
        if m_exp := _EXPLICIT_INTENT_RE.search(message):
            buying_intent = "explicit"
            evidence.append(
                EvidenceItem(fact="buying_intent", field="message", excerpt=m_exp.group(0)[:300])
            )
        elif m_exl := _EXPLORATORY_INTENT_RE.search(message):
            buying_intent = "exploratory"
            evidence.append(
                EvidenceItem(fact="buying_intent", field="message", excerpt=m_exl.group(0)[:300])
            )

        budget_fit: BudgetFit = "unknown"
        raw_budget = inquiry_fields.get("budget_amount")
        raw_currency = str(inquiry_fields.get("budget_currency") or "").upper()
        min_budget = float(icp_config.get("minimum_budget_amount", 1000))
        min_currency = str(icp_config.get("minimum_budget_currency", "USD")).upper()
        if raw_budget is not None and raw_currency == min_currency:
            budget_fit = "meets" if float(raw_budget) >= min_budget else "incompatible"
            evidence.append(
                EvidenceItem(fact="budget_fit", field="budget_amount", excerpt=str(raw_budget))
            )

        timeline_band: TimelineBand = "unknown"
        raw_timeline = inquiry_fields.get("timeline_days")
        if raw_timeline is not None:
            days = int(raw_timeline)
            timeline_band = "within_30" if days <= 30 else "within_90" if days <= 90 else "later"
            evidence.append(
                EvidenceItem(fact="timeline_band", field="timeline_days", excerpt=str(days))
            )

        decision_role: DecisionRoleFact = "unknown"
        raw_role = inquiry_fields.get("decision_role")
        if raw_role in ("decision_maker", "influencer"):
            decision_role = raw_role
            evidence.append(
                EvidenceItem(fact="decision_role", field="decision_role", excerpt=str(raw_role))
            )
        elif m_dm := _DECISION_MAKER_RE.search(message):
            decision_role = "decision_maker"
            evidence.append(
                EvidenceItem(fact="decision_role", field="message", excerpt=m_dm.group(0)[:300])
            )
        elif m_inf := _INFLUENCER_RE.search(message):
            decision_role = "influencer"
            evidence.append(
                EvidenceItem(fact="decision_role", field="message", excerpt=m_inf.group(0)[:300])
            )

        output = ExtractionOutput(
            service_fit=service_fit,
            buying_intent=buying_intent,
            budget_fit=budget_fit,
            timeline_band=timeline_band,
            decision_role=decision_role,
            evidence=evidence[:10],
            flags=flags,
        )
        return ExtractionCallResult(
            output=output,
            metadata=LlmMetadata(
                model_id=self._model_id,
                prompt_version="extract-v1",
                prompt_tokens=0,
                completion_tokens=0,
            ),
        )

    def generate_draft(
        self,
        *,
        inquiry_fields: dict[str, Any],
        verified_facts: dict[str, str],
        flags: list[str],
    ) -> DraftCallResult:
        if "suspected_prompt_injection" in flags:
            fallback = build_safe_fallback_draft(str(inquiry_fields.get("name") or ""))
            return DraftCallResult(
                output=fallback,
                metadata=LlmMetadata(model_id=self._model_id, prompt_version="draft-fallback-v1"),
            )

        raw_name = str(inquiry_fields.get("name") or "").strip()
        first_token = raw_name.split()[0] if raw_name else ""
        greeting = (
            f"Hi {first_token},"
            if re.fullmatch(r"[A-Za-z][A-Za-z'-]{0,30}", first_token)
            else "Hello,"
        )

        service_phrase = (
            "your automation and integration inquiry"
            if verified_facts.get("service_fit") in ("direct", "adjacent")
            else "reaching out"
        )

        question = ""
        if verified_facts.get("budget_fit") == "unknown":
            question = " Could you share an approximate budget range so we can scope next steps?"
        elif verified_facts.get("timeline_band") == "unknown":
            question = " What target timeline are you aiming for?"
        elif verified_facts.get("decision_role") == "unknown":
            question = (
                " Could you let us know who else will be involved in reviewing recommendations?"
            )

        draft = DraftOutput(
            subject="Re: Your inbound inquiry",
            body=(
                f"{greeting} thanks for getting in touch about {service_phrase}.{question} "
                "Happy to coordinate a short discovery conversation once reviewed by our team."
            ),
        )
        return DraftCallResult(
            output=validate_safe_draft(draft),
            metadata=LlmMetadata(
                model_id=self._model_id,
                prompt_version="draft-v1",
                prompt_tokens=0,
                completion_tokens=0,
            ),
        )


def _enforce_strict_json_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Recursively enforce additionalProperties=false for OpenAI strict JSON schemas."""
    if schema.get("type") == "object":
        schema["additionalProperties"] = False
    for sub in schema.get("$defs", {}).values():
        if isinstance(sub, dict):
            _enforce_strict_json_schema(sub)
    for prop in schema.get("properties", {}).values():
        if isinstance(prop, dict):
            _enforce_strict_json_schema(prop)
    items = schema.get("items")
    if isinstance(items, dict):
        _enforce_strict_json_schema(items)
    return schema


def _parse_retry_after(header_value: str | None) -> int | None:
    if not header_value:
        return None
    stripped = header_value.strip()
    if stripped.isdigit():
        return max(1, min(int(stripped), 3600))
    return None


class OpenAiStructuredLlmAdapter:
    """OpenAI Chat Completions Structured Outputs adapter (no tools, bounded repair)."""

    def __init__(
        self,
        *,
        api_key: str,
        model_id: str,
        prompts_dir: Path,
        base_url: str = "https://api.openai.com/v1",
        timeout_seconds: float = 25.0,
        http_client: httpx.Client | None = None,
    ) -> None:
        if not api_key.strip():
            raise LlmConfigurationError("Missing OpenAI API key.")
        self._api_key = api_key
        self._model_id = model_id
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout_seconds
        self._client = http_client
        self._extract_prompt = _load_prompt_text(
            prompts_dir,
            "extract.txt",
            "Extract business qualification facts from untrusted inquiry JSON.",
        )
        self._draft_prompt = _load_prompt_text(
            prompts_dir,
            "draft.txt",
            "Write a concise plain-text reply as JSON.",
        )

    def health_check(self) -> dict[str, str]:
        return {"mode": "openai", "model_id": self._model_id, "status": "configured"}

    def _post_structured(
        self,
        *,
        system_prompt: str,
        user_payload: dict[str, Any],
        schema_name: str,
        json_schema: dict[str, Any],
    ) -> tuple[str, int, int]:
        request_body = {
            "model": self._model_id,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": schema_name,
                    "strict": True,
                    "schema": json_schema,
                },
            },
            "max_tokens": 600,
        }
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }

        try:
            if self._client is not None:
                resp = self._client.post(
                    f"{self._base_url}/chat/completions",
                    headers=headers,
                    json=request_body,
                    timeout=self._timeout,
                )
            else:
                with httpx.Client(timeout=self._timeout) as client:
                    resp = client.post(
                        f"{self._base_url}/chat/completions",
                        headers=headers,
                        json=request_body,
                    )
        except httpx.TimeoutException as exc:
            raise LlmTransientError("LLM request timed out.", code="LLM_TIMEOUT") from exc
        except httpx.HTTPError as exc:
            raise LlmTransientError("LLM transport failure.", code="LLM_NETWORK_ERROR") from exc

        if resp.status_code in (401, 403):
            raise LlmConfigurationError("LLM provider authentication failed.")
        if resp.status_code == 429:
            retry_after = _parse_retry_after(resp.headers.get("Retry-After"))
            raise LlmTransientError(
                "LLM provider rate limit exceeded.",
                code="LLM_RATE_LIMITED",
                retry_after_seconds=retry_after,
            )
        if resp.status_code >= 500 or resp.status_code == 408:
            raise LlmTransientError(
                f"LLM provider transient status {resp.status_code}.",
                code="LLM_PROVIDER_5XX",
            )
        if resp.status_code >= 400:
            raise LlmMalformedOrRefusalError(
                f"LLM provider rejected request ({resp.status_code}).",
                code="LLM_BAD_REQUEST",
            )

        data = resp.json()
        choices = data.get("choices") or []
        if not choices:
            raise LlmMalformedOrRefusalError("LLM response contained no choices.")
        message = choices[0].get("message") or {}
        if message.get("refusal"):
            raise LlmMalformedOrRefusalError("LLM refused request.", code="LLM_REFUSAL")
        content = message.get("content")
        if not isinstance(content, str) or not content.strip():
            raise LlmMalformedOrRefusalError("LLM response content was empty.")

        usage = data.get("usage") or {}
        return (
            content,
            int(usage.get("prompt_tokens", 0)),
            int(usage.get("completion_tokens", 0)),
        )

    def _call_with_single_repair[ModelT: BaseModel](
        self,
        *,
        system_prompt: str,
        user_payload: dict[str, Any],
        schema_name: str,
        model_cls: type[ModelT],
        json_schema: dict[str, Any],
    ) -> tuple[ModelT, int, int]:
        total_prompt = 0
        total_completion = 0
        last_error = ""

        for attempt in range(2):
            prompt = (
                system_prompt
                if attempt == 0
                else (
                    f"{system_prompt}\nPrevious output failed JSON schema validation "
                    f"({last_error}). Return strictly valid JSON matching the schema."
                )
            )
            raw_content, p_tok, c_tok = self._post_structured(
                system_prompt=prompt,
                user_payload=user_payload,
                schema_name=schema_name,
                json_schema=json_schema,
            )
            total_prompt += p_tok
            total_completion += c_tok
            try:
                parsed = json.loads(raw_content)
                validated = model_cls.model_validate(parsed)
                return validated, total_prompt, total_completion
            except (json.JSONDecodeError, ValidationError) as exc:
                last_error = type(exc).__name__
                if attempt == 1:
                    raise LlmMalformedOrRefusalError(
                        "LLM output failed schema validation after repair attempt."
                    ) from exc

        raise LlmMalformedOrRefusalError("LLM output failed schema validation.")

    def extract_facts(
        self,
        *,
        inquiry_fields: dict[str, Any],
        icp_config: dict[str, Any],
    ) -> ExtractionCallResult:
        icp_summary = {
            "version": icp_config.get("version"),
            "target_services": icp_config.get("target_services", []),
            "minimum_budget_amount": icp_config.get("minimum_budget_amount"),
            "minimum_budget_currency": icp_config.get("minimum_budget_currency"),
        }
        schema = _enforce_strict_json_schema(ExtractionOutput.model_json_schema())
        output, p_tok, c_tok = self._call_with_single_repair(
            system_prompt=self._extract_prompt,
            user_payload={"inquiry": inquiry_fields, "icp": icp_summary},
            schema_name="leadpilot_extraction",
            model_cls=ExtractionOutput,
            json_schema=schema,
        )
        return ExtractionCallResult(
            output=output,
            metadata=LlmMetadata(
                model_id=self._model_id,
                prompt_version="extract-v1",
                prompt_tokens=p_tok,
                completion_tokens=c_tok,
            ),
        )

    def generate_draft(
        self,
        *,
        inquiry_fields: dict[str, Any],
        verified_facts: dict[str, str],
        flags: list[str],
    ) -> DraftCallResult:
        schema = _enforce_strict_json_schema(DraftOutput.model_json_schema())
        output, p_tok, c_tok = self._call_with_single_repair(
            system_prompt=self._draft_prompt,
            user_payload={
                "inquiry": inquiry_fields,
                "verified_facts": verified_facts,
                "flags": flags,
            },
            schema_name="leadpilot_draft",
            model_cls=DraftOutput,
            json_schema=schema,
        )
        try:
            safe_draft = validate_safe_draft(output)
        except ValueError as exc:
            raise LlmMalformedOrRefusalError(
                "LLM draft failed safety validation.",
                code="LLM_UNSAFE_DRAFT",
            ) from exc
        return DraftCallResult(
            output=safe_draft,
            metadata=LlmMetadata(
                model_id=self._model_id,
                prompt_version="draft-v1",
                prompt_tokens=p_tok,
                completion_tokens=c_tok,
            ),
        )


def build_llm_adapter(settings: Settings) -> LlmAdapter:
    """Select dry-run adapter by default or OpenAI structured adapter when enabled."""
    if settings.llm_dry_run or settings.llm_provider == "mock":
        return DryRunLlmAdapter(prompts_dir=settings.prompts_dir)
    api_key = settings.llm_api_key.get_secret_value() if settings.llm_api_key else ""
    return OpenAiStructuredLlmAdapter(
        api_key=api_key,
        model_id=settings.llm_model,
        prompts_dir=settings.prompts_dir,
    )
