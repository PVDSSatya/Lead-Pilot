"""HubSpot CRM v3 contact lookup and upsert adapters (dry-run by default)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import quote

import httpx

from app.config import Settings

DEFAULT_ALLOWED_CRM_PROPERTIES = frozenset(
    {
        "email",
        "firstname",
        "lastname",
        "company",
        "leadpilot_score",
        "leadpilot_tier",
        "leadpilot_source",
    }
)
_CONFLICT_CHECK_FIELDS = ("firstname", "lastname", "company")


class HubSpotError(Exception):
    """Base exception for HubSpot CRM adapter errors."""

    code: str = "CRM_ERROR"
    outcome: str = "crm_error"

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        outcome: str | None = None,
    ) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code
        if outcome is not None:
            self.outcome = outcome


class HubSpotTransientError(HubSpotError):
    """Retryable CRM error (429, 5xx, pre-write connect/read timeout)."""

    code = "CRM_TRANSIENT_ERROR"
    outcome = "transient_error"

    def __init__(
        self,
        message: str,
        *,
        code: str = "CRM_TRANSIENT_ERROR",
        retry_after_seconds: int | None = None,
    ) -> None:
        super().__init__(message, code=code, outcome="transient_error")
        self.retry_after_seconds = retry_after_seconds


class HubSpotAmbiguousWriteError(HubSpotError):
    """Timeout or connection loss after issuing a write; requires reconciliation."""

    code = "CRM_WRITE_AMBIGUOUS"
    outcome = "requires_reconciliation"


class HubSpotConflictError(HubSpotError):
    """Existing CRM data disagrees with approved snapshot; requires fresh approval."""

    code = "CRM_FIELD_CONFLICT"
    outcome = "conflict_requires_review"


class HubSpotAuthError(HubSpotError):
    """Permanent 401/403 authentication or missing scope failure."""

    code = "CRM_AUTH_ERROR"
    outcome = "auth_error"


class HubSpotPermanentError(HubSpotError):
    """Permanent 400 schema/mapping or validation error."""

    code = "CRM_SCHEMA_ERROR"
    outcome = "permanent_error"


@dataclass(frozen=True, slots=True)
class HubSpotContactRecord:
    hubspot_id: str
    properties: dict[str, str | None]


@dataclass(frozen=True, slots=True)
class HubSpotUpsertResult:
    hubspot_id: str | None
    provider_reference: str
    outcome: str
    dry_run: bool


class HubSpotAdapter(Protocol):
    """Protocol for read-before-write HubSpot contact lookup and upsert."""

    def health_check(self) -> dict[str, str]: ...

    def lookup_by_email(self, email: str) -> HubSpotContactRecord | None: ...

    def upsert_contact(
        self,
        *,
        email: str,
        approved_properties: dict[str, Any],
        known_hubspot_id: str | None,
        action_key: str,
    ) -> HubSpotUpsertResult: ...


def filter_allowed_crm_properties(
    raw_properties: dict[str, Any],
    *,
    allowed_properties: frozenset[str] = DEFAULT_ALLOWED_CRM_PROPERTIES,
) -> dict[str, str]:
    """Keep only non-null, non-empty allowlisted properties serialized for HubSpot v3."""
    cleaned: dict[str, str] = {}
    for key, val in raw_properties.items():
        if key not in allowed_properties or val is None:
            continue
        text_val = str(val).strip()
        if not text_val:
            continue
        cleaned[key] = text_val
    return cleaned


def detect_crm_conflicts(
    *,
    existing: HubSpotContactRecord,
    approved_properties: dict[str, str],
    known_hubspot_id: str | None,
) -> list[str]:
    """Detect identity or core profile mismatches between CRM and approved snapshot."""
    conflicts: list[str] = []
    if known_hubspot_id and existing.hubspot_id != known_hubspot_id:
        conflicts.append("hubspot_id_mismatch")

    existing_email = (existing.properties.get("email") or "").strip().lower()
    target_email = (approved_properties.get("email") or "").strip().lower()
    if existing_email and target_email and existing_email != target_email:
        conflicts.append("email_mismatch")

    for field in _CONFLICT_CHECK_FIELDS:
        crm_val = (existing.properties.get(field) or "").strip()
        snap_val = (approved_properties.get(field) or "").strip()
        if crm_val and snap_val and crm_val.casefold() != snap_val.casefold():
            conflicts.append(f"{field}_conflict")

    return conflicts


def _parse_retry_after(header_value: str | None) -> int | None:
    if not header_value:
        return None
    stripped = header_value.strip()
    if stripped.isdigit():
        return max(1, min(int(stripped), 3600))
    return None


class DryRunHubSpotAdapter:
    """Offline HubSpot adapter producing explicit dry-run outcomes (no network calls)."""

    def health_check(self) -> dict[str, str]:
        return {"mode": "dry_run", "status": "ok"}

    def lookup_by_email(self, email: str) -> HubSpotContactRecord | None:
        return None

    def upsert_contact(
        self,
        *,
        email: str,
        approved_properties: dict[str, Any],
        known_hubspot_id: str | None,
        action_key: str,
    ) -> HubSpotUpsertResult:
        filter_allowed_crm_properties({"email": email, **approved_properties})
        return HubSpotUpsertResult(
            hubspot_id=known_hubspot_id,
            provider_reference=f"dry-run:{action_key}",
            outcome="dry_run_succeeded",
            dry_run=True,
        )


class HubSpotHttpAdapter:
    """HubSpot CRM v3 contacts REST adapter with read-before-write and reconciliation."""

    def __init__(
        self,
        *,
        token: str,
        base_url: str = "https://api.hubapi.com",
        timeout_seconds: float = 15.0,
        http_client: httpx.Client | None = None,
        allowed_properties: frozenset[str] = DEFAULT_ALLOWED_CRM_PROPERTIES,
    ) -> None:
        if not token.strip():
            raise HubSpotAuthError("Missing HubSpot access token.")
        self._token = token
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout_seconds
        self._client = http_client
        self._allowed = allowed_properties

    def health_check(self) -> dict[str, str]:
        return {"mode": "hubspot_v3", "status": "configured"}

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> httpx.Response:
        url = f"{self._base_url}{path}"
        if self._client is not None:
            return self._client.request(
                method,
                url,
                headers=self._headers(),
                params=params,
                json=json_body,
                timeout=self._timeout,
            )
        with httpx.Client(timeout=self._timeout) as client:
            return client.request(
                method,
                url,
                headers=self._headers(),
                params=params,
                json=json_body,
            )

    @staticmethod
    def _raise_for_status(resp: httpx.Response) -> None:
        if resp.status_code in (401, 403):
            raise HubSpotAuthError(f"HubSpot authentication/scope failed ({resp.status_code}).")
        if resp.status_code == 429:
            retry_after = _parse_retry_after(resp.headers.get("Retry-After"))
            raise HubSpotTransientError(
                "HubSpot rate limit exceeded.",
                code="CRM_RATE_LIMITED",
                retry_after_seconds=retry_after,
            )
        if resp.status_code >= 500 or resp.status_code == 408:
            raise HubSpotTransientError(
                f"HubSpot transient server status {resp.status_code}.",
                code="CRM_PROVIDER_5XX",
            )
        if resp.status_code == 400:
            raise HubSpotPermanentError("HubSpot rejected contact property schema (400).")

    def lookup_by_email(self, email: str) -> HubSpotContactRecord | None:
        encoded = quote(email, safe="")
        props = ",".join(sorted(self._allowed))
        try:
            resp = self._request(
                "GET",
                f"/crm/v3/objects/contacts/{encoded}",
                params={"idProperty": "email", "properties": props},
            )
        except httpx.TimeoutException as exc:
            raise HubSpotTransientError("HubSpot lookup timed out.", code="CRM_TIMEOUT") from exc
        except httpx.HTTPError as exc:
            raise HubSpotTransientError(
                "HubSpot lookup transport failure.", code="CRM_NETWORK_ERROR"
            ) from exc

        if resp.status_code == 404:
            return None
        self._raise_for_status(resp)
        if resp.status_code >= 400:
            raise HubSpotPermanentError(f"HubSpot lookup failed ({resp.status_code}).")

        data = resp.json()
        contact_id = str(data.get("id") or "").strip()
        if not contact_id:
            raise HubSpotPermanentError("HubSpot contact response missing id.")
        raw_props = data.get("properties") or {}
        return HubSpotContactRecord(
            hubspot_id=contact_id,
            properties={str(k): (str(v) if v is not None else None) for k, v in raw_props.items()},
        )

    def _reconcile_post_write_ambiguity(
        self,
        *,
        email: str,
        approved_props: dict[str, str],
        known_hubspot_id: str | None,
    ) -> HubSpotUpsertResult:
        try:
            existing = self.lookup_by_email(email)
        except HubSpotError as exc:
            raise HubSpotAmbiguousWriteError(
                "CRM write outcome ambiguous and re-read lookup failed."
            ) from exc

        if existing is None:
            raise HubSpotAmbiguousWriteError(
                "CRM write outcome ambiguous; contact not found during re-read."
            )

        conflicts = detect_crm_conflicts(
            existing=existing,
            approved_properties=approved_props,
            known_hubspot_id=known_hubspot_id,
        )
        if conflicts:
            raise HubSpotConflictError(
                f"CRM contact conflicts with approved snapshot: {', '.join(conflicts)}."
            )

        # Verify all intended approved properties are already persisted on the record.
        for key, expected_val in approved_props.items():
            if key == "email":
                continue
            current_val = (existing.properties.get(key) or "").strip()
            if current_val != expected_val:
                raise HubSpotAmbiguousWriteError(
                    "CRM write outcome ambiguous; re-read properties differ from snapshot."
                )

        return HubSpotUpsertResult(
            hubspot_id=existing.hubspot_id,
            provider_reference=existing.hubspot_id,
            outcome="reconciled_after_ambiguity",
            dry_run=False,
        )

    def upsert_contact(
        self,
        *,
        email: str,
        approved_properties: dict[str, Any],
        known_hubspot_id: str | None,
        action_key: str,
    ) -> HubSpotUpsertResult:
        props = filter_allowed_crm_properties(
            {"email": email, **approved_properties},
            allowed_properties=self._allowed,
        )
        existing = self.lookup_by_email(email)

        if existing is None:
            # Create new contact
            try:
                resp = self._request(
                    "POST",
                    "/crm/v3/objects/contacts",
                    json_body={"properties": props},
                )
            except (httpx.TimeoutException, httpx.HTTPError):
                return self._reconcile_post_write_ambiguity(
                    email=email,
                    approved_props=props,
                    known_hubspot_id=known_hubspot_id,
                )

            if resp.status_code == 409 or resp.status_code >= 500:
                return self._reconcile_post_write_ambiguity(
                    email=email,
                    approved_props=props,
                    known_hubspot_id=known_hubspot_id,
                )
            self._raise_for_status(resp)
            if resp.status_code >= 400:
                raise HubSpotPermanentError(f"HubSpot create failed ({resp.status_code}).")

            created_id = str(resp.json().get("id") or "").strip()
            if not created_id:
                raise HubSpotAmbiguousWriteError("HubSpot create response missing contact id.")
            return HubSpotUpsertResult(
                hubspot_id=created_id,
                provider_reference=created_id,
                outcome="created",
                dry_run=False,
            )

        # Existing contact: check conflicts first, never overwrite email automatically
        conflicts = detect_crm_conflicts(
            existing=existing,
            approved_properties=props,
            known_hubspot_id=known_hubspot_id,
        )
        if conflicts:
            raise HubSpotConflictError(
                f"Existing CRM contact conflicts with approved snapshot: {', '.join(conflicts)}."
            )

        patch_props = {
            k: v
            for k, v in props.items()
            if k != "email" and (existing.properties.get(k) or "").strip() != v
        }
        if not patch_props:
            return HubSpotUpsertResult(
                hubspot_id=existing.hubspot_id,
                provider_reference=existing.hubspot_id,
                outcome="already_in_sync",
                dry_run=False,
            )

        try:
            resp = self._request(
                "PATCH",
                f"/crm/v3/objects/contacts/{quote(existing.hubspot_id, safe='')}",
                json_body={"properties": patch_props},
            )
        except (httpx.TimeoutException, httpx.HTTPError):
            return self._reconcile_post_write_ambiguity(
                email=email,
                approved_props=props,
                known_hubspot_id=existing.hubspot_id,
            )

        if resp.status_code >= 500:
            return self._reconcile_post_write_ambiguity(
                email=email,
                approved_props=props,
                known_hubspot_id=existing.hubspot_id,
            )
        self._raise_for_status(resp)
        if resp.status_code >= 400:
            raise HubSpotPermanentError(f"HubSpot update failed ({resp.status_code}).")

        return HubSpotUpsertResult(
            hubspot_id=existing.hubspot_id,
            provider_reference=existing.hubspot_id,
            outcome="updated",
            dry_run=False,
        )


def build_hubspot_adapter(settings: Settings) -> HubSpotAdapter:
    """Select dry-run adapter by default or HubSpot v3 HTTP adapter when enabled."""
    if settings.crm_dry_run:
        return DryRunHubSpotAdapter()
    token = settings.hubspot_token.get_secret_value() if settings.hubspot_token else ""
    return HubSpotHttpAdapter(token=token)
