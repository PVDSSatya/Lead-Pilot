"""End-to-end pipeline and concurrent burst load tests (T24)."""

from __future__ import annotations

import socket
import threading
import time
import uuid
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select

from app.adapters.email import SmtpEmailAdapter
from app.adapters.hubspot import DryRunHubSpotAdapter
from app.adapters.llm import DryRunLlmAdapter
from app.auth import SESSION_COOKIE_NAME, hash_password
from app.config import Settings, get_settings
from app.db.models import Approval, Assessment, AuditEvent, Contact, Inquiry, Job, Reviewer
from app.db.session import get_session_factory
from app.main import create_app
from app.services.dispatcher import run_leased_job

pytestmark = pytest.mark.e2e


class _CaptureSmtpSink:
    """In-process RFC 5321 SMTP capture server for E2E verification."""

    def __init__(self) -> None:
        self.received_count = 0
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
                conn.sendall(b"220 e2e-smtp ESMTP ready\r\n")
                in_data = False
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
                                self.received_count += 1
                                conn.sendall(b"250 2.0.0 OK accepted\r\n")
                            continue
                        cmd = line.decode("ascii", errors="replace").upper()
                        if cmd.startswith("EHLO") or cmd.startswith("HELO"):
                            conn.sendall(b"250-e2e-smtp\r\n250 SMTPUTF8\r\n")
                        elif cmd.startswith("MAIL FROM:") or cmd.startswith("RCPT TO:"):
                            conn.sendall(b"250 OK\r\n")
                        elif cmd == "DATA":
                            in_data = True
                            conn.sendall(b"354 End data with <CR><LF>.<CR><LF>\r\n")
                        elif cmd == "QUIT":
                            conn.sendall(b"221 Bye\r\n")
                            return
                        else:
                            conn.sendall(b"250 OK\r\n")

    def close(self) -> None:
        self._stop.set()
        self._sock.close()
        self._thread.join(timeout=2.0)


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
        session.execute(delete(Contact).where(Contact.email_normalized.like(f"{prefix}%")))
        session.execute(delete(AuditEvent).where(AuditEvent.correlation_id.like(f"%{prefix}%")))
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
def e2e_ctx() -> Generator[dict[str, Any], None, None]:
    run_id = uuid.uuid4().hex[:10]
    prefix = f"e2e-{run_id}-"
    settings = get_settings()
    app = create_app(settings)

    deferred: dict[uuid.UUID, datetime] = {}
    with get_session_factory()() as session, session.begin():
        for job in session.scalars(select(Job).where(Job.status.in_(["queued", "retry_wait"]))):
            deferred[job.id] = job.run_after
            job.run_after = datetime.now(UTC) + timedelta(hours=1)

        admin_email = f"{prefix}admin@example.com"
        password = f"E2ePass!{run_id}"
        session.add(
            Reviewer(
                email=admin_email,
                password_hash=hash_password(password),
                role="admin",
                active=True,
            )
        )

    try:
        with TestClient(app) as client:
            yield {
                "app": app,
                "client": client,
                "settings": settings,
                "prefix": prefix,
                "admin_email": admin_email,
                "password": password,
                "src_headers": {
                    "Authorization": f"Bearer {settings.intake_source_token.get_secret_value()}",
                    "X-Request-ID": f"req-src-{prefix}",
                },
                "svc_headers": {
                    "Authorization": f"Bearer {settings.n8n_service_token.get_secret_value()}",
                    "X-Request-ID": f"req-svc-{prefix}",
                },
            }
    finally:
        _cleanup(prefix, [f"{prefix}admin@example.com"])
        if deferred:
            with get_session_factory()() as session, session.begin():
                for j_id, orig_run_after in deferred.items():
                    j_obj = session.get(Job, j_id)
                    if j_obj is not None:
                        j_obj.run_after = orig_run_after


