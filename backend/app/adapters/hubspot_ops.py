"""HubSpot v3 custom contact property provisioning and portal smoke verification."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

from app.adapters.hubspot import HubSpotAuthError, HubSpotHttpAdapter

LEADPILOT_HUBSPOT_PROPERTIES: tuple[dict[str, Any], ...] = (
    {
        "name": "leadpilot_score",
        "label": "LeadPilot Score",
        "type": "number",
        "fieldType": "number",
        "groupName": "contactinformation",
        "description": "Deterministic qualification score (0-100) from LeadPilot AI.",
    },
    {
        "name": "leadpilot_tier",
        "label": "LeadPilot Tier",
        "type": "enumeration",
        "fieldType": "select",
        "groupName": "contactinformation",
        "description": "Qualification tier assigned by LeadPilot AI.",
        "options": [
            {"label": "Hot", "value": "hot", "displayOrder": 1, "hidden": False},
            {"label": "Warm", "value": "warm", "displayOrder": 2, "hidden": False},
            {"label": "Cold", "value": "cold", "displayOrder": 3, "hidden": False},
        ],
    },
    {
        "name": "leadpilot_source",
        "label": "LeadPilot Source",
        "type": "string",
        "fieldType": "text",
        "groupName": "contactinformation",
        "description": "Validated inbound intake source for the latest inquiry.",
    },
)


@dataclass(frozen=True, slots=True)
class PropertyProvisionResult:
    created: list[str]
    existing: list[str]


@dataclass(frozen=True, slots=True)
class HubSpotPortalSmokeResult:
    properties_created: list[str]
    properties_existing: list[str]
    hubspot_contact_id: str | None
    upsert_outcome: str
    lookup_verified: bool
    archived_cleanup: bool


def ensure_hubspot_contact_properties(
    *,
    token: str,
    base_url: str = "https://api.hubapi.com",
    http_client: httpx.Client | None = None,
) -> PropertyProvisionResult:
    """Ensure required LeadPilot custom contact properties exist in the HubSpot portal."""
    if not token.strip():
        raise HubSpotAuthError("HUBSPOT_TOKEN is required to provision portal properties.")

    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    base = base_url.rstrip("/")

    def _run(client: httpx.Client) -> PropertyProvisionResult:
        created: list[str] = []
        existing: list[str] = []
        for prop_def in LEADPILOT_HUBSPOT_PROPERTIES:
            prop_name = str(prop_def["name"])
            r_get = client.get(
                f"{base}/crm/v3/properties/contacts/{prop_name}",
                headers=headers,
            )
            if r_get.status_code == 200:
                existing.append(prop_name)
                continue
            if r_get.status_code in (401, 403):
                raise HubSpotAuthError(
                    f"HubSpot properties scope/token rejected ({r_get.status_code})."
                )
            if r_get.status_code == 404:
                r_post = client.post(
                    f"{base}/crm/v3/properties/contacts",
                    headers=headers,
                    json=prop_def,
                )
                if r_post.status_code in (200, 201):
                    created.append(prop_name)
                    continue
                if r_post.status_code in (401, 403):
                    raise HubSpotAuthError(
                        f"HubSpot property creation unauthorized ({r_post.status_code})."
                    )
                raise RuntimeError(
                    f"Failed to create HubSpot property '{prop_name}': HTTP {r_post.status_code}"
                )
            raise RuntimeError(
                f"Unexpected HubSpot property check response for '{prop_name}': {r_get.status_code}"
            )
        return PropertyProvisionResult(created=created, existing=existing)

    if http_client is not None:
        return _run(http_client)
    with httpx.Client(timeout=15.0) as client:
        return _run(client)


def run_hubspot_portal_smoke_check(
    *,
    token: str,
    test_email: str = "leadpilot-smoke-test@example.com",
    provision_properties: bool = True,
    archive_after: bool = True,
    base_url: str = "https://api.hubapi.com",
    http_client: httpx.Client | None = None,
) -> HubSpotPortalSmokeResult:
    """Run non-destructive property provisioning + synthetic contact upsert/read smoke check."""
    prop_res = PropertyProvisionResult(created=[], existing=[])
    if provision_properties:
        prop_res = ensure_hubspot_contact_properties(
            token=token, base_url=base_url, http_client=http_client
        )

    adapter = HubSpotHttpAdapter(token=token, base_url=base_url, http_client=http_client)
    upsert = adapter.upsert_contact(
        email=test_email,
        approved_properties={
            "firstname": "LeadPilot",
            "lastname": "SmokeTest",
            "company": "LeadPilot Verification",
            "leadpilot_score": 90,
            "leadpilot_tier": "hot",
            "leadpilot_source": "website",
        },
        known_hubspot_id=None,
        action_key="smoke:portal-check",
    )
    read_back = adapter.lookup_by_email(test_email)
    verified = read_back is not None and read_back.hubspot_id == upsert.hubspot_id

    archived = False
    if archive_after and upsert.hubspot_id:
        headers = {"Authorization": f"Bearer {token}"}
        del_url = f"{base_url.rstrip('/')}/crm/v3/objects/contacts/{upsert.hubspot_id}"
        if http_client is not None:
            r_del = http_client.delete(del_url, headers=headers)
            archived = r_del.status_code in (200, 204)
        else:
            with httpx.Client(timeout=10.0) as client:
                r_del = client.delete(del_url, headers=headers)
                archived = r_del.status_code in (200, 204)

    return HubSpotPortalSmokeResult(
        properties_created=prop_res.created,
        properties_existing=prop_res.existing,
        hubspot_contact_id=upsert.hubspot_id,
        upsert_outcome=upsert.outcome,
        lookup_verified=verified,
        archived_cleanup=archived,
    )
