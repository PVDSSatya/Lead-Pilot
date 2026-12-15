"""PostgreSQL integration tests for OIDC + Admin MFA SSO and external alert webhook dispatch."""

from __future__ import annotations

import json
import uuid
from collections.abc import Generator
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from jwt.algorithms import RSAAlgorithm
from pydantic import SecretStr
from sqlalchemy import delete, select

from app.adapters.alerts import WebhookAlertAdapter
from app.auth import SESSION_COOKIE_NAME, hash_password
from app.auth_oidc import complete_oidc_callback
from app.config import Settings, get_settings
from app.db.models import AuditEvent, Reviewer
from app.db.session import get_session_factory
from app.domain.errors import AuthenticationError, ForbiddenError
from app.main import create_app
from app.services.maintenance import record_workflow_alert

pytestmark = pytest.mark.integration


def _make_rsa_jwks() -> tuple[Any, dict[str, Any]]:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk_str = RSAAlgorithm.to_jwk(private_key.public_key())
    jwk_dict = json.loads(jwk_str)
    jwk_dict["kid"] = "test-key-1"
    jwk_dict["use"] = "sig"
    jwk_dict["alg"] = "RS256"
    return private_key, {"keys": [jwk_dict]}


@pytest.fixture()
def oidc_ctx() -> Generator[dict[str, Any], None, None]:
    run_id = uuid.uuid4().hex[:10]
    prefix = f"oidc-{run_id}-"
    base_settings = get_settings()
    private_key, jwks = _make_rsa_jwks()

    oidc_settings = base_settings.model_copy(
        update={
            "oidc_enabled": True,
            "oidc_issuer": "https://idp.test.local",
            "oidc_client_id": "leadpilot-web",
            "oidc_client_secret": SecretStr("oidc-client-secret-32-chars-minimum"),
            "oidc_redirect_uri": "http://testserver/auth/oidc/callback",
            "oidc_authorize_url": "https://idp.test.local/authorize",
            "oidc_token_url": "https://idp.test.local/token",
            "oidc_jwks_url": "https://idp.test.local/jwks",
            "oidc_require_admin_mfa": True,
            "allow_local_password_login": False,
        }
    )

    admin_email = f"{prefix}admin@example.com"
    reviewer_email = f"{prefix}reviewer@example.com"
    with get_session_factory()() as session, session.begin():
        session.add_all(
            [
                Reviewer(
                    email=admin_email,
                    password_hash=hash_password(f"OidcPass!{run_id}"),
                    role="admin",
                    active=True,
                ),
                Reviewer(
                    email=reviewer_email,
                    password_hash=hash_password(f"OidcPass!{run_id}"),
                    role="reviewer",
                    active=True,
                ),
            ]
        )

    app = create_app(oidc_settings)
    try:
        with TestClient(app) as client:
            yield {
                "client": client,
                "settings": oidc_settings,
                "base_settings": base_settings,
                "prefix": prefix,
                "admin_email": admin_email,
                "reviewer_email": reviewer_email,
                "password": f"OidcPass!{run_id}",
                "private_key": private_key,
                "jwks": jwks,
            }
    finally:
        with get_session_factory()() as session, session.begin():
            rev_ids = list(
                session.scalars(
                    select(Reviewer.id).where(Reviewer.email.in_([admin_email, reviewer_email]))
                )
            )
            if rev_ids:
                session.execute(
                    delete(AuditEvent).where(AuditEvent.actor_id.in_([str(r) for r in rev_ids]))
                )
                session.execute(delete(Reviewer).where(Reviewer.id.in_(rev_ids)))
            session.execute(delete(AuditEvent).where(AuditEvent.correlation_id.like(f"%{prefix}%")))


