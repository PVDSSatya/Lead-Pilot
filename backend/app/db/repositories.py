"""Database repository utilities (expanded across Phases 2-8)."""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from app.db.models import AuditEvent


def record_audit_event(
    session: Session,
    *,
    actor_type: str,
    actor_id: str | None,
    event_type: str,
    correlation_id: str,
    inquiry_id: Any | None = None,
    job_id: Any | None = None,
    metadata: dict[str, Any] | None = None,
) -> AuditEvent:
    """Append a structured audit event within the caller's active DB transaction."""
    event = AuditEvent(
        inquiry_id=inquiry_id,
        job_id=job_id,
        actor_type=actor_type,
        actor_id=actor_id,
        event_type=event_type,
        correlation_id=correlation_id,
        event_metadata=metadata or {},
    )
    session.add(event)
    return event
