"""Domain enumerations matching PostgreSQL CHECK constraints."""

from __future__ import annotations

from enum import StrEnum


class ReviewerRole(StrEnum):
    REVIEWER = "reviewer"
    ADMIN = "admin"


class CommunicationPermission(StrEnum):
    ALLOWED = "allowed"
    DENIED = "denied"
    UNKNOWN = "unknown"


class InquiryStatus(StrEnum):
    RECEIVED = "received"
    INVALID = "invalid"
    QUARANTINED = "quarantined"
    QUEUED = "queued"
    PROCESSING = "processing"
    NEEDS_REVIEW = "needs_review"
    PENDING_REVIEW = "pending_review"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"
    CRM_SYNCED = "crm_synced"
    COMPLETED = "completed"
    FAILED = "failed"


class LeadTier(StrEnum):
    HOT = "hot"
    WARM = "warm"
    COLD = "cold"


class ApprovalDecision(StrEnum):
    APPROVE = "approve"
    REJECT = "reject"


class JobKind(StrEnum):
    QUALIFY = "qualify"
    CRM_SYNC = "crm_sync"
    EMAIL_SEND = "email_send"


class JobStatus(StrEnum):
    QUEUED = "queued"
    LEASED = "leased"
    SENDING = "sending"
    RETRY_WAIT = "retry_wait"
    SUCCEEDED = "succeeded"
    DEAD = "dead"
    UNKNOWN = "unknown"
    CANCELLED = "cancelled"


class ActorType(StrEnum):
    SYSTEM = "system"
    REVIEWER = "reviewer"
    ADMIN = "admin"
    SOURCE = "source"