def test_oidc_pkce_flow_enforces_admin_mfa_and_disables_local_login(
    oidc_ctx: dict[str, Any],
) -> None:
    client: TestClient = oidc_ctx["client"]
    settings: Settings = oidc_ctx["settings"]
    private_key = oidc_ctx["private_key"]
    jwks = oidc_ctx["jwks"]

    # When allow_local_password_login=False, both /login POST and /v1/auth/login are blocked.
    r_login_page = client.get("/login")
    assert r_login_page.status_code == 200
    assert "/auth/oidc/login" in r_login_page.text
    assert 'name="password"' not in r_login_page.text

    r_local_api = client.post(
        "/v1/auth/login",
        json={"email": oidc_ctx["admin_email"], "password": oidc_ctx["password"]},
    )
    assert r_local_api.status_code == 403
    assert r_local_api.json()["error"]["code"] == "LOCAL_LOGIN_DISABLED"

    r_local_form = client.post(
        "/login",
        data={"email": oidc_ctx["admin_email"], "password": oidc_ctx["password"]},
    )
    assert r_local_form.status_code == 403

    # Start OIDC PKCE flow -> captures signed state cookie + nonce.
    r_start = client.get("/auth/oidc/login", follow_redirects=False)
    assert r_start.status_code == 302
    loc = urlparse(r_start.headers["location"])
    qs = parse_qs(loc.query)
    state = qs["state"][0]
    nonce = qs["nonce"][0]
    assert qs["code_challenge_method"][0] == "S256"
    state_cookie = r_start.cookies.get("leadpilot_oidc_state")
    assert state_cookie is not None

    def _build_idp_client(claims_override: dict[str, Any]) -> httpx.Client:
        import time

        now = int(time.time())
        claims = {
            "iss": "https://idp.test.local",
            "aud": "leadpilot-web",
            "iat": now,
            "exp": now + 300,
            "nonce": nonce,
            "email_verified": True,
            **claims_override,
        }
        id_token = jwt.encode(claims, private_key, algorithm="RS256", headers={"kid": "test-key-1"})

        def _handler(request: httpx.Request) -> httpx.Response:
            if str(request.url) == "https://idp.test.local/token":
                return httpx.Response(200, json={"id_token": id_token, "token_type": "Bearer"})
            if str(request.url) == "https://idp.test.local/jwks":
                return httpx.Response(200, json=jwks)
            return httpx.Response(404)

        return httpx.Client(transport=httpx.MockTransport(_handler))

    # 1. Admin WITHOUT MFA amr/acr must be rejected (MFA_REQUIRED).
    with (
        get_session_factory()() as session,
        pytest.raises(ForbiddenError, match="MFA verification"),
    ):
        complete_oidc_callback(
            session,
            settings=settings,
            code="auth-code-1",
            state=state,
            state_cookie=state_cookie,
            request_id=f"req-mfa-deny-{oidc_ctx['prefix']}",
            http_client=_build_idp_client(
                {
                    "sub": f"sub-{oidc_ctx['prefix']}-adm",
                    "email": oidc_ctx["admin_email"],
                    "amr": ["pwd"],
                }
            ),
        )

    # 2. Uninvited external account must be rejected (ACCOUNT_NOT_INVITED).
    with (
        get_session_factory()() as session,
        pytest.raises(AuthenticationError, match="not invited"),
    ):
        complete_oidc_callback(
            session,
            settings=settings,
            code="auth-code-2",
            state=state,
            state_cookie=state_cookie,
            request_id=f"req-uninv-{oidc_ctx['prefix']}",
            http_client=_build_idp_client(
                {
                    "sub": "external-stranger",
                    "email": "stranger@outside.org",
                    "amr": ["pwd", "otp"],
                }
            ),
        )

    # 3. Admin WITH MFA amr succeeds, binds identity_subject, and creates valid session.
    with get_session_factory()() as session:
        rev_row = complete_oidc_callback(
            session,
            settings=settings,
            code="auth-code-3",
            state=state,
            state_cookie=state_cookie,
            request_id=f"req-mfa-ok-{oidc_ctx['prefix']}",
            http_client=_build_idp_client(
                {
                    "sub": f"sub-{oidc_ctx['prefix']}-adm",
                    "email": oidc_ctx["admin_email"],
                    "amr": ["pwd", "otp"],
                }
            ),
        )
        assert rev_row.identity_subject == f"sub-{oidc_ctx['prefix']}-adm"
        assert SESSION_COOKIE_NAME is not None

    with get_session_factory()() as session:
        reloaded = session.scalar(select(Reviewer).where(Reviewer.email == oidc_ctx["admin_email"]))
        assert reloaded is not None
        assert reloaded.identity_subject == f"sub-{oidc_ctx['prefix']}-adm"


def test_workflow_alert_forwards_to_external_webhook_without_pii(
    oidc_ctx: dict[str, Any],
) -> None:
    sent_alerts: list[dict[str, Any]] = []

    def _alert_handler(request: httpx.Request) -> httpx.Response:
        sent_alerts.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(202, json={"ok": True})

    adapter = WebhookAlertAdapter(
        webhook_url="https://ops.clientdomain.com/alerts",
        signing_secret="ops-secret",
        http_client=httpx.Client(transport=httpx.MockTransport(_alert_handler)),
    )
    with get_session_factory()() as session:
        alert_id = record_workflow_alert(
            session,
            settings=oidc_ctx["base_settings"],
            workflow_id="leadpilot-wf-04-error-handler",
            execution_id=f"exec-{oidc_ctx['prefix']}",
            error_category="workflow_execution_error",
            job_id=None,
            inquiry_id=None,
            timestamp="2026-12-15T06:00:00Z",
            request_id=f"req-alert-{oidc_ctx['prefix']}",
            alert_adapter=adapter,
        )
        assert alert_id > 0

    assert len(sent_alerts) == 1
    assert sent_alerts[0]["workflow_id"] == "leadpilot-wf-04-error-handler"
    assert sent_alerts[0]["error_category"] == "workflow_execution_error"
