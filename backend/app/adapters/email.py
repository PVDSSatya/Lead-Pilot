"""Email delivery adapter interface, dry-run adapter, and SMTP adapter."""

from __future__ import annotations

import logging
import re
import smtplib
import ssl
import uuid
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from email.message import EmailMessage
from email.policy import SMTP as SMTP_POLICY
from typing import Any, Protocol

from app.config import Settings
from app.domain.validation import normalize_email_address

logger = logging.getLogger(__name__)

_HEADER_CONTROL_RE = re.compile(r"[\r\n\x00-\x1f\x7f]")
_BODY_DISALLOWED_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


@dataclass(frozen=True, slots=True)
class EmailSendResult:
    """Explicit outcome recorded for dry-run or live email sends."""

    dry_run: bool
    provider: str
    provider_reference: str
    outcome: str
    message_id: str | None = None


class EmailError(Exception):
    """Base error for email adapter operations."""

    def __init__(self, message: str, *, code: str, outcome: str) -> None:
        super().__init__(message)
        self.code = code
        self.outcome = outcome


class EmailTransientError(EmailError):
    """Definitive pre-send failure safe for bounded automatic retry."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "EMAIL_TRANSIENT_FAILURE",
        outcome: str = "transient_failure",
        retry_after_seconds: int | None = None,
    ) -> None:
        super().__init__(message, code=code, outcome=outcome)
        self.retry_after_seconds = retry_after_seconds


class EmailAmbiguousSendError(EmailError):
    """Uncertain send outcome (e.g., disconnect/timeout during DATA); never blind-retry."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "SMTP_DATA_AMBIGUOUS",
        outcome: str = "unknown_send_ambiguous",
    ) -> None:
        super().__init__(message, code=code, outcome=outcome)


class EmailAuthError(EmailError):
    """SMTP/provider authentication failure."""

    def __init__(self, message: str, *, code: str = "SMTP_AUTH_ERROR") -> None:
        super().__init__(message, code=code, outcome="auth_error")


