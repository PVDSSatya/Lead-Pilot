"""External OIDC SSO authentication (PKCE, JWKS signature verification, and Admin MFA)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
from typing import Any
from urllib.parse import urlencode

import httpx
import jwt
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.db.models import Reviewer
from app.db.repositories import record_audit_event
from app.domain.errors import AuthenticationError, ForbiddenError, ServiceUnavailableError
from app.domain.states import ReviewerRole
from app.domain.validation import normalize_email_address

logger = logging.getLogger(__name__)

OIDC_STATE_COOKIE_NAME = "leadpilot_oidc_state"
_OIDC_STATE_TTL_SECONDS = 300
_ACCEPTED_MFA_AMR = frozenset(
    {"mfa", "otp", "totp", "hwk", "swk", "webauthn", "fido", "pop", "rsa", "kba"}
)


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + padding)


def _sign_state(secret: str, payload_b64: str) -> str:
    digest = hmac.new(
        secret.encode("utf-8"),
        f"oidc-state:{payload_b64}".encode(),
        hashlib.sha256,
    ).digest()
    return _b64url_encode(digest)


def start_oidc_authorization(settings: Settings) -> tuple[str, str]:
    """Generate OIDC authorize redirect URL with PKCE S256 and signed state cookie."""
    if not settings.oidc_enabled:
        raise ForbiddenError("OIDC single sign-on is not enabled.", code="OIDC_DISABLED")

    state = secrets.token_urlsafe(24)
    nonce = secrets.token_urlsafe(24)
    code_verifier = secrets.token_urlsafe(48)
    challenge = _b64url_encode(hashlib.sha256(code_verifier.encode("ascii")).digest())
    expires = int(time.time()) + _OIDC_STATE_TTL_SECONDS

    raw_state = json.dumps(
        {"state": state, "nonce": nonce, "verifier": code_verifier, "exp": expires},
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    payload_b64 = _b64url_encode(raw_state)
    sig_b64 = _sign_state(settings.session_secret.get_secret_value(), payload_b64)
    signed_cookie = f"{payload_b64}.{sig_b64}"

    query = urlencode(
        {
            "response_type": "code",
            "client_id": settings.oidc_client_id or "",
            "redirect_uri": str(settings.oidc_redirect_uri or ""),
            "scope": "openid email profile",
            "state": state,
            "nonce": nonce,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    authorize_url = f"{settings.oidc_authorize_url}?{query}"
    return authorize_url, signed_cookie


def _verify_signed_state(
    cookie_val: str | None, returned_state: str, settings: Settings
) -> tuple[str, str]:
    if not cookie_val:
        raise AuthenticationError("Missing OIDC state cookie.", code="OIDC_STATE_INVALID")
    payload_b64, sep, sig_b64 = cookie_val.partition(".")
    if not sep or not payload_b64 or not sig_b64:
        raise AuthenticationError("Malformed OIDC state cookie.", code="OIDC_STATE_INVALID")
    expected_sig = _sign_state(settings.session_secret.get_secret_value(), payload_b64)
    if not hmac.compare_digest(sig_b64.encode("ascii"), expected_sig.encode("ascii")):
        raise AuthenticationError("Invalid OIDC state signature.", code="OIDC_STATE_INVALID")
    try:
        parsed = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    except (ValueError, json.JSONDecodeError) as exc:
        raise AuthenticationError("Corrupt OIDC state payload.", code="OIDC_STATE_INVALID") from exc
    if int(parsed.get("exp", 0)) < int(time.time()):
        raise AuthenticationError("OIDC state expired; restart sign-in.", code="OIDC_STATE_EXPIRED")
    saved_state = str(parsed.get("state", ""))
    if not saved_state or not hmac.compare_digest(saved_state, returned_state):
        raise AuthenticationError("OIDC state mismatch.", code="OIDC_STATE_MISMATCH")
    return str(parsed.get("nonce", "")), str(parsed.get("verifier", ""))


def _has_mfa_assurance(claims: dict[str, Any]) -> bool:
    amr_raw = claims.get("amr")
    if isinstance(amr_raw, list):
        amr_norm = {str(item).strip().lower() for item in amr_raw}
        if amr_norm & _ACCEPTED_MFA_AMR:
            return True
    acr = str(claims.get("acr") or "").strip().lower()
    return bool(acr and any(marker in acr for marker in ("mfa", "2fa", "phr", "silver", "gold")))


def complete_oidc_callback(
    session: Session,
    *,
    settings: Settings,
    code: str,
    state: str,
    state_cookie: str | None,
    request_id: str,
    http_client: httpx.Client | None = None,
) -> Reviewer:
    """Exchange auth code, verify ID token, nonce & Admin MFA, and match invited account."""
    if not settings.oidc_enabled:
        raise ForbiddenError("OIDC single sign-on is not enabled.", code="OIDC_DISABLED")

    nonce, verifier = _verify_signed_state(state_cookie, state, settings)

    def _exchange_and_fetch_jwks(client: httpx.Client) -> tuple[str, dict[str, Any]]:
        token_resp = client.post(
            str(settings.oidc_token_url),
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": str(settings.oidc_redirect_uri),
                "client_id": str(settings.oidc_client_id),
                "client_secret": (
                    settings.oidc_client_secret.get_secret_value()
                    if settings.oidc_client_secret
                    else ""
                ),
                "code_verifier": verifier,
            },
            headers={"Accept": "application/json"},
        )
        if token_resp.status_code != 200:
            raise AuthenticationError("OIDC token exchange failed.", code="OIDC_EXCHANGE_FAILED")
        id_token = str(token_resp.json().get("id_token") or "")
        if not id_token:
            raise AuthenticationError("OIDC token response missing id_token.", code="OIDC_NO_TOKEN")

        jwks_resp = client.get(str(settings.oidc_jwks_url), headers={"Accept": "application/json"})
        if jwks_resp.status_code != 200:
            raise ServiceUnavailableError(
                "OIDC JWKS endpoint unavailable.", code="OIDC_UNAVAILABLE"
            )
        jwks_data = jwks_resp.json()
        if not isinstance(jwks_data, dict) or not isinstance(jwks_data.get("keys"), list):
            raise ServiceUnavailableError("Invalid JWKS payload.", code="OIDC_UNAVAILABLE")
        return id_token, jwks_data

    try:
        if http_client is not None:
            id_token, jwks_data = _exchange_and_fetch_jwks(http_client)
        else:
            with httpx.Client(timeout=10.0) as client:
                id_token, jwks_data = _exchange_and_fetch_jwks(client)
    except httpx.HTTPError as exc:
        logger.warning("oidc_http_error", extra={"error_class": type(exc).__name__})
        raise ServiceUnavailableError(
            "OIDC provider unreachable.", code="OIDC_UNAVAILABLE"
        ) from exc

    try:
        header = jwt.get_unverified_header(id_token)
        kid = header.get("kid")
        jwk_set = jwt.PyJWKSet.from_dict(jwks_data)
        signing_key = (
            next((k.key for k in jwk_set.keys if k.key_id == kid), None)
            if kid
            else (jwk_set.keys[0].key if jwk_set.keys else None)
        )
        if signing_key is None:
            raise AuthenticationError("No matching OIDC signing key found.", code="OIDC_BAD_KEY")
        claims = jwt.decode(
            id_token,
            key=signing_key,
            algorithms=["RS256", "ES256"],
            audience=str(settings.oidc_client_id),
            issuer=str(settings.oidc_issuer),
            options={"require": ["exp", "iat", "iss", "aud", "sub"]},
        )
    except jwt.PyJWTError as exc:
        raise AuthenticationError(
            "OIDC ID token verification failed.", code="OIDC_INVALID_TOKEN"
        ) from exc

    token_nonce = str(claims.get("nonce") or "")
    if not token_nonce or not hmac.compare_digest(token_nonce, nonce):
        raise AuthenticationError("OIDC nonce mismatch.", code="OIDC_NONCE_MISMATCH")

    sub = str(claims.get("sub") or "").strip()
    if not sub:
        raise AuthenticationError("OIDC subject claim missing.", code="OIDC_INVALID_TOKEN")

    if session.in_transaction():
        session.rollback()

    with session.begin():
        reviewer = session.scalar(select(Reviewer).where(Reviewer.identity_subject == sub))
        if reviewer is None and claims.get("email_verified") is True and claims.get("email"):
            try:
                norm_email = normalize_email_address(str(claims["email"]))
            except ValueError:
                norm_email = ""
            if norm_email:
                reviewer = session.scalar(select(Reviewer).where(Reviewer.email == norm_email))
                if reviewer is not None and reviewer.identity_subject is None:
                    reviewer.identity_subject = sub

        if reviewer is None or not reviewer.active:
            raise AuthenticationError(
                "Account is not invited or active in this LeadPilot workspace.",
                code="ACCOUNT_NOT_INVITED",
            )

        if (
            settings.oidc_require_admin_mfa
            and reviewer.role == ReviewerRole.ADMIN.value
            and not _has_mfa_assurance(claims)
        ):
            record_audit_event(
                session,
                actor_type=reviewer.role,
                actor_id=str(reviewer.id),
                event_type="oidc_mfa_denied",
                correlation_id=request_id,
                metadata={"role": reviewer.role},
            )
            raise ForbiddenError(
                "Administrative sign-in requires MFA verification from identity provider.",
                code="MFA_REQUIRED",
            )

        record_audit_event(
            session,
            actor_type=reviewer.role,
            actor_id=str(reviewer.id),
            event_type="reviewer_signed_in",
            correlation_id=request_id,
            metadata={"method": "oidc", "mfa_verified": _has_mfa_assurance(claims)},
        )
        # Flush ORM updates (e.g. identity_subject binding) before expunging for return.
        session.flush()
        session.expunge(reviewer)
        return reviewer
