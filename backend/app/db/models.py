"""SQLAlchemy 2.x ORM models matching docs/schema.sql."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    CHAR,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Integer,
    SmallInteger,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class IcpVersion(Base):
    __tablename__ = "icp_versions"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    config: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )


class Reviewer(Base):
    __tablename__ = "reviewers"
    __table_args__ = (
        CheckConstraint("role IN ('reviewer','admin')", name="role_valid"),
        CheckConstraint(
            "identity_subject IS NOT NULL OR password_hash IS NOT NULL",
            name="auth_mechanism_present",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    email: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    identity_subject: Mapped[str | None] = mapped_column(Text, unique=True)
    password_hash: Mapped[str | None] = mapped_column(Text)
    role: Mapped[str] = mapped_column(Text, nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )


class Contact(Base):
    __tablename__ = "contacts"
    __table_args__ = (
        CheckConstraint(
            "communication_permission IN ('allowed','denied','unknown')",
            name="communication_permission_valid",
        ),
        CheckConstraint(
            "email_normalized IS NOT NULL OR erased_at IS NOT NULL",
            name="email_or_erased",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    email_normalized: Mapped[str | None] = mapped_column(Text, unique=True)
    display_name: Mapped[str | None] = mapped_column(Text)
    company: Mapped[str | None] = mapped_column(Text)
    hubspot_id: Mapped[str | None] = mapped_column(Text, unique=True)
    communication_permission: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'unknown'")
    )
    suppressed: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    erased_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )


class Inquiry(Base):
    __tablename__ = "inquiries"
    __table_args__ = (
        UniqueConstraint("source", "source_event_id", name="uq_inquiries_source_event"),
        CheckConstraint("revision > 0", name="revision_positive"),
        CheckConstraint(
            "status IN ("
            "'received','invalid','quarantined','queued','processing',"
            "'needs_review','pending_review','approved','rejected',"
            "'expired','crm_synced','completed','failed'"
            ")",
            name="status_valid",
        ),
        Index("inquiries_queue_idx", "status", "received_at"),
        Index("inquiries_contact_idx", "contact_id", "received_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    contact_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("contacts.id"), nullable=False
    )
    source: Mapped[str] = mapped_column(Text, nullable=False)
    source_event_id: Mapped[str] = mapped_column(Text, nullable=False)
    request_hash: Mapped[str | None] = mapped_column(CHAR(64))
    raw_payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    privacy_notice_version: Mapped[str | None] = mapped_column(Text)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))
    status: Mapped[str] = mapped_column(Text, nullable=False)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    review_ready_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )


class Assessment(Base):
    __tablename__ = "assessments"
    __table_args__ = (
        UniqueConstraint("inquiry_id", "revision", name="uq_assessments_inquiry_revision"),
        CheckConstraint("revision > 0", name="revision_positive"),
        CheckConstraint("score BETWEEN 0 AND 100", name="score_range"),
        CheckConstraint("tier IN ('hot','warm','cold')", name="tier_valid"),
        CheckConstraint(
            "(score IS NULL AND tier IS NULL) OR "
            "(score IS NOT NULL AND tier IS NOT NULL AND "
            "tier = CASE WHEN score >= 75 THEN 'hot' WHEN score >= 45 THEN 'warm' ELSE 'cold' END)",
            name="score_tier_consistent",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    inquiry_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("inquiries.id"), nullable=False
    )
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    rubric_version: Mapped[str] = mapped_column(Text, ForeignKey("icp_versions.id"), nullable=False)
    model_id: Mapped[str | None] = mapped_column(Text)
    prompt_version: Mapped[str | None] = mapped_column(Text)
    facts: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    evidence: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB)
    score_parts: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    score: Mapped[int | None] = mapped_column(SmallInteger)
    tier: Mapped[str | None] = mapped_column(Text)
    flags: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    proposed_payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    edited_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("reviewers.id")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )


class Approval(Base):
    __tablename__ = "approvals"
    __table_args__ = (
        UniqueConstraint("inquiry_id", "revision", name="uq_approvals_inquiry_revision"),
        UniqueConstraint("id", "inquiry_id", "revision", name="uq_approvals_id_inquiry_revision"),
        ForeignKeyConstraint(
            ["inquiry_id", "revision"],
            ["assessments.inquiry_id", "assessments.revision"],
            name="fk_approvals_assessment_revision",
        ),
        CheckConstraint("decision IN ('approve','reject')", name="decision_valid"),
        CheckConstraint("expires_at > decided_at", name="expires_after_decision"),
        CheckConstraint(
            "(decision = 'approve' AND approve_crm AND snapshot IS NOT NULL "
            "AND snapshot_hash IS NOT NULL) OR "
            "(decision = 'reject' AND NOT approve_crm AND NOT approve_email)",
            name="decision_flags_snapshot_valid",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    inquiry_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    reviewer_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("reviewers.id"), nullable=False
    )
    decision: Mapped[str] = mapped_column(Text, nullable=False)
    approve_crm: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    approve_email: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    snapshot: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    snapshot_hash: Mapped[str | None] = mapped_column(CHAR(64))
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    decided_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (
        ForeignKeyConstraint(
            ["approval_id", "inquiry_id", "revision"],
            ["approvals.id", "approvals.inquiry_id", "approvals.revision"],
            name="fk_jobs_approval_revision",
        ),
        CheckConstraint("revision > 0", name="revision_positive"),
        CheckConstraint("kind IN ('qualify','crm_sync','email_send')", name="kind_valid"),
        CheckConstraint(
            "status IN ('queued','leased','sending','retry_wait',"
            "'succeeded','dead','unknown','cancelled')",
            name="status_valid",
        ),
        CheckConstraint("attempts >= 0", name="attempts_nonnegative"),
        CheckConstraint("max_attempts > 0", name="max_attempts_positive"),
        CheckConstraint("attempts <= max_attempts", name="attempts_within_max"),
        CheckConstraint(
            "(kind = 'qualify' AND approval_id IS NULL) OR "
            "(kind IN ('crm_sync','email_send') AND approval_id IS NOT NULL "
            "AND payload_hash IS NOT NULL)",
            name="approval_required_for_external",
        ),
        CheckConstraint(
            "kind <> 'email_send' OR depends_on IS NOT NULL",
            name="email_depends_on_crm",
        ),
        CheckConstraint("depends_on IS NULL OR depends_on <> id", name="no_self_dependency"),
        CheckConstraint(
            "status NOT IN ('leased','sending') OR "
            "(lease_token IS NOT NULL AND leased_until IS NOT NULL)",
            name="lease_fields_when_active",
        ),
        Index(
            "jobs_due_idx",
            "kind",
            "run_after",
            postgresql_where=text("status IN ('queued','retry_wait')"),
        ),
        Index(
            "jobs_lease_idx",
            "leased_until",
            postgresql_where=text("status IN ('leased','sending')"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    inquiry_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("inquiries.id"), nullable=False
    )
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    approval_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    action_key: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    depends_on: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("jobs.id"))
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'queued'"))
    payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    payload_hash: Mapped[str | None] = mapped_column(CHAR(64))
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("5"))
    run_after: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    lease_token: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    leased_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    provider_reference: Mapped[str | None] = mapped_column(Text)
    outcome: Mapped[str | None] = mapped_column(Text)
    last_error_code: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )


class AuditEvent(Base):
    __tablename__ = "audit_events"
    __table_args__ = (
        CheckConstraint(
            "actor_type IN ('system','reviewer','admin','source')",
            name="actor_type_valid",
        ),
        Index("audit_inquiry_idx", "inquiry_id", "created_at"),
        Index("audit_retention_idx", "created_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    inquiry_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("inquiries.id")
    )
    job_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("jobs.id"))
    actor_type: Mapped[str] = mapped_column(Text, nullable=False)
    actor_id: Mapped[str | None] = mapped_column(Text)
    event_type: Mapped[str] = mapped_column(Text, nullable=False)
    correlation_id: Mapped[str] = mapped_column(Text, nullable=False)
    event_metadata: Mapped[dict[str, Any]] = mapped_column(
        "metadata", JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
