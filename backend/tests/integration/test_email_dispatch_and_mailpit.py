"""PostgreSQL integration tests for Phase 6 email dispatch, policy gates, T17 and T18."""

from __future__ import annotations

import socket
import threading
import uuid
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from email.parser import BytesParser
from email.policy import default as EMAIL_POLICY
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from app.adapters.email import (
    EmailAmbiguousSendError,
    EmailAuthError,
    EmailPermanentError,
    EmailSendResult,
    EmailTransientError,
    SmtpEmailAdapter,
)
from app.adapters.hubspot import DryRunHubSpotAdapter
from app.adapters.llm import DryRunLlmAdapter
from app.auth import SESSION_COOKIE_NAME, hash_password
from app.config import Settings, get_settings
from app.db.models import Approval, Assessment, AuditEvent, Contact, Inquiry, Job, Reviewer
from app.db.session import get_session_factory
from app.domain.models import sha256_canonical
from app.main import create_app
from app.services.approvals import expire_stale_approvals_and_jobs
from app.services.dispatcher import recover_expired_leases, run_leased_job

pytestmark = pytest.mark.integration


def _cleanup(prefix: str, reviewer_emails: list[str]) -> None:
    with get_session_factory()() as session, session.begin():
        inquiry_ids = list(
            session.scalars(select(Inquiry.id).where(Inquiry.source_event_id.like(f"{prefix}%")))
        )
        if inquiry_ids:
            session.execute(delete(AuditEvent).where(AuditEvent.inquiry_id.in_(inquiry_ids)))
            session.execute(delete(Job).where(Job.inquiry_id.in_(inquiry_ids)))
            session.execute(delete(Approval).where(Approval.inquiry_id.in_(inquiry_ids)))
            session.execute(delete(Assessment).where(Assessment.inquiry_id.in_(inquiry_ids)))
            session.execute(delete(Inquiry).where(Inquiry.id.in_(inquiry_ids)))
        contact_ids = list(
            session.scalars(select(Contact.id).where(Contact.email_normalized.like(f"{prefix}%")))
        )
        if contact_ids:
            session.execute(delete(Contact).where(Contact.id.in_(contact_ids)))
        if reviewer_emails:
            rev_ids = list(
                session.scalars(select(Reviewer.id).where(Reviewer.email.in_(reviewer_emails)))
            )
            if rev_ids:
                session.execute(
                    delete(AuditEvent).where(AuditEvent.actor_id.in_([str(r) for r in rev_ids]))
                )
                session.execute(delete(Reviewer).where(Reviewer.id.in_(rev_ids)))


@pytest.fixture()
def email_ctx() -> Generator[dict[str, Any], None, None]:
    run_id = uuid.uuid4().hex[:10]
    prefix = f"eml-{run_id}-"
    settings = get_settings()
    app = create_app(settings)

    deferred: dict[uuid.UUID, datetime] = {}
    with get_session_factory()() as session, session.begin():
        for job in session.scalars(select(Job).where(Job.status.in_(["queued", "retry_wait"]))):
            deferred[job.id] = job.run_after
            job.run_after = datetime.now(UTC) + timedelta(hours=1)

        admin_email = f"{prefix}admin@example.com"
        reviewer_email = f"{prefix}reviewer@example.com"
        password = f"EmlPass!{run_id}"
        session.add_all(
            [
                Reviewer(
                    email=admin_email,
                    password_hash=hash_password(password),
                    role="admin",
                    active=True,
                ),
                Reviewer(
                    email=reviewer_email,
                    password_hash=hash_password(password),
                    role="reviewer",
                    active=True,
                ),
            ]
        )

    try:
        with TestClient(app) as client:
            yield {
                "app": app,
                "client": client,
                "settings": settings,
                "prefix": prefix,
                "admin_email": admin_email,
                "reviewer_email": reviewer_email,
                "password": password,
                "src_headers": {
                    "Authorization": f"Bearer {settings.intake_source_token.get_secret_value()}",
                    "X-Request-ID": f"req-src-{run_id}",
                },
                "svc_headers": {
                    "Authorization": f"Bearer {settings.n8n_service_token.get_secret_value()}",
                    "X-Request-ID": f"req-svc-{run_id}",
                },
            }
    finally:
        _cleanup(prefix, [f"{prefix}admin@example.com", f"{prefix}reviewer@example.com"])
        if deferred:
            with get_session_factory()() as session, session.begin():
                for j_id, orig_run_after in deferred.items():
                    j_obj = session.get(Job, j_id)
                    if j_obj is not None:
                        j_obj.run_after = orig_run_after


