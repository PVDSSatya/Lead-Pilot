"""Unit tests for production config hardening, 120-case eval, HubSpot ops, DNS/STARTTLS, alerts."""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.adapters.alerts import DryRunAlertAdapter, WebhookAlertAdapter
from app.adapters.email_readiness import check_email_deliverability_readiness
from app.adapters.hubspot_ops import run_hubspot_portal_smoke_check
from app.adapters.llm import DryRunLlmAdapter
from app.config import Settings
from app.domain.scoring import load_icp_config
from app.main import create_app
from app.services.evaluation import evaluate_qualification_dataset, load_eval_dataset
from tests.conftest import BACKEND_ROOT, CONFIG_DIR

pytestmark = pytest.mark.unit

_PROD_SECRET = "prod_secure_secret_value_minimum_32_characters_012345"
_PROMPTS_DIR = (
    BACKEND_ROOT / "prompts"
    if (BACKEND_ROOT / "prompts").is_dir()
    else BACKEND_ROOT.parent / "prompts"
)


def _prod_base(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "app_env": "production",
        "app_base_url": "https://leadpilot.clientdomain.com",
        "database_url": "postgresql+psycopg://leadpilot:prod_pw@postgres:5432/leadpilot",
        "n8n_service_token": _PROD_SECRET,
        "session_secret": _PROD_SECRET,
        "intake_source_token": _PROD_SECRET,
    }
    data.update(overrides)
    return data


def test_production_settings_enforce_oidc_https_sender_and_alert_urls() -> None:
    with pytest.raises(ValidationError, match="OIDC_ISSUER"):
        Settings(**_prod_base(oidc_enabled=True))

    with pytest.raises(ValidationError, match="https://"):
        Settings(
            **_prod_base(
                oidc_enabled=True,
                oidc_issuer="http://idp.clientdomain.com",
                oidc_client_id="client-1",
                oidc_client_secret="oidc_secret_val",
                oidc_redirect_uri="https://leadpilot.clientdomain.com/auth/oidc/callback",
                oidc_authorize_url="https://idp.clientdomain.com/auth",
                oidc_token_url="https://idp.clientdomain.com/token",
                oidc_jwks_url="https://idp.clientdomain.com/jwks",
            )
        )

    with pytest.raises(ValidationError, match="Either OIDC_ENABLED or ALLOW_LOCAL_PASSWORD_LOGIN"):
        Settings(**_prod_base(allow_local_password_login=False, oidc_enabled=False))

    with pytest.raises(ValidationError, match="non-example sender domain"):
        Settings(**_prod_base(email_dry_run=False, email_from="demo@example.com"))

    with pytest.raises(ValidationError, match="ALERT_WEBHOOK_URL"):
        Settings(
            **_prod_base(
                alert_dry_run=False,
                alert_webhook_url="http://hooks.clientdomain.com/alert",
            )
        )

    valid_prod = Settings(
        **_prod_base(
            oidc_enabled=True,
            oidc_issuer="https://idp.clientdomain.com",
            oidc_client_id="client-1",
            oidc_client_secret="oidc_secret_val",
            oidc_redirect_uri="https://leadpilot.clientdomain.com/auth/oidc/callback",
            oidc_authorize_url="https://idp.clientdomain.com/auth",
            oidc_token_url="https://idp.clientdomain.com/token",
            oidc_jwks_url="https://idp.clientdomain.com/jwks",
            allow_local_password_login=False,
            email_dry_run=False,
            email_from="sales@clientdomain.com",
            alert_dry_run=False,
            alert_webhook_url="https://hooks.clientdomain.com/alert",
        )
    )
    summary = valid_prod.safe_summary()
    assert summary["oidc_enabled"] is True
    assert summary["allow_local_password_login"] is False
    assert summary["alert_webhook_configured"] is True

    app = create_app(valid_prod)
    with TestClient(app, base_url="https://leadpilot.clientdomain.com") as client:
        resp = client.get("/healthz")
        assert resp.status_code == 200
        assert "max-age=31536000" in resp.headers.get("Strict-Transport-Security", "")


def test_120_case_qualification_evaluation_exceeds_85_percent_gate() -> None:
    dataset_path = CONFIG_DIR / "eval_dataset_120.json"
    cases = load_eval_dataset(dataset_path)
    assert len(cases) >= 100

    icp_config = load_icp_config(CONFIG_DIR, "ICP-001")
    adapter = DryRunLlmAdapter(prompts_dir=_PROMPTS_DIR)
    report = evaluate_qualification_dataset(cases, icp_config=icp_config, llm_adapter=adapter)

    assert report.total_cases == 120
    assert report.agreement_rate >= 0.85
    assert report.injection_flagged_count >= 5
    assert report.quarantine_caught_count >= 10


