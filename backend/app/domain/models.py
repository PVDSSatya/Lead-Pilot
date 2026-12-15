"""Domain value objects, canonical hashing, and shared API schemas."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.domain.states import ApprovalDecision, JobKind, ReviewerRole


def canonical_json_dumps(payload: Any) -> str:
    """Serialize payload deterministically (sorted keys, fixed separators, UTF-8)."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_canonical(payload: Any) -> str:
    """Compute lowercase 64-char SHA-256 hex digest over canonical JSON."""
    encoded = canonical_json_dumps(payload).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class ErrorDetail(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str
    message: str


class ErrorResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    error: ErrorDetail
    request_id: str


class DryRunFlags(BaseModel):
    model_config = ConfigDict(extra="forbid")

    crm: bool
    email: bool
    llm: bool


class HealthResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: str
    service: str
    env: str
    dry_run: DryRunFlags
    external_actions_paused: bool
    request_id: str


class ReadinessResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: str
    database: str
    request_id: str


class IntakeResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    inquiry_id: uuid.UUID
    status: str
    duplicate_event: bool
    request_id: str


class ClaimJobsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    types: list[JobKind] = Field(min_length=1, max_length=3)
    limit: int = Field(default=5, ge=1, le=20)


class ClaimedJobItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID
    inquiry_id: uuid.UUID
    revision: int
    kind: str
    action_key: str
    attempts: int
    max_attempts: int
    lease_token: uuid.UUID
    leased_until: datetime


class ClaimJobsResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    jobs: list[ClaimedJobItem]
    request_id: str


class RunJobRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    lease_token: uuid.UUID


class RunJobResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    job_id: uuid.UUID
    inquiry_id: uuid.UUID
    job_status: str
    inquiry_status: str
    outcome: str
    score: int | None
    tier: str | None
    request_id: str


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=256)


class ReviewerSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID
    email: str
    role: ReviewerRole


class LoginResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reviewer: ReviewerSummary
    csrf_token: str
    request_id: str


class InquiryQueueItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    inquiry_id: uuid.UUID
    source: str
    source_event_id: str
    company: str | None
    contact_email: str | None
    tier: str | None
    score: int | None
    flags: list[str]
    status: str
    revision: int
    received_at: datetime
    review_ready_at: datetime | None
    edited_by_email: str | None


class InquiryListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[InquiryQueueItem]
    total: int
    limit: int
    offset: int
    request_id: str


class ProposalEvidenceInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fact: str = Field(min_length=1, max_length=64)
    field: str = Field(min_length=1, max_length=64)
    excerpt: str = Field(min_length=1, max_length=300)


class ProposalDraftInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    subject: str = Field(min_length=1, max_length=120)
    body: str = Field(min_length=1, max_length=2000)


class ProposalEditRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=1)
    facts: dict[str, str]
    evidence: list[ProposalEvidenceInput] = Field(default_factory=list, max_length=10)
    crm_payload: dict[str, Any] = Field(default_factory=dict)
    email_draft: ProposalDraftInput | None = None
    edit_reason: str = Field(min_length=1, max_length=500)


class DecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=1)
    decision: ApprovalDecision
    approve_crm: bool = False
    approve_email: bool = False
    reason: str = Field(min_length=1, max_length=500)


class DecisionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approval_id: uuid.UUID
    inquiry_id: uuid.UUID
    revision: int
    decision: str
    inquiry_status: str
    approve_crm: bool
    approve_email: bool
    snapshot_hash: str | None
    expires_at: datetime
    queued_job_ids: list[uuid.UUID]
    request_id: str


class ReconcileJobRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["confirm_succeeded", "confirm_failed", "retry_now", "reopen_review"]
    reason: str = Field(min_length=1, max_length=500)
    provider_reference: str | None = Field(default=None, max_length=255)
    hubspot_id: str | None = Field(default=None, max_length=128)


class ReconcileJobResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    job_id: uuid.UUID
    inquiry_id: uuid.UUID
    job_status: str
    inquiry_status: str
    inquiry_revision: int
    action_key: str
    outcome: str
    request_id: str


class SuppressContactRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=500)


class SuppressContactResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    contact_id: uuid.UUID
    suppressed: bool
    communication_permission: str
    cancelled_job_ids: list[uuid.UUID]
    request_id: str


class MaintenanceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_retention: bool = False
    include_digest: bool = False


class MaintenanceResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expired_approvals: int
    recovered_leases: int
    unknown_jobs_count: int
    stale_due_jobs_count: int
    purged_raw_inquiries: int
    purged_audit_events: int
    alerts: list[str]
    counts_summary: dict[str, int]
    request_id: str


class WorkflowAlertRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workflow_id: str = Field(min_length=1, max_length=128)
    execution_id: str | None = Field(default=None, max_length=128)
    error_category: str = Field(min_length=1, max_length=128)
    job_id: uuid.UUID | None = None
    inquiry_id: uuid.UUID | None = None
    timestamp: str | None = Field(default=None, max_length=64)


class WorkflowAlertResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    recorded: bool
    alert_id: int
    request_id: str


class EraseContactRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=500)


class EraseContactResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    contact_id: uuid.UUID
    erased_at: datetime
    suppressed: bool
    cancelled_job_ids: list[uuid.UUID]
    inquiries_minimized: int
    external_cleanup_required: bool
    notice: str
    request_id: str


class ContactExportResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    contact_id: uuid.UUID
    email_normalized: str | None
    display_name: str | None
    company: str | None
    hubspot_id: str | None
    communication_permission: str
    suppressed: bool
    erased_at: datetime | None
    created_at: datetime
    inquiries: list[dict[str, Any]]
    request_id: str


class RetentionSweepRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    raw_retention_days: int | None = Field(default=None, ge=1, le=3650)
    audit_retention_days: int | None = Field(default=None, ge=1, le=3650)


class RetentionSweepResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    purged_raw_inquiries: int
    purged_audit_events: int
    raw_cutoff_utc: datetime
    audit_cutoff_utc: datetime
    request_id: str


class ReportMetricsResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    total_submissions: int
    valid_unique_inquiries: int
    unique_contacts: int
    exact_replays: int
    invalid_rejected: int
    quarantined: int
    review_backlog: int
    approved: int
    rejected: int
    expired: int
    crm_synced: int
    completed: int
    failed: int
    tiers: dict[str, int]
    statuses: dict[str, int]
    crm_outcomes: dict[str, int]
    email_outcomes: dict[str, int]
    oldest_due_job_age_seconds: float | None
    unknown_jobs_count: int
    dead_jobs_count: int
    intake_to_review_ready_p95_seconds: float | None
    elapsed_review_wait_median_seconds: float | None
    alerts: list[str]
    request_id: str