class EmailPermanentError(EmailError):
    """Permanent validation or 5xx rejection failure."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "EMAIL_PERMANENT_ERROR",
        outcome: str = "permanent_failure",
    ) -> None:
        super().__init__(message, code=code, outcome=outcome)


class EmailPolicyIncompleteError(EmailError):
    """Provider or sender policy configuration is incomplete; pause outbound sends."""

    def __init__(self, message: str, *, code: str = "EMAIL_POLICY_INCOMPLETE") -> None:
        super().__init__(message, code=code, outcome="paused_policy_incomplete")


class EmailAdapter(Protocol):
    """Protocol for plain-text follow-up email delivery (MVP: To only, no CC/BCC)."""

    def health_check(self) -> dict[str, str]: ...

    def send(
        self,
        *,
        recipient: str,
        subject: str,
        body: str,
        action_key: str,
    ) -> EmailSendResult: ...


def _validate_header_token(value: str, *, field_name: str) -> str:
    if not isinstance(value, str) or _HEADER_CONTROL_RE.search(value):
        raise EmailPermanentError(
            f"Email field '{field_name}' contains disallowed control or newline characters.",
            code="INVALID_EMAIL_HEADERS",
        )
    stripped = value.strip()
    if not stripped:
        raise EmailPermanentError(
            f"Email field '{field_name}' cannot be empty.",
            code="INVALID_EMAIL_HEADERS",
        )
    return stripped


def build_plain_text_email_message(
    *,
    sender: str,
    recipient: str,
    subject: str,
    body: str,
    action_key: str,
) -> tuple[EmailMessage, str, str, str]:
    """Validate inputs against header injection and build strict plain-text RFC 5322 email."""
    clean_sender = _validate_header_token(sender, field_name="sender")
    clean_recipient = _validate_header_token(recipient, field_name="recipient")
    clean_subject = _validate_header_token(subject, field_name="subject")
    clean_action_key = _validate_header_token(action_key, field_name="action_key")

    if len(clean_subject) > 120:
        raise EmailPermanentError(
            "Email subject exceeds 120 characters.",
            code="INVALID_EMAIL_SUBJECT",
        )

    try:
        normalized_sender = normalize_email_address(clean_sender)
        normalized_recipient = normalize_email_address(clean_recipient)
    except ValueError as exc:
        raise EmailPermanentError(str(exc), code="INVALID_EMAIL_ADDRESS") from exc

    if not isinstance(body, str) or _BODY_DISALLOWED_CONTROL_RE.search(body):
        raise EmailPermanentError(
            "Email body contains disallowed control characters.",
            code="INVALID_EMAIL_BODY",
        )
    normalized_body = body.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized_body or len(normalized_body) > 2000:
        raise EmailPermanentError(
            "Email body must be between 1 and 2000 characters.",
            code="INVALID_EMAIL_BODY",
        )

    sender_domain = normalized_sender.rsplit("@", maxsplit=1)[1]
    safe_key = re.sub(r"[^A-Za-z0-9._-]", "-", clean_action_key)
    message_id = f"<{safe_key}.{uuid.uuid4().hex[:12]}@{sender_domain}>"

    msg = EmailMessage(policy=SMTP_POLICY)
    msg["From"] = normalized_sender
    msg["To"] = normalized_recipient
    msg["Subject"] = clean_subject
    msg["Message-ID"] = message_id
    msg["List-Unsubscribe"] = f"<mailto:{normalized_sender}?subject=unsubscribe>"
    msg["X-LeadPilot-Action-Key"] = clean_action_key
    msg.set_content(normalized_body, subtype="plain", charset="utf-8")

    return msg, normalized_sender, normalized_recipient, message_id


class DryRunEmailAdapter:
    """Explicit dry-run email adapter; validates message safety without network calls."""

    def __init__(self, *, sender: str) -> None:
        self._sender = sender

    def health_check(self) -> dict[str, str]:
        return {"mode": "dry_run", "status": "ok"}

    def send(
        self,
        *,
        recipient: str,
        subject: str,
        body: str,
        action_key: str,
    ) -> EmailSendResult:
        _, _, _, message_id = build_plain_text_email_message(
            sender=self._sender,
            recipient=recipient,
            subject=subject,
            body=body,
            action_key=action_key,
        )
        logger.info(
            "email_dry_run_skipped",
            extra={"action_key": action_key, "outcome": "dry_run_email_skipped"},
        )
        return EmailSendResult(
            dry_run=True,
            provider="dry_run",
            provider_reference=f"dry-run:{action_key}",
            outcome="dry_run_email_skipped",
            message_id=message_id,
        )


class SmtpEmailAdapter:
    """Plain-text SMTP adapter supporting Mailpit test sinks and pre/post-DATA fault isolation."""

    def __init__(
        self,
        *,
        host: str,
        port: int,
        sender: str,
        username: str = "",
        password: str = "",
        timeout_seconds: float = 10.0,
        use_starttls: bool = False,
        smtp_factory: Callable[..., Any] | None = None,
    ) -> None:
        if not host.strip():
            raise EmailPolicyIncompleteError(
                "SMTP host is not configured.", code="EMAIL_POLICY_INCOMPLETE"
            )
        self._host = host.strip()
        self._port = port
        self._sender = _validate_header_token(sender, field_name="sender")
        self._username = username.strip()
        self._password = password
        self._timeout_seconds = timeout_seconds
        self._use_starttls = use_starttls
        self._smtp_factory = smtp_factory

    def _new_smtp_client(self) -> Any:
        if self._smtp_factory is not None:
            return self._smtp_factory(timeout=self._timeout_seconds)
        return smtplib.SMTP(timeout=self._timeout_seconds)

    def health_check(self) -> dict[str, str]:
        return {"mode": "smtp", "status": "configured"}

    def send(
        self,
        *,
        recipient: str,
        subject: str,
        body: str,
        action_key: str,
    ) -> EmailSendResult:
        msg, normalized_sender, normalized_recipient, message_id = build_plain_text_email_message(
            sender=self._sender,
            recipient=recipient,
            subject=subject,
            body=body,
            action_key=action_key,
        )
        msg_bytes = msg.as_bytes(policy=SMTP_POLICY)
        server = self._new_smtp_client()

        try:
            # Phase 1: Pre-DATA handshake & envelope commands (definitive pre-send failures).
            try:
                server.connect(self._host, self._port)
                server.ehlo()
                if self._use_starttls:
                    server.starttls(context=ssl.create_default_context())
                    server.ehlo()
                if self._username:
                    server.login(self._username, self._password)

                mail_code, _ = server.mail(normalized_sender)
                if 500 <= int(mail_code) < 600:
                    raise EmailPermanentError(
                        f"SMTP rejected sender ({mail_code}).",
                        code="SMTP_SENDER_REJECTED",
                    )
                if int(mail_code) >= 400:
                    raise EmailTransientError(
                        f"SMTP temporary sender error ({mail_code}).",
                        code="SMTP_TEMP_SENDER_ERROR",
                    )

                rcpt_code, _ = server.rcpt(normalized_recipient)
                if 500 <= int(rcpt_code) < 600:
                    raise EmailPermanentError(
                        f"SMTP rejected recipient ({rcpt_code}).",
                        code="SMTP_RECIPIENT_REJECTED",
                    )
                if int(rcpt_code) >= 400:
                    raise EmailTransientError(
                        f"SMTP temporary recipient error ({rcpt_code}).",
                        code="SMTP_TEMP_RECIPIENT_ERROR",
                    )
            except (EmailAuthError, EmailPermanentError, EmailTransientError):
                raise
            except smtplib.SMTPAuthenticationError as exc:
                raise EmailAuthError("SMTP authentication failed.") from exc
            except smtplib.SMTPSenderRefused as exc:
                if 400 <= exc.smtp_code < 500:
                    raise EmailTransientError(
                        f"SMTP temporary sender refusal ({exc.smtp_code}).",
                        code="SMTP_TEMP_SENDER_ERROR",
                    ) from exc
                raise EmailPermanentError(
                    f"SMTP rejected sender ({exc.smtp_code}).",
                    code="SMTP_SENDER_REJECTED",
                ) from exc
            except smtplib.SMTPRecipientsRefused as exc:
                codes = [code for code, _ in exc.recipients.values() if isinstance(code, int)]
                if any(500 <= c < 600 for c in codes):
                    raise EmailPermanentError(
                        "SMTP permanently rejected recipient.",
                        code="SMTP_RECIPIENT_REJECTED",
                    ) from exc
                raise EmailTransientError(
                    "SMTP temporarily refused recipient.",
                    code="SMTP_TEMP_RECIPIENT_ERROR",
                ) from exc
            except (
                TimeoutError,
                OSError,
                smtplib.SMTPConnectError,
                smtplib.SMTPServerDisconnected,
                smtplib.SMTPHeloError,
                smtplib.SMTPException,
            ) as exc:
                raise EmailTransientError(
                    "SMTP pre-send connection or handshake failed.",
                    code="SMTP_PRE_SEND_FAILURE",
                ) from exc

            # Phase 2: DATA transmission (disconnect/timeout here leaves delivery ambiguous).
            try:
                data_code, _ = server.data(msg_bytes)
            except smtplib.SMTPDataError as exc:
                if 400 <= exc.smtp_code < 500:
                    raise EmailTransientError(
                        f"SMTP temporary data refusal ({exc.smtp_code}).",
                        code="SMTP_TEMP_DATA_ERROR",
                    ) from exc
                raise EmailPermanentError(
                    f"SMTP permanently rejected message ({exc.smtp_code}).",
                    code="SMTP_PERMANENT_REJECT",
                ) from exc
            except (
                TimeoutError,
                OSError,
                smtplib.SMTPServerDisconnected,
                smtplib.SMTPException,
            ) as exc:
                raise EmailAmbiguousSendError(
                    "SMTP connection lost or timed out during DATA transmission.",
                    code="SMTP_DATA_AMBIGUOUS",
                ) from exc

            if not (200 <= int(data_code) < 300):
                if 400 <= int(data_code) < 500:
                    raise EmailTransientError(
                        f"SMTP temporary data status ({data_code}).",
                        code="SMTP_TEMP_DATA_ERROR",
                    )
                raise EmailPermanentError(
                    f"SMTP rejected message ({data_code}).",
                    code="SMTP_PERMANENT_REJECT",
                )

            return EmailSendResult(
                dry_run=False,
                provider="smtp",
                provider_reference=message_id,
                outcome="smtp_accepted",
                message_id=message_id,
            )
        finally:
            with suppress(OSError, smtplib.SMTPException, TimeoutError):
                server.quit()


def build_email_adapter(settings: Settings) -> EmailAdapter:
    """Build dry-run or configured SMTP email adapter based on settings policy."""
    if settings.email_dry_run:
        return DryRunEmailAdapter(sender=str(settings.email_from))

    if (
        settings.email_provider == "disabled"
        or not settings.smtp_host.strip()
        or not str(settings.email_from).strip()
    ):
        raise EmailPolicyIncompleteError(
            "Email sending is paused because email provider configuration is incomplete.",
            code="EMAIL_POLICY_INCOMPLETE",
        )

    password = settings.smtp_password.get_secret_value() if settings.smtp_password else ""
    return SmtpEmailAdapter(
        host=settings.smtp_host,
        port=settings.smtp_port,
        sender=str(settings.email_from),
        username=settings.smtp_username,
        password=password,
        use_starttls=settings.smtp_port == 587,
    )
