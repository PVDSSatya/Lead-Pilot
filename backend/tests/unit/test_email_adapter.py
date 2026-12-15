"""Unit tests for plain-text email delivery adapter, safety bounds, and fault handling."""

from __future__ import annotations

import smtplib
import socket
import threading
from email.parser import BytesParser
from email.policy import default as EMAIL_POLICY
from typing import Any

import pytest

from app.adapters.email import (
    DryRunEmailAdapter,
    EmailAmbiguousSendError,
    EmailAuthError,
    EmailPermanentError,
    EmailPolicyIncompleteError,
    EmailTransientError,
    SmtpEmailAdapter,
    build_email_adapter,
    build_plain_text_email_message,
)
from app.config import Settings

pytestmark = pytest.mark.unit


def _make_settings(**overrides: Any) -> Settings:
    data: dict[str, Any] = {
        "app_env": "test",
        "app_base_url": "http://localhost:8000",
        "database_url": "postgresql+psycopg://leadpilot:test_pw@localhost:5432/leadpilot",
        "n8n_service_token": "test_token_0123456789abcdef0123456789",
        "session_secret": "test_session_0123456789abcdef0123456789",
        "intake_source_token": "test_intake_0123456789abcdef0123456789",
    }
    data.update(overrides)
    return Settings(**data)


class _MiniSmtpSink:
    """In-process ephemeral RFC 5321 SMTP sink for socket-level adapter testing."""

    def __init__(self, *, mode: str = "accept") -> None:
        self.mode = mode
        self.received: list[dict[str, Any]] = []
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(5)
        self.host, self.port = self._sock.getsockname()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            self._sock.settimeout(0.2)
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with conn:
                conn.settimeout(2.0)
                if self.mode == "drop_on_connect":
                    continue
                conn.sendall(b"220 leadpilot.local ESMTP ready\r\n")
                mail_from = ""
                rcpt_to: list[str] = []
                in_data = False
                data_lines: list[bytes] = []
                buf = b""
                while not self._stop.is_set():
                    try:
                        chunk = conn.recv(4096)
                    except (TimeoutError, OSError):
                        break
                    if not chunk:
                        break
                    buf += chunk
                    while b"\r\n" in buf:
                        line, buf = buf.split(b"\r\n", 1)
                        if in_data:
                            if line == b".":
                                in_data = False
                                raw_msg = b"\r\n".join(data_lines)
                                self.received.append(
                                    {
                                        "mail_from": mail_from,
                                        "rcpt_to": list(rcpt_to),
                                        "raw_bytes": raw_msg,
                                    }
                                )
                                if self.mode == "drop_after_data":
                                    return
                                if self.mode == "reject_550_data":
                                    conn.sendall(b"550 5.7.1 Message rejected\r\n")
                                else:
                                    conn.sendall(b"250 2.0.0 OK queued\r\n")
                                data_lines.clear()
                            else:
                                data_lines.append(line[1:] if line.startswith(b"..") else line)
                            continue

                        upper = line.decode("ascii", errors="replace").upper()
                        if upper.startswith("EHLO") or upper.startswith("HELO"):
                            conn.sendall(b"250-leadpilot.local\r\n250 SMTPUTF8\r\n")
                        elif upper.startswith("MAIL FROM:"):
                            mail_from = line.decode("utf-8", errors="replace")[10:].strip()
                            conn.sendall(b"250 2.1.0 OK\r\n")
                        elif upper.startswith("RCPT TO:"):
                            if self.mode == "reject_550_rcpt":
                                conn.sendall(b"550 5.1.1 No such user\r\n")
                            else:
                                rcpt_to.append(line.decode("utf-8", errors="replace")[8:].strip())
                                conn.sendall(b"250 2.1.5 OK\r\n")
                        elif upper == "DATA":
                            in_data = True
                            conn.sendall(b"354 End data with <CR><LF>.<CR><LF>\r\n")
                        elif upper == "QUIT":
                            conn.sendall(b"221 Bye\r\n")
                            return
                        else:
                            conn.sendall(b"250 OK\r\n")

    def close(self) -> None:
        self._stop.set()
        self._sock.close()
        self._thread.join(timeout=2.0)


def test_build_plain_text_email_message_rejects_header_injection_and_sets_safe_headers() -> None:
    msg, sender, recipient, message_id = build_plain_text_email_message(
        sender="Sales@Example.COM",
        recipient="Alex+Tag@Example.COM",
        subject="Re: Automation quote",
        body="Hi Alex,\r\nThanks for reaching out.",
        action_key="email:abc-123",
    )
    assert sender == "sales@example.com"
    assert recipient == "alex+tag@example.com"
    assert msg["From"] == "sales@example.com"
    assert msg["To"] == "alex+tag@example.com"
    assert msg["Cc"] is None
    assert msg["Bcc"] is None
    assert msg["Message-ID"] == message_id
    assert msg["List-Unsubscribe"] == "<mailto:sales@example.com?subject=unsubscribe>"
    assert msg["X-LeadPilot-Action-Key"] == "email:abc-123"
    assert msg.get_content_type() == "text/plain"
    assert not msg.is_multipart()

    with pytest.raises(EmailPermanentError, match="control or newline"):
        build_plain_text_email_message(
            sender="sales@example.com",
            recipient="alex@example.com",
            subject="Hello\r\nBcc: evil@attacker.com",
            body="Test body",
            action_key="email:abc",
        )


