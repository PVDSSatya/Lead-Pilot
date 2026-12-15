"""Idempotent synthetic demonstration data seeder for development and testing."""

from __future__ import annotations

import json
import os
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import hash_password, verify_password
from app.config import Settings, get_settings
from app.db.models import (
    Approval,
    Assessment,
    AuditEvent,
    Contact,
    IcpVersion,
    Inquiry,
    Job,
    Reviewer,
)
from app.db.session import get_session_factory
from app.domain.models import sha256_canonical
from app.domain.scoring import load_icp_config
from app.domain.validation import normalize_email_address

_DEFAULT_FIXTURE_PATH = (
    Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "synthetic_demo.json"
)


@dataclass(frozen=True, slots=True)
class SeedSummary:
    icp_versions_created: int
    reviewers_created: int
    contacts_created: int
    inquiries_created: int
    assessments_created: int
    approvals_created: int
    jobs_created: int
    audit_events_created: int
    generated_reviewer_passwords: dict[str, str]


def _resolve_demo_password(role: str) -> tuple[str, bool]:
    env_var = "DEMO_ADMIN_PASSWORD" if role == "admin" else "DEMO_REVIEWER_PASSWORD"
    configured = os.environ.get(env_var, "").strip()
    if configured and "change_me" not in configured.lower() and len(configured) >= 8:
        return configured, False
    return secrets.token_urlsafe(15), True