def test_full_end_to_end_lead_lifecycle_and_reporting(e2e_ctx: dict[str, Any]) -> None:
    client: TestClient = e2e_ctx["client"]
    settings: Settings = e2e_ctx["settings"]
    prefix: str = e2e_ctx["prefix"]

    # 1. Intake
    r_in = client.post(
        "/v1/intake",
        headers=e2e_ctx["src_headers"],
        json={
            "source": "website",
            "source_event_id": f"{prefix}flow1",
            "name": "Jordan Lifecycle",
            "email": f"{prefix}flow1@example.com",
            "company": "Lifecycle Studio",
            "message": "We need a quote for website automation.",
            "budget_amount": 3500,
            "budget_currency": "USD",
            "timeline_days": 14,
            "communication_permission": "allowed",
            "privacy_notice_version": "2026-12-v1",
        },
    )
    assert r_in.status_code == 202
    inq_id = uuid.UUID(r_in.json()["inquiry_id"])

    # 2. Claim & qualify
    q_jobs = client.post(
        "/internal/jobs/claim",
        headers=e2e_ctx["svc_headers"],
        json={"types": ["qualify"], "limit": 5},
    ).json()["jobs"]
    q_match = next(j for j in q_jobs if uuid.UUID(j["inquiry_id"]) == inq_id)
    with get_session_factory()() as session:
        q_res = run_leased_job(
            session,
            settings=settings,
            job_id=uuid.UUID(q_match["id"]),
            lease_token=uuid.UUID(q_match["lease_token"]),
            request_id=f"req-qual-{prefix}",
            llm_adapter=DryRunLlmAdapter(prompts_dir=settings.prompts_dir),
        )
        assert q_res.inquiry_status == "pending_review"
        assert q_res.tier == "hot"

    # 3. Reviewer signs in via UI, visits detail, edits draft -> rev 2, approves CRM + Email
    r_login_page = client.get("/login")
    assert r_login_page.status_code == 200
    r_login_post = client.post(
        "/login",
        data={"email": e2e_ctx["admin_email"], "password": e2e_ctx["password"]},
        follow_redirects=False,
    )
    assert r_login_post.status_code == 303 and SESSION_COOKIE_NAME in client.cookies

    r_detail = client.get(f"/review/{inq_id}")
    assert r_detail.status_code == 200 and f"{prefix}flow1" in r_detail.text

    # Obtain CSRF token from /v1/auth/me for JSON edit + approve (matches UI session).
    csrf_tok = client.get("/v1/auth/me").json()["csrf_token"]
    headers_csrf = {"X-CSRF-Token": csrf_tok}

    r_edit = client.patch(
        f"/v1/inquiries/{inq_id}/proposal",
        headers=headers_csrf,
        json={
            "expected_revision": 1,
            "facts": {
                "service_fit": "direct",
                "buying_intent": "explicit",
                "budget_fit": "meets",
                "timeline_band": "within_30",
                "decision_role": "decision_maker",
            },
            "evidence": [
                {"fact": "service_fit", "field": "message", "excerpt": "website automation"},
                {"fact": "buying_intent", "field": "message", "excerpt": "need a quote"},
                {"fact": "budget_fit", "field": "budget_amount", "excerpt": "3500"},
                {"fact": "timeline_band", "field": "timeline_days", "excerpt": "14"},
                {
                    "fact": "decision_role",
                    "field": "reviewer_note",
                    "excerpt": "Confirmed founder in initial intro call.",
                },
            ],
            "crm_payload": {"firstname": "Jordan", "company": "Lifecycle Studio"},
            "email_draft": {
                "subject": "Re: Website automation quote",
                "body": "Hi Jordan, thanks for reaching out. Happy to walk through a scope.",
            },
            "edit_reason": "Verified role and personalized follow-up",
        },
    )
    assert r_edit.status_code == 200 and r_edit.json()["inquiry"]["revision"] == 2

    r_dec = client.post(
        f"/v1/inquiries/{inq_id}/decision",
        headers=headers_csrf,
        json={
            "expected_revision": 2,
            "decision": "approve",
            "approve_crm": True,
            "approve_email": True,
            "reason": "Verified lead and reply wording",
        },
    )
    assert r_dec.status_code == 200
    crm_job_id, email_job_id = [uuid.UUID(j) for j in r_dec.json()["queued_job_ids"]]

    # 4. Dispatch CRM dry-run -> Dispatch Email via SMTP test sink
    c_jobs = client.post(
        "/internal/jobs/claim",
        headers=e2e_ctx["svc_headers"],
        json={"types": ["crm_sync", "email_send"], "limit": 5},
    ).json()["jobs"]
    c_match = next(j for j in c_jobs if uuid.UUID(j["id"]) == crm_job_id)
    with get_session_factory()() as session:
        c_res = run_leased_job(
            session,
            settings=settings,
            job_id=crm_job_id,
            lease_token=uuid.UUID(c_match["lease_token"]),
            request_id=f"req-crm-{prefix}",
            hubspot_adapter=DryRunHubSpotAdapter(),
        )
        assert c_res.inquiry_status == "crm_synced"

    e_jobs = client.post(
        "/internal/jobs/claim",
        headers=e2e_ctx["svc_headers"],
        json={"types": ["email_send"], "limit": 5},
    ).json()["jobs"]
    e_match = next(j for j in e_jobs if uuid.UUID(j["id"]) == email_job_id)

    sink = _CaptureSmtpSink()
    try:
        smtp = SmtpEmailAdapter(host=sink.host, port=sink.port, sender=str(settings.email_from))
        with get_session_factory()() as session:
            e_res = run_leased_job(
                session,
                settings=settings.model_copy(update={"email_dry_run": False}),
                job_id=email_job_id,
                lease_token=uuid.UUID(e_match["lease_token"]),
                request_id=f"req-email-{prefix}",
                email_adapter=smtp,
            )
            assert e_res.job_status == "succeeded"
            assert e_res.inquiry_status == "completed"
        assert sink.received_count == 1
    finally:
        sink.close()

    # 5. Check UI Monitor, Report & Audit
    assert client.get("/jobs").status_code == 200
    r_reports = client.get("/v1/reports")
    assert r_reports.status_code == 200 and r_reports.json()["email_outcomes"]["accepted"] >= 1