def test_dry_run_email_adapter_explicit_outcome_without_network() -> None:
    adapter = DryRunEmailAdapter(sender="demo@example.com")
    assert adapter.health_check() == {"mode": "dry_run", "status": "ok"}

    res = adapter.send(
        recipient="alex@example.com",
        subject="Re: Inquiry",
        body="Hi Alex, thank you for your inquiry.",
        action_key="email:appr-1",
    )
    assert res.dry_run is True
    assert res.provider == "dry_run"
    assert res.outcome == "dry_run_email_skipped"
    assert res.provider_reference == "dry-run:email:appr-1"


def test_smtp_adapter_socket_delivery_and_pre_post_data_error_classification() -> None:
    sink = _MiniSmtpSink(mode="accept")
    try:
        adapter = SmtpEmailAdapter(
            host=sink.host,
            port=sink.port,
            sender="sales@example.com",
        )
        res = adapter.send(
            recipient="alex+test@example.com",
            subject="Re: Workflow automation",
            body="Hello Alex,\nCould you share your current stack?",
            action_key="email:1234",
        )
        assert res.dry_run is False
        assert res.provider == "smtp"
        assert res.outcome == "smtp_accepted"
        assert res.provider_reference.startswith("<email-1234.")
        assert len(sink.received) == 1
        parsed = BytesParser(policy=EMAIL_POLICY).parsebytes(sink.received[0]["raw_bytes"])
        assert parsed.get_content_type() == "text/plain"
        assert parsed["From"] == "sales@example.com"
        assert parsed["To"] == "alex+test@example.com"
        assert parsed["List-Unsubscribe"] == "<mailto:sales@example.com?subject=unsubscribe>"
        assert "Hello Alex," in parsed.get_content()
    finally:
        sink.close()

    # Pre-DATA disconnect is transient & retryable.
    bad_conn = _MiniSmtpSink(mode="drop_on_connect")
    try:
        adapter = SmtpEmailAdapter(
            host=bad_conn.host, port=bad_conn.port, sender="sales@example.com"
        )
        with pytest.raises(EmailTransientError):
            adapter.send(
                recipient="alex@example.com",
                subject="Re: Hi",
                body="Plain text body",
                action_key="email:pre-drop",
            )
    finally:
        bad_conn.close()

    # Permanent 550 recipient rejection -> EmailPermanentError.
    rej = _MiniSmtpSink(mode="reject_550_rcpt")
    try:
        adapter = SmtpEmailAdapter(host=rej.host, port=rej.port, sender="sales@example.com")
        with pytest.raises(EmailPermanentError):
            adapter.send(
                recipient="alex@example.com",
                subject="Re: Hi",
                body="Plain text body",
                action_key="email:550",
            )
    finally:
        rej.close()

    # T18: Connection drop after DATA transmission must raise EmailAmbiguousSendError.
    ambiguous = _MiniSmtpSink(mode="drop_after_data")
    try:
        adapter = SmtpEmailAdapter(
            host=ambiguous.host, port=ambiguous.port, sender="sales@example.com"
        )
        with pytest.raises(EmailAmbiguousSendError):
            adapter.send(
                recipient="alex@example.com",
                subject="Re: Hi",
                body="Plain text body",
                action_key="email:t18",
            )
        assert len(ambiguous.received) == 1
    finally:
        ambiguous.close()


def test_smtp_auth_error_and_incomplete_policy_handling() -> None:
    class _AuthFailSmtp:
        def __init__(self, *, timeout: float) -> None:
            self.timeout = timeout

        def connect(self, host: str, port: int) -> None:
            return None

        def ehlo(self) -> None:
            return None

        def login(self, user: str, password: str) -> None:
            raise smtplib.SMTPAuthenticationError(535, b"5.7.8 Authentication failed")

        def quit(self) -> None:
            return None

    adapter = SmtpEmailAdapter(
        host="smtp.example.com",
        port=587,
        sender="sales@example.com",
        username="mailer",
        password="bad",
        smtp_factory=_AuthFailSmtp,
    )
    with pytest.raises(EmailAuthError):
        adapter.send(
            recipient="alex@example.com",
            subject="Subject",
            body="Body text",
            action_key="email:auth",
        )

    disabled_settings = _make_settings(email_dry_run=False, email_provider="disabled")
    with pytest.raises(EmailPolicyIncompleteError):
        build_email_adapter(disabled_settings)

    dry_settings = _make_settings(email_dry_run=True)
    assert isinstance(build_email_adapter(dry_settings), DryRunEmailAdapter)
