"""External incident paging / alert webhook adapter (redacted, PII-free)."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

import httpx

from app.config import Settings

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class AlertDispatchResult:
    dry_run: bool
    delivered: bool
    status_code: int | None
    outcome: str


class AlertAdapter(Protocol):
    """Protocol for dispatching redacted operator alerts without PII or secrets."""

    def send_alert(self, *, payload: dict[str, Any]) -> AlertDispatchResult: ...


def _sanitize_alert_payload(payload: dict[str, Any]) -> dict[str, Any]:
    allowed_keys = (
        "event_type",
        "workflow_id",
        "execution_id",
        "error_category",
        "job_id",
        "inquiry_id",
        "alerts",
        "correlation_id",
        "timestamp",
    )
    sanitized: dict[str, Any] = {}
    for k in allowed_keys:
        if k in payload and payload[k] is not None:
            val = payload[k]
            sanitized[k] = val if isinstance(val, list) else str(val)[:256]
    sanitized.setdefault("timestamp", datetime.now(UTC).isoformat())
    return sanitized


class DryRunAlertAdapter:
    """Offline alert sink logging redacted incident metadata without outbound HTTP calls."""

    def send_alert(self, *, payload: dict[str, Any]) -> AlertDispatchResult:
        clean = _sanitize_alert_payload(payload)
        logger.warning(
            "alert_dry_run_skipped",
            extra={
                "error_category": clean.get("error_category"),
                "workflow_id": clean.get("workflow_id"),
            },
        )
        return AlertDispatchResult(
            dry_run=True,
            delivered=False,
            status_code=None,
            outcome="dry_run_alert_skipped",
        )


class WebhookAlertAdapter:
    """HTTPS webhook adapter for PagerDuty/Slack/Ops incident notifications."""

    def __init__(
        self,
        *,
        webhook_url: str,
        signing_secret: str = "",
        timeout_seconds: float = 5.0,
        http_client: httpx.Client | None = None,
    ) -> None:
        self._url = webhook_url.strip()
        self._secret = signing_secret
        self._timeout = timeout_seconds
        self._client = http_client

    def send_alert(self, *, payload: dict[str, Any]) -> AlertDispatchResult:
        clean = _sanitize_alert_payload(payload)
        raw_bytes = json.dumps(clean, separators=(",", ":"), sort_keys=True).encode("utf-8")
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self._secret:
            sig = hmac.new(self._secret.encode("utf-8"), raw_bytes, hashlib.sha256).hexdigest()
            headers["X-LeadPilot-Signature"] = f"sha256={sig}"

        try:
            if self._client is not None:
                resp = self._client.post(self._url, content=raw_bytes, headers=headers)
            else:
                with httpx.Client(timeout=self._timeout) as client:
                    resp = client.post(self._url, content=raw_bytes, headers=headers)
        except httpx.HTTPError as exc:
            logger.error(
                "alert_webhook_transport_error",
                extra={"error_class": type(exc).__name__},
            )
            return AlertDispatchResult(
                dry_run=False,
                delivered=False,
                status_code=None,
                outcome="alert_delivery_error",
            )

        ok = 200 <= resp.status_code < 300
        if not ok:
            logger.error("alert_webhook_http_error", extra={"status_code": resp.status_code})
        return AlertDispatchResult(
            dry_run=False,
            delivered=ok,
            status_code=resp.status_code,
            outcome="alert_delivered" if ok else "alert_delivery_rejected",
        )


def build_alert_adapter(settings: Settings) -> AlertAdapter:
    """Select dry-run or live HTTPS webhook alert adapter from validated settings."""
    if settings.alert_dry_run or not settings.alert_webhook_url:
        return DryRunAlertAdapter()
    secret = (
        settings.alert_webhook_secret.get_secret_value() if settings.alert_webhook_secret else ""
    )
    return WebhookAlertAdapter(webhook_url=settings.alert_webhook_url, signing_secret=secret)
