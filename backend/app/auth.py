"""Authentication, Argon2id password hashing, signed sessions, CSRF, and RBAC dependencies."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
import uuid
from dataclasses import dataclass

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError
from fastapi import Depends, Header, Request, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.db.models import Reviewer
from app.db.session import get_db
from app.domain.errors import AuthenticationError, ForbiddenError
from app.domain.states import ReviewerRole
from app.domain.validation import normalize_email_address

SESSION_COOKIE_NAME = "leadpilot_session"

# Argon2id password hasher for invite-only local reviewer/admin accounts.
_PASSWORD_HASHER = PasswordHasher()
_DUMMY_ARGON2_HASH = _PASSWORD_HASHER.hash("dummy-timing-constant-password-placeholder")


def hash_password(plain_password: str) -> str:
    """Hash a plaintext password using Argon2id."""
    if len(plain_password) < 8:
        raise ValueError("Password must be at least 8 characters long.")
    return _PASSWORD_HASHER.hash(plain_password)


def verify_password(password_hash: str, plain_password: str) -> bool:
    """Verify a plaintext password against a stored Argon2id hash."""
    if not password_hash or not plain_password:
        return False
    try:
        return bool(_PASSWORD_HASHER.verify(password_hash, plain_password))
    except (VerifyMismatchError, InvalidHashError):
        return False


def needs_password_rehash(password_hash: str) -> bool:
    """Check whether a stored Argon2id hash should be upgraded on next login."""
    return bool(_PASSWORD_HASHER.check_needs_rehash(password_hash))


def extract_bearer_token(authorization: str | None) -> str:
    """Extract bearer token from Authorization header or raise AuthenticationError."""
    if not authorization:
        raise AuthenticationError("Missing authentication credentials.")
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise AuthenticationError("Invalid authentication scheme.")
    return token.strip()


def verify_constant_time_token(provided: str, expected: str) -> bool:
    """Constant-time token comparison preventing timing side channels."""
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def require_source_token(
    authorization: str | None = Header(default=None),
    settings: Settings = Depends(get_settings),
) -> None:
    """FastAPI dependency validating scoped intake source bearer token (Phase 2)."""
    provided = extract_bearer_token(authorization)
    expected = settings.intake_source_token.get_secret_value()
    if not verify_constant_time_token(provided, expected):
        raise AuthenticationError("Invalid source credentials.")


def require_service_token(
    authorization: str | None = Header(default=None),
    settings: Settings = Depends(get_settings),
) -> None:
    """FastAPI dependency validating internal n8n/worker service bearer token (Phase 3+)."""
    provided = extract_bearer_token(authorization)
    expected = settings.n8n_service_token.get_secret_value()
    if not verify_constant_time_token(provided, expected):
        raise AuthenticationError("Invalid service credentials.")


@dataclass(frozen=True, slots=True)
class SessionClaims:
    reviewer_id: uuid.UUID
    sid: str
    exp: int


@dataclass(frozen=True, slots=True)
class AuthenticatedReviewer:
    reviewer_id: uuid.UUID
    email: str
    role: ReviewerRole
    csrf_token: str


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + padding)


def _sign_hmac(secret: str, message: str) -> str:
    digest = hmac.new(secret.encode("utf-8"), message.encode("utf-8"), hashlib.sha256).digest()
    return _b64url_encode(digest)


def derive_csrf_token(sid: str, settings: Settings) -> str:
    """Derive a per-session CSRF token bound to the signed session ID."""
    return _sign_hmac(settings.session_secret.get_secret_value(), f"csrf:{sid}")


def create_session_token(
    reviewer_id: uuid.UUID,
    settings: Settings,
    *,
    now_ts: int | None = None,
) -> tuple[str, str]:
    """Create a signed HttpOnly session token and its bound CSRF token."""
    issued = int(time.time()) if now_ts is None else now_ts
    expires = issued + settings.session_ttl_seconds
    sid = secrets.token_urlsafe(18)
    payload = json.dumps(
        {"sub": str(reviewer_id), "sid": sid, "exp": expires},
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    payload_b64 = _b64url_encode(payload)
    sig_b64 = _sign_hmac(settings.session_secret.get_secret_value(), f"session:{payload_b64}")
    return f"{payload_b64}.{sig_b64}", derive_csrf_token(sid, settings)


def verify_session_token(
    token: str,
    settings: Settings,
    *,
    now_ts: int | None = None,
) -> SessionClaims:
    """Verify HMAC signature and expiry on a session cookie token."""
    payload_b64, sep, sig_b64 = token.partition(".")
    if not sep or not payload_b64 or not sig_b64:
        raise AuthenticationError("Invalid session token.")
    expected_sig = _sign_hmac(settings.session_secret.get_secret_value(), f"session:{payload_b64}")
    if not hmac.compare_digest(sig_b64.encode("ascii"), expected_sig.encode("ascii")):
        raise AuthenticationError("Invalid session signature.")

    try:
        raw_json = _b64url_decode(payload_b64)
        data = json.loads(raw_json.decode("utf-8"))
        reviewer_id = uuid.UUID(str(data["sub"]))
        sid = str(data["sid"])
        exp = int(data["exp"])
    except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise AuthenticationError("Malformed session token.") from exc

    current_ts = int(time.time()) if now_ts is None else now_ts
    if exp <= current_ts:
        raise AuthenticationError("Session expired.")
    return SessionClaims(reviewer_id=reviewer_id, sid=sid, exp=exp)


def authenticate_reviewer_credentials(
    session: Session,
    *,
    email: str,
    password: str,
) -> Reviewer:
    """Authenticate an active local reviewer/admin with constant-time Argon2id check."""
    try:
        normalized = normalize_email_address(email)
    except ValueError:
        verify_password(_DUMMY_ARGON2_HASH, password or "invalid")
        raise AuthenticationError("Invalid email or password.") from None

    reviewer = session.scalar(select(Reviewer).where(Reviewer.email == normalized))
    stored_hash = (
        reviewer.password_hash if reviewer and reviewer.password_hash else _DUMMY_ARGON2_HASH
    )
    password_ok = verify_password(stored_hash, password)

    if reviewer is None or not reviewer.active or reviewer.password_hash is None or not password_ok:
        raise AuthenticationError("Invalid email or password.")

    if needs_password_rehash(reviewer.password_hash):
        reviewer.password_hash = hash_password(password)
        session.flush()

    return reviewer


def _cookie_secure_flag(settings: Settings) -> bool:
    return settings.app_env in ("staging", "production") or str(settings.app_base_url).startswith(
        "https://"
    )


def set_session_cookie(response: Response, token: str, settings: Settings) -> None:
    """Attach HttpOnly/SameSite session cookie to response."""
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=settings.session_ttl_seconds,
        httponly=True,
        samesite="lax",
        secure=_cookie_secure_flag(settings),
        path="/",
    )


def clear_session_cookie(response: Response, settings: Settings) -> None:
    """Clear reviewer session cookie."""
    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        httponly=True,
        samesite="lax",
        secure=_cookie_secure_flag(settings),
        path="/",
    )


def _resolve_reviewer_from_request(
    request: Request,
    settings: Settings,
    db: Session,
) -> AuthenticatedReviewer | None:
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not token:
        return None
    try:
        claims = verify_session_token(token, settings)
    except AuthenticationError:
        return None

    reviewer = db.get(Reviewer, claims.reviewer_id)
    if reviewer is None or not reviewer.active:
        return None

    return AuthenticatedReviewer(
        reviewer_id=reviewer.id,
        email=reviewer.email,
        role=ReviewerRole(reviewer.role),
        csrf_token=derive_csrf_token(claims.sid, settings),
    )


def get_optional_reviewer(
    request: Request,
    settings: Settings = Depends(get_settings),
    db: Session = Depends(get_db),
) -> AuthenticatedReviewer | None:
    """Return authenticated reviewer if valid session cookie is present, else None."""
    return _resolve_reviewer_from_request(request, settings, db)


def require_reviewer(
    request: Request,
    settings: Settings = Depends(get_settings),
    db: Session = Depends(get_db),
) -> AuthenticatedReviewer:
    """Require an active authenticated reviewer or admin session."""
    reviewer = _resolve_reviewer_from_request(request, settings, db)
    if reviewer is None:
        raise AuthenticationError("Authentication required.")
    return reviewer


def require_admin(
    reviewer: AuthenticatedReviewer = Depends(require_reviewer),
) -> AuthenticatedReviewer:
    """Require admin role for privileged routes."""
    if reviewer.role != ReviewerRole.ADMIN:
        raise ForbiddenError("Administrator role is required.")
    return reviewer


def verify_csrf_token_value(provided: str | None, reviewer: AuthenticatedReviewer) -> None:
    """Validate a submitted CSRF token against the active session's derived token."""
    if not provided or not hmac.compare_digest(
        provided.encode("utf-8"), reviewer.csrf_token.encode("utf-8")
    ):
        raise ForbiddenError("Invalid or missing CSRF token.", code="CSRF_INVALID")


def require_csrf(
    x_csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
    reviewer: AuthenticatedReviewer = Depends(require_reviewer),
) -> AuthenticatedReviewer:
    """FastAPI dependency enforcing X-CSRF-Token on session-authenticated mutations."""
    verify_csrf_token_value(x_csrf_token, reviewer)
    return reviewer
