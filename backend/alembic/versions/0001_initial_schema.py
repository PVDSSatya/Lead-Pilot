"""Initial LeadPilot AI PostgreSQL schema.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-14
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0001_initial_schema"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "icp_versions",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("config", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name="pk_icp_versions"),
    )

    op.create_table(
        "reviewers",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("email", sa.Text(), nullable=False),
        sa.Column("identity_subject", sa.Text(), nullable=True),
        sa.Column("password_hash", sa.Text(), nullable=True),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("role IN ('reviewer','admin')", name="ck_reviewers_role_valid"),
        sa.CheckConstraint(
            "identity_subject IS NOT NULL OR password_hash IS NOT NULL",
            name="ck_reviewers_auth_mechanism_present",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_reviewers"),
        sa.UniqueConstraint("email", name="uq_reviewers_email"),
        sa.UniqueConstraint("identity_subject", name="uq_reviewers_identity_subject"),
    )

    op.create_table(
        "contacts",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("email_normalized", sa.Text(), nullable=True),
        sa.Column("display_name", sa.Text(), nullable=True),
        sa.Column("company", sa.Text(), nullable=True),
        sa.Column("hubspot_id", sa.Text(), nullable=True),
        sa.Column(
            "communication_permission",
            sa.Text(),
            server_default=sa.text("'unknown'"),
            nullable=False,
        ),
        sa.Column("suppressed", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("erased_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "communication_permission IN ('allowed','denied','unknown')",
            name="ck_contacts_communication_permission_valid",
        ),
        sa.CheckConstraint(
            "email_normalized IS NOT NULL OR erased_at IS NOT NULL",
            name="ck_contacts_email_or_erased",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_contacts"),
        sa.UniqueConstraint("email_normalized", name="uq_contacts_email_normalized"),
        sa.UniqueConstraint("hubspot_id", name="uq_contacts_hubspot_id"),
    )

    op.create_table(
        "inquiries",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("contact_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("source_event_id", sa.Text(), nullable=False),
        sa.Column("request_hash", sa.CHAR(length=64), nullable=True),
        sa.Column("raw_payload", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("privacy_notice_version", sa.Text(), nullable=True),
        sa.Column("revision", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column(
            "received_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("review_ready_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("revision > 0", name="ck_inquiries_revision_positive"),
        sa.CheckConstraint(
            "status IN ("
            "'received','invalid','quarantined','queued','processing',"
            "'needs_review','pending_review','approved','rejected',"
            "'expired','crm_synced','completed','failed'"
            ")",
            name="ck_inquiries_status_valid",
        ),
        sa.ForeignKeyConstraint(
            ["contact_id"], ["contacts.id"], name="fk_inquiries_contact_id_contacts"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_inquiries"),
        sa.UniqueConstraint("source", "source_event_id", name="uq_inquiries_source_event"),
    )
    op.create_index("inquiries_queue_idx", "inquiries", ["status", "received_at"], unique=False)
    op.create_index(
        "inquiries_contact_idx", "inquiries", ["contact_id", "received_at"], unique=False
    )

    op.create_table(
        "assessments",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("inquiry_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("rubric_version", sa.Text(), nullable=False),
        sa.Column("model_id", sa.Text(), nullable=True),
        sa.Column("prompt_version", sa.Text(), nullable=True),
        sa.Column("facts", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("evidence", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("score_parts", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("score", sa.SmallInteger(), nullable=True),
        sa.Column("tier", sa.Text(), nullable=True),
        sa.Column(
            "flags",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("proposed_payload", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("edited_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("revision > 0", name="ck_assessments_revision_positive"),
        sa.CheckConstraint("score BETWEEN 0 AND 100", name="ck_assessments_score_range"),
        sa.CheckConstraint("tier IN ('hot','warm','cold')", name="ck_assessments_tier_valid"),
        sa.CheckConstraint(
            "(score IS NULL AND tier IS NULL) OR "
            "(score IS NOT NULL AND tier IS NOT NULL AND "
            "tier = CASE WHEN score >= 75 THEN 'hot' WHEN score >= 45 THEN 'warm' ELSE 'cold' END)",
            name="ck_assessments_score_tier_consistent",
        ),
        sa.ForeignKeyConstraint(
            ["edited_by"], ["reviewers.id"], name="fk_assessments_edited_by_reviewers"
        ),
        sa.ForeignKeyConstraint(
            ["inquiry_id"], ["inquiries.id"], name="fk_assessments_inquiry_id_inquiries"
        ),
        sa.ForeignKeyConstraint(
            ["rubric_version"],
            ["icp_versions.id"],
            name="fk_assessments_rubric_version_icp_versions",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_assessments"),
        sa.UniqueConstraint("inquiry_id", "revision", name="uq_assessments_inquiry_revision"),
    )

    op.create_table(
        "approvals",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("inquiry_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("reviewer_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("decision", sa.Text(), nullable=False),
        sa.Column("approve_crm", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("approve_email", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("snapshot_hash", sa.CHAR(length=64), nullable=True),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column(
            "decided_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("decision IN ('approve','reject')", name="ck_approvals_decision_valid"),
        sa.CheckConstraint("expires_at > decided_at", name="ck_approvals_expires_after_decision"),
        sa.CheckConstraint(
            "(decision = 'approve' AND approve_crm AND snapshot IS NOT NULL "
            "AND snapshot_hash IS NOT NULL) OR "
            "(decision = 'reject' AND NOT approve_crm AND NOT approve_email)",
            name="ck_approvals_decision_flags_snapshot_valid",
        ),
        sa.ForeignKeyConstraint(
            ["inquiry_id", "revision"],
            ["assessments.inquiry_id", "assessments.revision"],
            name="fk_approvals_assessment_revision",
        ),
        sa.ForeignKeyConstraint(
            ["reviewer_id"], ["reviewers.id"], name="fk_approvals_reviewer_id_reviewers"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_approvals"),
        sa.UniqueConstraint(
            "id", "inquiry_id", "revision", name="uq_approvals_id_inquiry_revision"
        ),
        sa.UniqueConstraint("inquiry_id", "revision", name="uq_approvals_inquiry_revision"),
    )

    op.create_table(
        "jobs",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("inquiry_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("approval_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("action_key", sa.Text(), nullable=False),
        sa.Column("depends_on", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("status", sa.Text(), server_default=sa.text("'queued'"), nullable=False),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("payload_hash", sa.CHAR(length=64), nullable=True),
        sa.Column("attempts", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("max_attempts", sa.Integer(), server_default=sa.text("5"), nullable=False),
        sa.Column(
            "run_after",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("lease_token", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("leased_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("provider_reference", sa.Text(), nullable=True),
        sa.Column("outcome", sa.Text(), nullable=True),
        sa.Column("last_error_code", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("revision > 0", name="ck_jobs_revision_positive"),
        sa.CheckConstraint(
            "kind IN ('qualify','crm_sync','email_send')",
            name="ck_jobs_kind_valid",
        ),
        sa.CheckConstraint(
            "status IN ('queued','leased','sending','retry_wait',"
            "'succeeded','dead','unknown','cancelled')",
            name="ck_jobs_status_valid",
        ),
        sa.CheckConstraint("attempts >= 0", name="ck_jobs_attempts_nonnegative"),
        sa.CheckConstraint("max_attempts > 0", name="ck_jobs_max_attempts_positive"),
        sa.CheckConstraint("attempts <= max_attempts", name="ck_jobs_attempts_within_max"),
        sa.CheckConstraint(
            "(kind = 'qualify' AND approval_id IS NULL) OR "
            "(kind IN ('crm_sync','email_send') AND approval_id IS NOT NULL "
            "AND payload_hash IS NOT NULL)",
            name="ck_jobs_approval_required_for_external",
        ),
        sa.CheckConstraint(
            "kind <> 'email_send' OR depends_on IS NOT NULL",
            name="ck_jobs_email_depends_on_crm",
        ),
        sa.CheckConstraint(
            "depends_on IS NULL OR depends_on <> id",
            name="ck_jobs_no_self_dependency",
        ),
        sa.CheckConstraint(
            "status NOT IN ('leased','sending') OR "
            "(lease_token IS NOT NULL AND leased_until IS NOT NULL)",
            name="ck_jobs_lease_fields_when_active",
        ),
        sa.ForeignKeyConstraint(
            ["approval_id", "inquiry_id", "revision"],
            ["approvals.id", "approvals.inquiry_id", "approvals.revision"],
            name="fk_jobs_approval_revision",
        ),
        sa.ForeignKeyConstraint(["depends_on"], ["jobs.id"], name="fk_jobs_depends_on_jobs"),
        sa.ForeignKeyConstraint(
            ["inquiry_id"], ["inquiries.id"], name="fk_jobs_inquiry_id_inquiries"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_jobs"),
        sa.UniqueConstraint("action_key", name="uq_jobs_action_key"),
    )
    op.create_index(
        "jobs_due_idx",
        "jobs",
        ["kind", "run_after"],
        unique=False,
        postgresql_where=sa.text("status IN ('queued','retry_wait')"),
    )
    op.create_index(
        "jobs_lease_idx",
        "jobs",
        ["leased_until"],
        unique=False,
        postgresql_where=sa.text("status IN ('leased','sending')"),
    )

    op.create_table(
        "audit_events",
        sa.Column(
            "id",
            sa.BigInteger(),
            sa.Identity(always=True, start=1, increment=1),
            nullable=False,
        ),
        sa.Column("inquiry_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("job_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("actor_type", sa.Text(), nullable=False),
        sa.Column("actor_id", sa.Text(), nullable=True),
        sa.Column("event_type", sa.Text(), nullable=False),
        sa.Column("correlation_id", sa.Text(), nullable=False),
        sa.Column(
            "metadata",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "actor_type IN ('system','reviewer','admin','source')",
            name="ck_audit_events_actor_type_valid",
        ),
        sa.ForeignKeyConstraint(
            ["inquiry_id"], ["inquiries.id"], name="fk_audit_events_inquiry_id_inquiries"
        ),
        sa.ForeignKeyConstraint(["job_id"], ["jobs.id"], name="fk_audit_events_job_id_jobs"),
        sa.PrimaryKeyConstraint("id", name="pk_audit_events"),
    )
    op.create_index("audit_inquiry_idx", "audit_events", ["inquiry_id", "created_at"], unique=False)
    op.create_index("audit_retention_idx", "audit_events", ["created_at"], unique=False)


def downgrade() -> None:
    op.drop_index("audit_retention_idx", table_name="audit_events")
    op.drop_index("audit_inquiry_idx", table_name="audit_events")
    op.drop_table("audit_events")

    op.drop_index("jobs_lease_idx", table_name="jobs")
    op.drop_index("jobs_due_idx", table_name="jobs")
    op.drop_table("jobs")

    op.drop_table("approvals")
    op.drop_table("assessments")

    op.drop_index("inquiries_contact_idx", table_name="inquiries")
    op.drop_index("inquiries_queue_idx", table_name="inquiries")
    op.drop_table("inquiries")

    op.drop_table("contacts")
    op.drop_table("reviewers")
    op.drop_table("icp_versions")
