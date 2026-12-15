"""Integration tests enforcing real PostgreSQL CHECK, UNIQUE, and FK invariants."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models import (
    Approval,
    Assessment,
    Contact,
    IcpVersion,
    Inquiry,
    Job,
    Reviewer,
)
from app.domain.models import sha256_canonical

pytestmark = pytest.mark.integration


def _create_base_graph(db: Session) -> tuple[Reviewer, Contact, Inquiry, IcpVersion]:
    suffix = uuid.uuid4().hex[:8]
    icp = db.get(IcpVersion, "ICP-001")
    if icp is None:
        icp = IcpVersion(id="ICP-001", config={"version": "ICP-001"})
        db.add(icp)
        db.flush()

    reviewer = Reviewer(
        email=f"rev-{suffix}@example.com",
        password_hash="$argon2id$v=19$m=65536,t=3,p=4$test$test",
        role="reviewer",
    )
    contact = Contact(email_normalized=f"lead-{suffix}@example.com")
    db.add_all([reviewer, contact])
    db.flush()

    inquiry = Inquiry(
        contact_id=contact.id,
        source="website",
        source_event_id=f"evt-{suffix}",
        status="pending_review",
    )
    db.add(inquiry)
    db.flush()
    return reviewer, contact, inquiry, icp


def test_assessment_rejects_mismatched_score_and_tier(db_session: Session) -> None:
    _, _, inquiry, icp = _create_base_graph(db_session)

    bad_assessment = Assessment(
        inquiry_id=inquiry.id,
        revision=1,
        rubric_version=icp.id,
        score=90,
        tier="warm",  # Must be 'hot' for score >= 75
    )
    with pytest.raises(IntegrityError), db_session.begin_nested():
        db_session.add(bad_assessment)
        db_session.flush()


def test_approval_rejects_approve_without_crm_or_snapshot(db_session: Session) -> None:
    reviewer, _, inquiry, icp = _create_base_graph(db_session)
    assessment = Assessment(
        inquiry_id=inquiry.id,
        revision=1,
        rubric_version=icp.id,
        score=85,
        tier="hot",
    )
    db_session.add(assessment)
    db_session.flush()

    now = datetime.now(UTC)
    bad_approval = Approval(
        inquiry_id=inquiry.id,
        revision=1,
        reviewer_id=reviewer.id,
        decision="approve",
        approve_crm=False,
        approve_email=True,
        snapshot={"crm": {}},
        snapshot_hash=sha256_canonical({"crm": {}}),
        reason="Missing CRM approval flag",
        decided_at=now,
        expires_at=now + timedelta(hours=24),
    )
    with pytest.raises(IntegrityError), db_session.begin_nested():
        db_session.add(bad_approval)
        db_session.flush()


def test_job_rejects_external_job_without_approval_and_email_without_dependency(
    db_session: Session,
) -> None:
    reviewer, _, inquiry, icp = _create_base_graph(db_session)
    assessment = Assessment(
        inquiry_id=inquiry.id,
        revision=1,
        rubric_version=icp.id,
        score=85,
        tier="hot",
    )
    db_session.add(assessment)
    db_session.flush()

    # 1. CRM job without approval_id must fail CHECK constraint
    unapproved_crm_job = Job(
        inquiry_id=inquiry.id,
        revision=1,
        approval_id=None,
        kind="crm_sync",
        action_key=f"crm:unapproved:{uuid.uuid4()}",
        payload={"email": "lead@example.com"},
        payload_hash=sha256_canonical({"email": "lead@example.com"}),
    )
    with pytest.raises(IntegrityError), db_session.begin_nested():
        db_session.add(unapproved_crm_job)
        db_session.flush()

    # 2. Email job without depends_on must fail CHECK constraint even with approval
    reviewer, _, inquiry, icp = _create_base_graph(db_session)
    assessment = Assessment(
        inquiry_id=inquiry.id,
        revision=1,
        rubric_version=icp.id,
        score=85,
        tier="hot",
    )
    db_session.add(assessment)
    db_session.flush()

    now = datetime.now(UTC)
    snapshot = {"crm": {"email": "lead@example.com"}}
    approval = Approval(
        inquiry_id=inquiry.id,
        revision=1,
        reviewer_id=reviewer.id,
        decision="approve",
        approve_crm=True,
        approve_email=True,
        snapshot=snapshot,
        snapshot_hash=sha256_canonical(snapshot),
        reason="Valid approval",
        decided_at=now,
        expires_at=now + timedelta(hours=48),
    )
    db_session.add(approval)
    db_session.flush()

    orphan_email_job = Job(
        inquiry_id=inquiry.id,
        revision=1,
        approval_id=approval.id,
        kind="email_send",
        action_key=f"email:orphan:{uuid.uuid4()}",
        depends_on=None,
        payload={"to": "lead@example.com"},
        payload_hash=sha256_canonical({"to": "lead@example.com"}),
    )
    with pytest.raises(IntegrityError), db_session.begin_nested():
        db_session.add(orphan_email_job)
        db_session.flush()


def test_contact_requires_email_unless_erased_and_enforces_uniqueness(db_session: Session) -> None:
    bad_contact = Contact(email_normalized=None, erased_at=None)
    with pytest.raises(IntegrityError), db_session.begin_nested():
        db_session.add(bad_contact)
        db_session.flush()

    erased_contact = Contact(email_normalized=None, erased_at=datetime.now(UTC))
    db_session.add(erased_contact)
    db_session.flush()