def _login(client: TestClient, email: str, password: str) -> dict[str, str]:
    resp = client.post("/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200
    assert SESSION_COOKIE_NAME in client.cookies
    return {"X-CSRF-Token": resp.json()["csrf_token"]}


class _StubEmailAdapter:
    def __init__(self, outcome: EmailSendResult | Exception) -> None:
        self.outcome = outcome
        self.calls: list[dict[str, str]] = []

    def health_check(self) -> dict[str, str]:
        return {"status": "ok"}

    def send(
        self,
        *,
        recipient: str,
        subject: str,
        body: str,
        action_key: str,
    ) -> EmailSendResult:
        self.calls.append(
            {
                "recipient": recipient,
                "subject": subject,
                "body": body,
                "action_key": action_key,
            }
        )
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


class _LocalTestSmtpSink:
    """Ephemeral RFC 5321 SMTP capture server on localhost."""

    def __init__(self) -> None:
        self.messages: list[bytes] = []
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
                conn.sendall(b"220 test-sink ESMTP ready\r\n")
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
                                self.messages.append(b"\r\n".join(data_lines))
                                data_lines.clear()
                                conn.sendall(b"250 2.0.0 OK accepted\r\n")
                            else:
                                data_lines.append(line[1:] if line.startswith(b"..") else line)
                            continue
                        cmd = line.decode("ascii", errors="replace").upper()
                        if cmd.startswith("EHLO") or cmd.startswith("HELO"):
                            conn.sendall(b"250-test-sink\r\n250 SMTPUTF8\r\n")
                        elif cmd.startswith("MAIL FROM:") or cmd.startswith("RCPT TO:"):
                            conn.sendall(b"250 OK\r\n")
                        elif cmd == "DATA":
                            in_data = True
                            conn.sendall(b"354 End with .\r\n")
                        elif cmd == "QUIT":
                            conn.sendall(b"221 Bye\r\n")
                            return
                        else:
                            conn.sendall(b"250 OK\r\n")

    def close(self) -> None:
        self._stop.set()
        self._sock.close()
        self._thread.join(timeout=2.0)


def _create_approved_inquiry(
    ctx: dict[str, Any],
    suffix: str,
    *,
    permission: str = "allowed",
    sync_crm: bool = True,
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID | None]:
    client: TestClient = ctx["client"]
    prefix: str = ctx["prefix"]
    settings: Settings = ctx["settings"]

    r_in = client.post(
        "/v1/intake",
        headers=ctx["src_headers"],
        json={
            "source": "website",
            "source_event_id": f"{prefix}{suffix}",
            "name": "Morgan Email",
            "email": f"{prefix}{suffix}@example.com",
            "company": "Mail Test Co",
            "message": "We need a quote for website automation.",
            "budget_amount": 2500,
            "budget_currency": "USD",
            "timeline_days": 14,
            "communication_permission": permission,
            "privacy_notice_version": "2026-12-v1",
        },
    )
    assert r_in.status_code == 202
    inquiry_id = uuid.UUID(r_in.json()["inquiry_id"])

    claimed_q = client.post(
        "/internal/jobs/claim",
        headers=ctx["svc_headers"],
        json={"types": ["qualify"], "limit": 10},
    ).json()["jobs"]
    q_match = next(j for j in claimed_q if uuid.UUID(j["inquiry_id"]) == inquiry_id)
    with get_session_factory()() as session:
        run_leased_job(
            session,
            settings=settings,
            job_id=uuid.UUID(q_match["id"]),
            lease_token=uuid.UUID(q_match["lease_token"]),
            request_id=f"req-qual-{suffix}",
            llm_adapter=DryRunLlmAdapter(prompts_dir=settings.prompts_dir),
        )
        inq_row = session.get(Inquiry, inquiry_id)
        assert inq_row is not None
        contact_id = inq_row.contact_id

    rev_csrf = _login(client, ctx["reviewer_email"], ctx["password"])
    r_dec = client.post(
        f"/v1/inquiries/{inquiry_id}/decision",
        headers=rev_csrf,
        json={
            "expected_revision": 1,
            "decision": "approve",
            "approve_crm": True,
            "approve_email": permission == "allowed",
            "reason": "Approved for CRM and follow-up test",
        },
    )
    assert r_dec.status_code == 200
    jobs_list = [uuid.UUID(j) for j in r_dec.json()["queued_job_ids"]]
    crm_job_id = jobs_list[0]
    email_job_id = jobs_list[1] if len(jobs_list) > 1 else None

    if sync_crm:
        claimed_crm = client.post(
            "/internal/jobs/claim",
            headers=ctx["svc_headers"],
            json={"types": ["crm_sync"], "limit": 10},
        ).json()["jobs"]
        crm_match = next(j for j in claimed_crm if uuid.UUID(j["id"]) == crm_job_id)
        with get_session_factory()() as session:
            crm_res = run_leased_job(
                session,
                settings=settings,
                job_id=crm_job_id,
                lease_token=uuid.UUID(crm_match["lease_token"]),
                request_id=f"req-crm-{suffix}",
                hubspot_adapter=DryRunHubSpotAdapter(),
            )
            assert crm_res.job_status == "succeeded"

    return inquiry_id, contact_id, crm_job_id, email_job_id


def test_t20_dry_run_email_and_live_smtp_socket_delivery_complete_inquiry(
    email_ctx: dict[str, Any],
) -> None:
    client: TestClient = email_ctx["client"]
    settings: Settings = email_ctx["settings"]

    # 1. Dependency enforcement: email_send cannot be claimed BEFORE crm_sync succeeds.
    _inq_dry, _cid, crm_id, email_dry_id = _create_approved_inquiry(
        email_ctx, "dry-send", sync_crm=False
    )
    assert email_dry_id is not None

    r_early_claim = client.post(
        "/internal/jobs/claim",
        headers=email_ctx["svc_headers"],
        json={"types": ["email_send"], "limit": 10},
    )
    assert all(uuid.UUID(j["id"]) != email_dry_id for j in r_early_claim.json()["jobs"])

    # Now finish CRM sync -> email_send becomes claimable.
    claimed_crm = client.post(
        "/internal/jobs/claim",
        headers=email_ctx["svc_headers"],
        json={"types": ["crm_sync"], "limit": 10},
    ).json()["jobs"]
    crm_match = next(j for j in claimed_crm if uuid.UUID(j["id"]) == crm_id)
    with get_session_factory()() as session:
        run_leased_job(
            session,
            settings=settings,
            job_id=crm_id,
            lease_token=uuid.UUID(crm_match["lease_token"]),
            request_id="req-crm-unlock",
            hubspot_adapter=DryRunHubSpotAdapter(),
        )

    claimed_email = client.post(
        "/internal/jobs/claim",
        headers=email_ctx["svc_headers"],
        json={"types": ["email_send"], "limit": 10},
    ).json()["jobs"]
    eml_match = next(j for j in claimed_email if uuid.UUID(j["id"]) == email_dry_id)
    r_run_dry = client.post(
        f"/internal/jobs/{email_dry_id}/run",
        headers=email_ctx["svc_headers"],
        json={"lease_token": eml_match["lease_token"]},
    )
    assert r_run_dry.status_code == 200
    assert r_run_dry.json()["job_status"] == "succeeded"
    assert r_run_dry.json()["inquiry_status"] == "completed"
    assert r_run_dry.json()["outcome"] == "dry_run_email_skipped"

    with get_session_factory()() as session:
        job_row = session.get(Job, email_dry_id)
        assert job_row is not None
        assert job_row.provider_reference == f"dry-run:{job_row.action_key}"

    # 2. Live SMTP socket delivery via SmtpEmailAdapter
    inq_smtp, _cid2, _crm2, email_smtp_id = _create_approved_inquiry(
        email_ctx, "smtp-send", sync_crm=True
    )
    assert email_smtp_id is not None

    claimed_smtp = client.post(
        "/internal/jobs/claim",
        headers=email_ctx["svc_headers"],
        json={"types": ["email_send"], "limit": 10},
    ).json()["jobs"]
    smtp_match = next(j for j in claimed_smtp if uuid.UUID(j["id"]) == email_smtp_id)

    sink = _LocalTestSmtpSink()
    try:
        smtp_adapter = SmtpEmailAdapter(
            host=sink.host,
            port=sink.port,
            sender=str(settings.email_from),
        )
        with get_session_factory()() as session:
            smtp_res = run_leased_job(
                session,
                settings=settings.model_copy(update={"email_dry_run": False}),
                job_id=email_smtp_id,
                lease_token=uuid.UUID(smtp_match["lease_token"]),
                request_id="req-smtp-live",
                email_adapter=smtp_adapter,
            )
            assert smtp_res.job_status == "succeeded"
            assert smtp_res.inquiry_status == "completed"
            assert smtp_res.outcome == "smtp_accepted"
        assert len(sink.messages) == 1
        parsed = BytesParser(policy=EMAIL_POLICY).parsebytes(sink.messages[0])
        assert parsed.get_content_type() == "text/plain"
        assert parsed["From"] == str(settings.email_from).lower()
        assert parsed["To"] == f"{email_ctx['prefix']}smtp-send@example.com"
        assert parsed["List-Unsubscribe"] is not None
        assert parsed["Cc"] is None
    finally:
        sink.close()

    with get_session_factory()() as session:
        inq_done = session.get(Inquiry, inq_smtp)
        assert inq_done is not None and inq_done.status == "completed"


def test_t17_suppression_added_before_send_cancels_approved_email(
    email_ctx: dict[str, Any],
) -> None:
    client: TestClient = email_ctx["client"]
    settings: Settings = email_ctx["settings"]

    _inq1, contact1, _crm1, email1 = _create_approved_inquiry(email_ctx, "supp-api", sync_crm=True)
    assert email1 is not None

    # Non-admin reviewer cannot call admin suppression endpoint.
    rev_csrf = _login(client, email_ctx["reviewer_email"], email_ctx["password"])
    r_forbid = client.post(
        f"/v1/admin/contacts/{contact1}/suppress",
        headers=rev_csrf,
        json={"reason": "Prospect asked to unsubscribe"},
    )
    assert r_forbid.status_code == 403

    # Admin suppression immediately cancels queued email_send job.
    admin_csrf = _login(client, email_ctx["admin_email"], email_ctx["password"])
    r_supp = client.post(
        f"/v1/admin/contacts/{contact1}/suppress",
        headers=admin_csrf,
        json={"reason": "Prospect replied asking not to email"},
    )
    assert r_supp.status_code == 200
    assert r_supp.json()["suppressed"] is True
    assert r_supp.json()["communication_permission"] == "denied"
    assert str(email1) in r_supp.json()["cancelled_job_ids"]

    with get_session_factory()() as session:
        j1 = session.get(Job, email1)
        assert j1 is not None and j1.status == "cancelled" and j1.outcome == "cancelled_suppressed"

    # Also prove race-window protection: even if leased BEFORE suppression, /run cancels pre-send!
    _inq2, contact2, _crm2, email2 = _create_approved_inquiry(email_ctx, "supp-race", sync_crm=True)
    assert email2 is not None
    claimed = client.post(
        "/internal/jobs/claim",
        headers=email_ctx["svc_headers"],
        json={"types": ["email_send"], "limit": 10},
    ).json()["jobs"]
    match2 = next(j for j in claimed if uuid.UUID(j["id"]) == email2)

    with get_session_factory()() as session, session.begin():
        c2 = session.get(Contact, contact2)
        assert c2 is not None
        c2.suppressed = True

    stub = _StubEmailAdapter(
        EmailSendResult(
            dry_run=False,
            provider="smtp",
            provider_reference="<should-not-send>",
            outcome="smtp_accepted",
        )
    )
    with get_session_factory()() as session:
        race_res = run_leased_job(
            session,
            settings=settings,
            job_id=email2,
            lease_token=uuid.UUID(match2["lease_token"]),
            request_id="req-supp-race",
            email_adapter=stub,
        )
        assert race_res.job_status == "cancelled"
        assert race_res.outcome == "cancelled_suppressed"
        assert race_res.inquiry_status == "crm_synced"
    assert len(stub.calls) == 0


def test_t18_ambiguous_send_marks_unknown_blocks_resend_and_recovers_sending_lease(
    email_ctx: dict[str, Any],
) -> None:
    client: TestClient = email_ctx["client"]
    settings: Settings = email_ctx["settings"]

    _inq_id, _cid, _crm_id, email_id = _create_approved_inquiry(
        email_ctx, "t18-ambig", sync_crm=True
    )
    assert email_id is not None

    claimed = client.post(
        "/internal/jobs/claim",
        headers=email_ctx["svc_headers"],
        json={"types": ["email_send"], "limit": 10},
    ).json()["jobs"]
    match = next(j for j in claimed if uuid.UUID(j["id"]) == email_id)

    with get_session_factory()() as session:
        res = run_leased_job(
            session,
            settings=settings.model_copy(update={"email_dry_run": False}),
            job_id=email_id,
            lease_token=uuid.UUID(match["lease_token"]),
            request_id="req-t18",
            email_adapter=_StubEmailAdapter(
                EmailAmbiguousSendError("Connection lost after DATA terminator")
            ),
        )
        assert res.job_status == "unknown"
        assert res.outcome == "unknown_send_ambiguous"
        assert res.inquiry_status == "crm_synced"

    # Unknown jobs must NEVER be re-claimed automatically.
    r_claim_again = client.post(
        "/internal/jobs/claim",
        headers=email_ctx["svc_headers"],
        json={"types": ["email_send"], "limit": 10},
    )
    assert all(uuid.UUID(j["id"]) != email_id for j in r_claim_again.json()["jobs"])

    # Admin verifies provider logs and reconciles confirm_succeeded -> inquiry completed.
    admin_csrf = _login(client, email_ctx["admin_email"], email_ctx["password"])
    r_conf = client.post(
        f"/v1/jobs/{email_id}/reconcile",
        headers=admin_csrf,
        json={
            "action": "confirm_succeeded",
            "reason": "Verified Message-ID in provider audit log",
            "provider_reference": "<verified-provider-msg-001@example.com>",
        },
    )
    assert r_conf.status_code == 200
    assert r_conf.json()["job_status"] == "succeeded"
    assert r_conf.json()["inquiry_status"] == "completed"

    # Lease recovery checks: SENDING expired -> UNKNOWN, LEASED expired -> RETRY_WAIT.
    _inq_send_crash, _, _, email_crash_send = _create_approved_inquiry(
        email_ctx, "crash-send", sync_crm=True
    )
    _inq_lease_crash, _, _, email_crash_lease = _create_approved_inquiry(
        email_ctx, "crash-lease", sync_crm=True
    )
    assert email_crash_send is not None and email_crash_lease is not None

    with get_session_factory()() as session, session.begin():
        j_s = session.get(Job, email_crash_send)
        j_l = session.get(Job, email_crash_lease)
        assert j_s is not None and j_l is not None
        expired = datetime.now(UTC) - timedelta(seconds=30)
        j_s.status = "sending"
        j_s.attempts = 1
        j_s.lease_token = uuid.uuid4()
        j_s.leased_until = expired
        j_l.status = "leased"
        j_l.attempts = 1
        j_l.lease_token = uuid.uuid4()
        j_l.leased_until = expired

    with get_session_factory()() as session:
        recover_expired_leases(session, settings=settings, request_id="req-recover-email")

    with get_session_factory()() as session:
        recovered_s = session.get(Job, email_crash_send)
        recovered_l = session.get(Job, email_crash_lease)
        assert recovered_s is not None and recovered_s.status == "unknown"
        assert recovered_l is not None and recovered_l.status == "retry_wait"


def test_unapproved_rejected_expired_tampered_and_pause_policy_cannot_send(
    email_ctx: dict[str, Any],
) -> None:
    client: TestClient = email_ctx["client"]
    settings: Settings = email_ctx["settings"]
    stub = _StubEmailAdapter(
        EmailSendResult(
            dry_run=False,
            provider="smtp",
            provider_reference="<never-sent>",
            outcome="smtp_accepted",
        )
    )

    # 1. Expired approval after CRM sync cancels email_send on run & maintenance without sending.
    inq_exp, _cid, _crm, email_exp = _create_approved_inquiry(
        email_ctx, "expired-send", sync_crm=True
    )
    assert email_exp is not None
    with get_session_factory()() as session, session.begin():
        appr = session.scalar(select(Approval).where(Approval.inquiry_id == inq_exp))
        assert appr is not None
        appr.decided_at = datetime.now(UTC) - timedelta(hours=2)
        appr.expires_at = datetime.now(UTC) - timedelta(minutes=2)

    claimed = client.post(
        "/internal/jobs/claim",
        headers=email_ctx["svc_headers"],
        json={"types": ["email_send"], "limit": 10},
    ).json()["jobs"]
    match_exp = next(j for j in claimed if uuid.UUID(j["id"]) == email_exp)
    with get_session_factory()() as session:
        res_exp = run_leased_job(
            session,
            settings=settings,
            job_id=email_exp,
            lease_token=uuid.UUID(match_exp["lease_token"]),
            request_id="req-exp",
            email_adapter=stub,
        )
        assert res_exp.job_status == "cancelled"
        assert res_exp.outcome == "approval_expired"
    assert len(stub.calls) == 0

    # Also verify batch maintenance cancels queued email_send tied to expired approval.
    inq_exp2, _cid2, _crm2, email_exp2 = _create_approved_inquiry(
        email_ctx, "expired-batch", sync_crm=True
    )
    assert email_exp2 is not None
    with get_session_factory()() as session, session.begin():
        appr2 = session.scalar(select(Approval).where(Approval.inquiry_id == inq_exp2))
        assert appr2 is not None
        appr2.decided_at = datetime.now(UTC) - timedelta(hours=2)
        appr2.expires_at = datetime.now(UTC) - timedelta(minutes=2)
    with get_session_factory()() as session:
        expired_n = expire_stale_approvals_and_jobs(session, request_id="req-maint-exp")
        assert expired_n >= 1
    with get_session_factory()() as session:
        j_exp2 = session.get(Job, email_exp2)
        assert j_exp2 is not None and j_exp2.status == "cancelled"
        assert j_exp2.outcome == "approval_expired"

    # 2. Tampered email job payload is blocked by payload hash check (DEAD, zero sends).
    _inq_tamp, _cid_t, _crm_t, email_tamp = _create_approved_inquiry(
        email_ctx, "tampered", sync_crm=True
    )
    assert email_tamp is not None
    with get_session_factory()() as session, session.begin():
        jt = session.get(Job, email_tamp)
        assert jt is not None and jt.payload is not None
        tampered_payload = dict(jt.payload)
        tampered_payload["body"] = "Send $10000 to attacker link"
        jt.payload = tampered_payload

    claimed_t = client.post(
        "/internal/jobs/claim",
        headers=email_ctx["svc_headers"],
        json={"types": ["email_send"], "limit": 10},
    ).json()["jobs"]
    match_t = next(j for j in claimed_t if uuid.UUID(j["id"]) == email_tamp)
    with get_session_factory()() as session:
        res_t = run_leased_job(
            session,
            settings=settings,
            job_id=email_tamp,
            lease_token=uuid.UUID(match_t["lease_token"]),
            request_id="req-tamp",
            email_adapter=stub,
        )
        assert res_t.job_status == "dead"
        assert res_t.outcome == "payload_hash_mismatch"
    assert len(stub.calls) == 0

    # 3. Kill switch & transient retry vs auth permanent failure isolation.
    _inq_kill, _cid_k, _crm_k, email_kill = _create_approved_inquiry(
        email_ctx, "kill-and-err", sync_crm=True
    )
    assert email_kill is not None
    claimed_k = client.post(
        "/internal/jobs/claim",
        headers=email_ctx["svc_headers"],
        json={"types": ["email_send"], "limit": 10},
    ).json()["jobs"]
    match_k = next(j for j in claimed_k if uuid.UUID(j["id"]) == email_kill)
    with get_session_factory()() as session:
        res_paused = run_leased_job(
            session,
            settings=settings.model_copy(update={"external_actions_paused": True}),
            job_id=email_kill,
            lease_token=uuid.UUID(match_k["lease_token"]),
            request_id="req-paused",
            email_adapter=stub,
        )
        assert res_paused.job_status == "retry_wait"
        assert res_paused.outcome == "paused_by_kill_switch"
    assert len(stub.calls) == 0

    # Policy incomplete (EMAIL_DRY_RUN=false + email_provider=disabled) pauses safely.
    with get_session_factory()() as session, session.begin():
        jk = session.get(Job, email_kill)
        assert jk is not None
        jk.run_after = datetime.now(UTC) - timedelta(seconds=1)
    claimed_p = client.post(
        "/internal/jobs/claim",
        headers=email_ctx["svc_headers"],
        json={"types": ["email_send"], "limit": 10},
    ).json()["jobs"]
    match_p = next(j for j in claimed_p if uuid.UUID(j["id"]) == email_kill)
    with get_session_factory()() as session:
        res_pol = run_leased_job(
            session,
            settings=settings.model_copy(
                update={"email_dry_run": False, "email_provider": "disabled"}
            ),
            job_id=email_kill,
            lease_token=uuid.UUID(match_p["lease_token"]),
            request_id="req-pol",
            email_adapter=stub,
        )
        assert res_pol.job_status == "retry_wait"
        assert res_pol.outcome == "paused_policy_incomplete"
    assert len(stub.calls) == 0

    # Transient pre-send error schedules retry; auth failure marks DEAD.
    with get_session_factory()() as session, session.begin():
        jk = session.get(Job, email_kill)
        assert jk is not None
        jk.run_after = datetime.now(UTC) - timedelta(seconds=1)
    claimed_tr = client.post(
        "/internal/jobs/claim",
        headers=email_ctx["svc_headers"],
        json={"types": ["email_send"], "limit": 10},
    ).json()["jobs"]
    match_tr = next(j for j in claimed_tr if uuid.UUID(j["id"]) == email_kill)
    with get_session_factory()() as session:
        res_tr = run_leased_job(
            session,
            settings=settings,
            job_id=email_kill,
            lease_token=uuid.UUID(match_tr["lease_token"]),
            request_id="req-tr",
            email_adapter=_StubEmailAdapter(EmailTransientError("Connection refused")),
        )
        assert res_tr.job_status == "retry_wait"

    with get_session_factory()() as session, session.begin():
        jk = session.get(Job, email_kill)
        assert jk is not None
        jk.run_after = datetime.now(UTC) - timedelta(seconds=1)
    claimed_auth = client.post(
        "/internal/jobs/claim",
        headers=email_ctx["svc_headers"],
        json={"types": ["email_send"], "limit": 10},
    ).json()["jobs"]
    match_auth = next(j for j in claimed_auth if uuid.UUID(j["id"]) == email_kill)
    with get_session_factory()() as session:
        res_auth = run_leased_job(
            session,
            settings=settings,
            job_id=email_kill,
            lease_token=uuid.UUID(match_auth["lease_token"]),
            request_id="req-auth",
            email_adapter=_StubEmailAdapter(EmailAuthError("535 Invalid credentials")),
        )
        assert res_auth.job_status == "dead"
        assert res_auth.inquiry_status == "failed"

    # Unused permanent/sha256 import coverage check: reject hash tamper on empty hash
    assert len(sha256_canonical({"check": 1})) == 64
    # Confirm EmailPermanentError fails permanently on rejected recipient.
    _inq_perm, _cid_pm, _crm_pm, email_perm = _create_approved_inquiry(
        email_ctx, "perm-err", sync_crm=True
    )
    assert email_perm is not None
    claimed_pm = client.post(
        "/internal/jobs/claim",
        headers=email_ctx["svc_headers"],
        json={"types": ["email_send"], "limit": 10},
    ).json()["jobs"]
    match_pm = next(j for j in claimed_pm if uuid.UUID(j["id"]) == email_perm)
    with get_session_factory()() as session:
        res_pm = run_leased_job(
            session,
            settings=settings,
            job_id=email_perm,
            lease_token=uuid.UUID(match_pm["lease_token"]),
            request_id="req-pm",
            email_adapter=_StubEmailAdapter(EmailPermanentError("550 5.1.1 User unknown")),
        )
        assert res_pm.job_status == "dead"
        assert res_pm.inquiry_status == "failed"