def test_t24_concurrent_burst_intake_and_qualification_latency_sla(
    e2e_ctx: dict[str, Any],
) -> None:
    app = e2e_ctx["app"]
    settings: Settings = e2e_ctx["settings"]
    prefix: str = e2e_ctx["prefix"]

    total_burst = 12
    # 2 events share an email to verify concurrent dedupe alongside 10 unique contacts.
    emails = [
        f"{prefix}shared@example.com" if idx < 2 else f"{prefix}lead{idx}@example.com"
        for idx in range(total_burst)
    ]

    started = time.perf_counter()

    def _submit(idx: int) -> tuple[int, str]:
        with TestClient(app) as local_client:
            resp = local_client.post(
                "/v1/intake",
                headers=e2e_ctx["src_headers"],
                json={
                    "source": "website",
                    "source_event_id": f"{prefix}burst-{idx}",
                    "name": f"Burst Prospect {idx}",
                    "email": emails[idx],
                    "company": "Burst Corp",
                    "message": "Need a quote for automating inbound sales leads within 20 days.",
                    "budget_amount": 2000,
                    "budget_currency": "USD",
                    "timeline_days": 20,
                    "communication_permission": "allowed",
                    "privacy_notice_version": "2026-12-v1",
                },
            )
            return resp.status_code, resp.json().get("inquiry_id", "")

    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(_submit, range(total_burst)))

    assert all(code == 202 for code, _ in results)
    inquiry_ids = {uuid.UUID(iid) for _, iid in results}
    assert len(inquiry_ids) == total_burst

    # Drain all burst qualify jobs sequentially/concurrently via claim + run.
    processed_inquiries: set[uuid.UUID] = set()
    client: TestClient = e2e_ctx["client"]
    while len(processed_inquiries) < total_burst:
        claimed = client.post(
            "/internal/jobs/claim",
            headers=e2e_ctx["svc_headers"],
            json={"types": ["qualify"], "limit": 10},
        ).json()["jobs"]
        if not claimed:
            break
        for j in claimed:
            uid = uuid.UUID(j["inquiry_id"])
            if uid in inquiry_ids:
                with get_session_factory()() as session:
                    run_leased_job(
                        session,
                        settings=settings,
                        job_id=uuid.UUID(j["id"]),
                        lease_token=uuid.UUID(j["lease_token"]),
                        request_id=f"req-burst-{prefix}",
                        llm_adapter=DryRunLlmAdapter(prompts_dir=settings.prompts_dir),
                    )
                processed_inquiries.add(uid)

    elapsed_total = time.perf_counter() - started
    assert len(processed_inquiries) == total_burst
    assert elapsed_total < 60.0

    with get_session_factory()() as session:
        contact_count = int(
            session.scalar(
                select(func.count())
                .select_from(Contact)
                .where(Contact.email_normalized.like(f"{prefix}%"))
            )
            or 0
        )
        assert contact_count == total_burst - 1  # shared email deduplicated cleanly
        ready_count = int(
            session.scalar(
                select(func.count())
                .select_from(Inquiry)
                .where(Inquiry.id.in_(inquiry_ids), Inquiry.status == "pending_review")
            )
            or 0
        )
        assert ready_count == total_burst