def test_hubspot_property_provisioning_and_portal_smoke_check() -> None:
    created_props: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path.startswith("/crm/v3/properties/contacts/"):
            prop_name = path.rsplit("/", maxsplit=1)[-1]
            if prop_name == "leadpilot_source":
                return httpx.Response(200, json={"name": prop_name})
            return httpx.Response(404, json={"message": "not found"})
        if request.method == "POST" and path == "/crm/v3/properties/contacts":
            body = json.loads(request.content.decode("utf-8"))
            created_props.append(body["name"])
            return httpx.Response(201, json=body)
        if request.method == "GET" and path.startswith("/crm/v3/objects/contacts/"):
            if "smoke_created" not in created_props:
                created_props.append("lookup_before")
                return httpx.Response(404, json={"message": "not found"})
            return httpx.Response(
                200,
                json={"id": "hs-smoke-101", "properties": {"email": "smoke@client.example"}},
            )
        if request.method == "POST" and path == "/crm/v3/objects/contacts":
            created_props.append("smoke_created")
            return httpx.Response(
                201,
                json={"id": "hs-smoke-101", "properties": {"email": "smoke@client.example"}},
            )
        if request.method == "DELETE" and path == "/crm/v3/objects/contacts/hs-smoke-101":
            return httpx.Response(204)
        return httpx.Response(500, json={"error": "unexpected"})

    client = httpx.Client(transport=httpx.MockTransport(_handler))
    res = run_hubspot_portal_smoke_check(
        token="pat-sandbox-test-token",
        test_email="smoke@client.example",
        http_client=client,
    )
    assert res.properties_existing == ["leadpilot_source"]
    assert "leadpilot_score" in res.properties_created
    assert "leadpilot_tier" in res.properties_created
    assert res.hubspot_contact_id == "hs-smoke-101"
    assert res.upsert_outcome == "created"
    assert res.lookup_verified is True
    assert res.archived_cleanup is True


def test_email_deliverability_readiness_checks_dns_and_starttls() -> None:
    bad = check_email_deliverability_readiness(
        sender_email="demo@example.com",
        txt_lookup=lambda _name, _rtype: [],
    )
    assert bad.non_placeholder_domain is False
    assert bad.ready_for_production is False

    class _FakeStartTlsSmtp:
        def __init__(self, *, timeout: float) -> None:
            self.timeout = timeout

        def connect(self, host: str, port: int) -> None:
            return None

        def ehlo(self) -> None:
            return None

        def starttls(self, *, context: object) -> None:
            return None

        def quit(self) -> None:
            return None

    def _dns_ok(name: str, rtype: str) -> list[str]:
        if rtype == "MX":
            return ["mail.clientdomain.com"]
        if name == "clientdomain.com":
            return ["v=spf1 include:_spf.provider.example -all"]
        if name == "_dmarc.clientdomain.com":
            return ["v=DMARC1; p=reject; rua=mailto:dmarc@clientdomain.com"]
        if name == "s1._domainkey.clientdomain.com":
            return ["v=DKIM1; k=rsa; p=MIIBIjANBgkq..."]
        return []

    good = check_email_deliverability_readiness(
        sender_email="sales@clientdomain.com",
        dkim_selector="s1",
        smtp_host="smtp.clientdomain.com",
        smtp_port=587,
        check_smtp_starttls=True,
        txt_lookup=_dns_ok,
        smtp_factory=_FakeStartTlsSmtp,
    )
    assert good.ready_for_production is True
    assert good.spf_present is True
    assert good.dmarc_present is True
    assert good.dkim_present is True
    assert good.smtp_starttls_ok is True


def test_external_alert_webhook_signs_redacted_payload_and_strips_extra_pii() -> None:
    assert DryRunAlertAdapter().send_alert(payload={"error_category": "test"}).dry_run is True

    captured: list[tuple[dict[str, Any], str]] = []

    def _alert_handler(request: httpx.Request) -> httpx.Response:
        sig = request.headers.get("X-LeadPilot-Signature", "")
        captured.append((json.loads(request.content.decode("utf-8")), sig))
        return httpx.Response(202, json={"accepted": True})

    adapter = WebhookAlertAdapter(
        webhook_url="https://hooks.clientdomain.com/ops",
        signing_secret="alert-hmac-secret",
        http_client=httpx.Client(transport=httpx.MockTransport(_alert_handler)),
    )
    res = adapter.send_alert(
        payload={
            "event_type": "workflow_alert",
            "workflow_id": "leadpilot-wf-04-error-handler",
            "error_category": "dispatch_unknown",
            "secret_token_leaked": "should-never-appear",
            "prospect_email": "alice@example.com",
        }
    )
    assert res.delivered is True
    assert res.status_code == 202
    body, sig = captured[0]
    assert "secret_token_leaked" not in body
    assert "prospect_email" not in body
    expected_sig = hmac.new(
        b"alert-hmac-secret",
        json.dumps(body, separators=(",", ":"), sort_keys=True).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    assert sig == f"sha256={expected_sig}"
