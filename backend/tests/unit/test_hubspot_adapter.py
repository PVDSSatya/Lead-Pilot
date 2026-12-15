"""Unit tests for HubSpot CRM adapter, property allowlist, conflicts, and ambiguity."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from unittest.mock import MagicMock

import httpx
import pytest

from app.adapters.hubspot import (
    DryRunHubSpotAdapter,
    HubSpotAmbiguousWriteError,
    HubSpotAuthError,
    HubSpotConflictError,
    HubSpotContactRecord,
    HubSpotHttpAdapter,
    HubSpotPermanentError,
    HubSpotTransientError,
    filter_allowed_crm_properties,
)
from app.db.models import Contact, Inquiry
from app.services.approvals import _build_crm_lookup_summary

pytestmark = pytest.mark.unit


def test_filter_allowed_crm_properties_drops_nulls_and_disallowed_fields() -> None:
    filtered = filter_allowed_crm_properties(
        {
            "email": "alex@example.com",
            "firstname": "Alex",
            "lastname": None,
            "company": "   ",
            "leadpilot_score": 90,
            "hubspot_owner_id": "owner-123",
            "lifecyclestage": "customer",
            "dealstage": "closedwon",
        }
    )
    assert filtered == {
        "email": "alex@example.com",
        "firstname": "Alex",
        "leadpilot_score": "90",
    }


def test_dry_run_hubspot_adapter_returns_explicit_dry_run_outcome() -> None:
    adapter = DryRunHubSpotAdapter()
    assert adapter.lookup_by_email("alex@example.com") is None
    res = adapter.upsert_contact(
        email="alex@example.com",
        approved_properties={"company": "Studio", "leadpilot_score": 90},
        known_hubspot_id=None,
        action_key="crm:approval-1",
    )
    assert res.dry_run is True
    assert res.outcome == "dry_run_succeeded"
    assert res.provider_reference == "dry-run:crm:approval-1"
    assert res.hubspot_id is None


def test_hubspot_http_adapter_create_update_and_noop() -> None:
    # 1. Create on 404 lookup
    requests_seen: list[tuple[str, str]] = []

    def _create_handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append((request.method, request.url.raw_path.decode("ascii")))
        if request.method == "GET":
            return httpx.Response(404, json={"message": "Not Found"})
        body = json.loads(request.content.decode("utf-8"))
        assert "hubspot_owner_id" not in body["properties"]
        assert body["properties"]["email"] == "alex+lead@example.com"
        return httpx.Response(201, json={"id": "hs-101", "properties": body["properties"]})

    adapter = HubSpotHttpAdapter(
        token="pat-test",
        http_client=httpx.Client(transport=httpx.MockTransport(_create_handler)),
    )
    res_create = adapter.upsert_contact(
        email="alex+lead@example.com",
        approved_properties={"firstname": "Alex", "company": "Studio", "leadpilot_score": 90},
        known_hubspot_id=None,
        action_key="crm:1",
    )
    assert res_create.outcome == "created"
    assert res_create.hubspot_id == "hs-101"
    assert res_create.dry_run is False
    assert requests_seen[0][0] == "GET"
    assert requests_seen[0][1].startswith("/crm/v3/objects/contacts/alex%2Blead%40example.com?")
    assert requests_seen[1] == ("POST", "/crm/v3/objects/contacts")

    # 2. Existing contact updates only changed non-email fields
    patch_bodies: list[dict[str, object]] = []

    def _update_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "id": "hs-101",
                    "properties": {
                        "email": "alex@example.com",
                        "firstname": "Alex",
                        "company": "Studio",
                        "leadpilot_score": "70",
                    },
                },
            )
        body = json.loads(request.content.decode("utf-8"))
        patch_bodies.append(body)
        return httpx.Response(200, json={"id": "hs-101"})

    adapter_upd = HubSpotHttpAdapter(
        token="pat-test",
        http_client=httpx.Client(transport=httpx.MockTransport(_update_handler)),
    )
    res_upd = adapter_upd.upsert_contact(
        email="alex@example.com",
        approved_properties={"firstname": "Alex", "company": "Studio", "leadpilot_score": 90},
        known_hubspot_id="hs-101",
        action_key="crm:2",
    )
    assert res_upd.outcome == "updated"
    assert patch_bodies == [{"properties": {"leadpilot_score": "90"}}]

    # 3. Already in sync issues zero PATCH calls
    res_noop = adapter_upd.upsert_contact(
        email="alex@example.com",
        approved_properties={"firstname": "Alex", "company": "Studio", "leadpilot_score": 70},
        known_hubspot_id="hs-101",
        action_key="crm:3",
    )
    assert res_noop.outcome == "already_in_sync"
    assert len(patch_bodies) == 1


def test_t15_hubspot_conflict_blocks_write_when_crm_data_disagrees() -> None:
    methods: list[str] = []

    def _conflict_handler(request: httpx.Request) -> httpx.Response:
        methods.append(request.method)
        return httpx.Response(
            200,
            json={
                "id": "hs-55",
                "properties": {
                    "email": "alex@example.com",
                    "firstname": "Alex",
                    "company": "Existing CRM Corp",
                },
            },
        )

    adapter = HubSpotHttpAdapter(
        token="pat-test",
        http_client=httpx.Client(transport=httpx.MockTransport(_conflict_handler)),
    )
    with pytest.raises(HubSpotConflictError, match="company_conflict"):
        adapter.upsert_contact(
            email="alex@example.com",
            approved_properties={"firstname": "Alex", "company": "Different Studio"},
            known_hubspot_id=None,
            action_key="crm:conflict",
        )
    assert methods == ["GET"]  # Zero PATCH issued

    with pytest.raises(HubSpotConflictError, match="hubspot_id_mismatch"):
        adapter.upsert_contact(
            email="alex@example.com",
            approved_properties={"firstname": "Alex", "company": "Existing CRM Corp"},
            known_hubspot_id="hs-99",
            action_key="crm:id-conflict",
        )


def test_t16_timeout_after_write_reconciles_or_flags_ambiguous_without_blind_create() -> None:
    # 1. Timeout on POST, re-read finds matching created contact -> reconciled without second POST
    call_seq: list[str] = []

    def _reconcilable_timeout(request: httpx.Request) -> httpx.Response:
        call_seq.append(request.method)
        if len(call_seq) == 1:
            return httpx.Response(404, json={})
        if len(call_seq) == 2:
            raise httpx.ReadTimeout("timeout reading POST response", request=request)
        return httpx.Response(
            200,
            json={
                "id": "hs-777",
                "properties": {
                    "email": "alex@example.com",
                    "company": "Studio",
                    "leadpilot_score": "90",
                },
            },
        )

    adapter = HubSpotHttpAdapter(
        token="pat-test",
        http_client=httpx.Client(transport=httpx.MockTransport(_reconcilable_timeout)),
    )
    res = adapter.upsert_contact(
        email="alex@example.com",
        approved_properties={"company": "Studio", "leadpilot_score": 90},
        known_hubspot_id=None,
        action_key="crm:t16-ok",
    )
    assert call_seq == ["GET", "POST", "GET"]
    assert res.outcome == "reconciled_after_ambiguity"
    assert res.hubspot_id == "hs-777"

    # 2. Timeout on POST and re-read returns 404 -> HubSpotAmbiguousWriteError (no second POST)
    call_seq_amb: list[str] = []

    def _ambiguous_timeout(request: httpx.Request) -> httpx.Response:
        call_seq_amb.append(request.method)
        if request.method == "POST":
            raise httpx.ReadTimeout("timeout after POST", request=request)
        return httpx.Response(404, json={})

    amb_adapter = HubSpotHttpAdapter(
        token="pat-test",
        http_client=httpx.Client(transport=httpx.MockTransport(_ambiguous_timeout)),
    )
    with pytest.raises(HubSpotAmbiguousWriteError):
        amb_adapter.upsert_contact(
            email="alex@example.com",
            approved_properties={"company": "Studio"},
            known_hubspot_id=None,
            action_key="crm:t16-amb",
        )
    assert call_seq_amb == ["GET", "POST", "GET"]


def test_t21_hubspot_rate_limit_auth_and_schema_errors() -> None:
    def _429_handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "120"}, json={})

    rl_adapter = HubSpotHttpAdapter(
        token="pat-test",
        http_client=httpx.Client(transport=httpx.MockTransport(_429_handler)),
    )
    with pytest.raises(HubSpotTransientError) as exc_info:
        rl_adapter.lookup_by_email("alex@example.com")
    assert exc_info.value.retry_after_seconds == 120
    assert exc_info.value.code == "CRM_RATE_LIMITED"

    auth_adapter = HubSpotHttpAdapter(
        token="bad-token",
        http_client=httpx.Client(
            transport=httpx.MockTransport(lambda _: httpx.Response(401, json={}))
        ),
    )
    with pytest.raises(HubSpotAuthError):
        auth_adapter.lookup_by_email("alex@example.com")

    def _400_post(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(404, json={})
        return httpx.Response(400, json={"message": "Property does not exist"})

    schema_adapter = HubSpotHttpAdapter(
        token="pat-test",
        http_client=httpx.Client(transport=httpx.MockTransport(_400_post)),
    )
    with pytest.raises(HubSpotPermanentError):
        schema_adapter.upsert_contact(
            email="alex@example.com",
            approved_properties={"company": "Studio"},
            known_hubspot_id=None,
            action_key="crm:400",
        )


def test_fr06_prereview_crm_lookup_handles_found_and_unavailable_gracefully() -> None:
    contact = Contact(
        id=uuid.uuid4(),
        email_normalized="alex@example.com",
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    assert Inquiry.__tablename__ == "inquiries"

    mock_found = MagicMock()
    mock_found.lookup_by_email.return_value = HubSpotContactRecord(
        hubspot_id="hs-42", properties={"email": "alex@example.com", "company": "Studio"}
    )
    found_summary = _build_crm_lookup_summary(
        contact=contact, settings=None, hubspot_adapter=mock_found
    )
    assert found_summary["status"] == "found"
    assert found_summary["hubspot_id"] == "hs-42"

    mock_down = MagicMock()
    mock_down.lookup_by_email.side_effect = HubSpotTransientError("HubSpot down")
    down_summary = _build_crm_lookup_summary(
        contact=contact, settings=None, hubspot_adapter=mock_down
    )
    assert down_summary["status"] == "unavailable"
    assert "deferred" in down_summary["message"]