def seed_demo_data(
    session: Session,
    settings: Settings,
    *,
    fixture_path: Path | None = None,
) -> SeedSummary:
    """Seed ICP-001, synthetic reviewers, and demo inquiries idempotently."""
    if settings.app_env in ("staging", "production"):
        raise RuntimeError(f"Refusing to seed synthetic demo data in APP_ENV={settings.app_env}.")

    resolved_fixture = fixture_path or _DEFAULT_FIXTURE_PATH
    fixture: dict[str, Any] = json.loads(resolved_fixture.read_text(encoding="utf-8"))

    counts = {
        "icp_versions": 0,
        "reviewers": 0,
        "contacts": 0,
        "inquiries": 0,
        "assessments": 0,
        "approvals": 0,
        "jobs": 0,
        "audit_events": 0,
    }
    generated_passwords: dict[str, str] = {}

    icp_config = load_icp_config(settings.config_dir, "ICP-001")
    if session.get(IcpVersion, "ICP-001") is None:
        session.add(IcpVersion(id="ICP-001", config=icp_config))
        counts["icp_versions"] += 1

    reviewers_by_email: dict[str, Reviewer] = {}
    for rev_data in fixture["reviewers"]:
        email_norm = normalize_email_address(rev_data["email"])
        existing_rev = session.scalar(select(Reviewer).where(Reviewer.email == email_norm))
        raw_password, was_generated = _resolve_demo_password(rev_data["role"])
        if existing_rev is None:
            if was_generated:
                generated_passwords[email_norm] = raw_password
            existing_rev = Reviewer(
                email=email_norm,
                role=rev_data["role"],
                password_hash=hash_password(raw_password),
                active=True,
            )
            session.add(existing_rev)
            session.flush()
            counts["reviewers"] += 1
        elif not was_generated and (
            not existing_rev.password_hash
            or not verify_password(existing_rev.password_hash, raw_password)
        ):
            # Sync explicit DEMO_*_PASSWORD updates into existing demo accounts on re-seed.
            existing_rev.password_hash = hash_password(raw_password)
            existing_rev.active = True
        reviewers_by_email[email_norm] = existing_rev

    for scenario in fixture["scenarios"]:
        contact_data = scenario["contact"]
        email_norm = normalize_email_address(contact_data["email"])
        contact = session.scalar(select(Contact).where(Contact.email_normalized == email_norm))
        if contact is None:
            contact = Contact(
                email_normalized=email_norm,
                display_name=contact_data["display_name"],
                company=contact_data["company"],
                communication_permission=contact_data["communication_permission"],
                suppressed=contact_data["suppressed"],
            )
            session.add(contact)
            session.flush()
            counts["contacts"] += 1

        inq_data = scenario["inquiry"]
        inquiry = session.scalar(
            select(Inquiry).where(
                Inquiry.source == inq_data["source"],
                Inquiry.source_event_id == inq_data["source_event_id"],
            )
        )
        if inquiry is None:
            now = datetime.now(UTC)
            payload = inq_data["payload"]
            review_ready = (
                now
                if inq_data["status"] in ("pending_review", "needs_review", "rejected")
                else None
            )
            inquiry = Inquiry(
                contact_id=contact.id,
                source=inq_data["source"],
                source_event_id=inq_data["source_event_id"],
                request_hash=sha256_canonical(payload),
                raw_payload=payload,
                privacy_notice_version=inq_data["privacy_notice_version"],
                revision=1,
                status=inq_data["status"],
                review_ready_at=review_ready,
            )
            session.add(inquiry)
            session.flush()
            counts["inquiries"] += 1

            session.add(
                AuditEvent(
                    inquiry_id=inquiry.id,
                    actor_type="system",
                    actor_id="seed_demo",
                    event_type="demo_inquiry_seeded",
                    correlation_id=f"seed-{inq_data['source_event_id']}",
                    event_metadata={
                        "scenario": scenario["key"],
                        "status": inq_data["status"],
                    },
                )
            )
            counts["audit_events"] += 1

        if "assessment" in scenario:
            existing_assessment = session.scalar(
                select(Assessment).where(
                    Assessment.inquiry_id == inquiry.id,
                    Assessment.revision == inquiry.revision,
                )
            )
            if existing_assessment is None:
                ass_data = scenario["assessment"]
                session.add(
                    Assessment(
                        inquiry_id=inquiry.id,
                        revision=inquiry.revision,
                        rubric_version=ass_data["rubric_version"],
                        model_id=ass_data["model_id"],
                        prompt_version=ass_data["prompt_version"],
                        facts=ass_data["facts"],
                        evidence=ass_data["evidence"],
                        score_parts=ass_data["score_parts"],
                        score=ass_data["score"],
                        tier=ass_data["tier"],
                        flags=ass_data["flags"],
                        proposed_payload=ass_data["proposed_payload"],
                    )
                )
                session.flush()
                counts["assessments"] += 1

        if "approval" in scenario:
            existing_approval = session.scalar(
                select(Approval).where(
                    Approval.inquiry_id == inquiry.id,
                    Approval.revision == inquiry.revision,
                )
            )
            if existing_approval is None:
                app_data = scenario["approval"]
                reviewer = reviewers_by_email[app_data["reviewer_email"]]
                decided_at = datetime.now(UTC)
                expires_at = decided_at + timedelta(hours=settings.approval_ttl_hours)
                session.add(
                    Approval(
                        inquiry_id=inquiry.id,
                        revision=inquiry.revision,
                        reviewer_id=reviewer.id,
                        decision=app_data["decision"],
                        approve_crm=app_data["approve_crm"],
                        approve_email=app_data["approve_email"],
                        snapshot=None,
                        snapshot_hash=None,
                        reason=app_data["reason"],
                        decided_at=decided_at,
                        expires_at=expires_at,
                    )
                )
                counts["approvals"] += 1

        if scenario.get("queued_qualify_job"):
            action_key = f"qualify:{inquiry.id}:{inquiry.revision}"
            existing_job = session.scalar(select(Job).where(Job.action_key == action_key))
            if existing_job is None:
                session.add(
                    Job(
                        inquiry_id=inquiry.id,
                        revision=inquiry.revision,
                        approval_id=None,
                        kind="qualify",
                        action_key=action_key,
                        status="queued",
                        max_attempts=settings.job_max_attempts,
                    )
                )
                counts["jobs"] += 1

    return SeedSummary(
        icp_versions_created=counts["icp_versions"],
        reviewers_created=counts["reviewers"],
        contacts_created=counts["contacts"],
        inquiries_created=counts["inquiries"],
        assessments_created=counts["assessments"],
        approvals_created=counts["approvals"],
        jobs_created=counts["jobs"],
        audit_events_created=counts["audit_events"],
        generated_reviewer_passwords=generated_passwords,
    )


def main() -> None:
    settings = get_settings()
    session_factory = get_session_factory()
    with session_factory() as session, session.begin():
        summary = seed_demo_data(session, settings)

    print(
        json.dumps(
            {
                "icp_versions_created": summary.icp_versions_created,
                "reviewers_created": summary.reviewers_created,
                "contacts_created": summary.contacts_created,
                "inquiries_created": summary.inquiries_created,
                "assessments_created": summary.assessments_created,
                "approvals_created": summary.approvals_created,
                "jobs_created": summary.jobs_created,
                "audit_events_created": summary.audit_events_created,
            }
        )
    )
    if summary.generated_reviewer_passwords:
        print(
            "Generated temporary local dev passwords for new synthetic accounts "
            "(set DEMO_ADMIN_PASSWORD / DEMO_REVIEWER_PASSWORD in infra/.env to customize):"
        )
        for email, pwd in summary.generated_reviewer_passwords.items():
            print(f"  {email}: {pwd}")


if __name__ == "__main__":
    main()
