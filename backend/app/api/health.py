"""Health and readiness probe endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.db.session import check_database_readiness, get_db
from app.domain.errors import ServiceUnavailableError
from app.domain.models import DryRunFlags, HealthResponse, ReadinessResponse
from app.logging_config import request_id_ctx

router = APIRouter(tags=["health"])


@router.get("/healthz", response_model=HealthResponse)
def healthz(settings: Settings = Depends(get_settings)) -> HealthResponse:
    """Process liveness check without database dependency or secret disclosure."""
    return HealthResponse(
        status="ok",
        service="leadpilot-api",
        env=settings.app_env,
        dry_run=DryRunFlags(
            crm=settings.crm_dry_run,
            email=settings.email_dry_run,
            llm=settings.llm_dry_run,
        ),
        external_actions_paused=settings.external_actions_paused,
        request_id=request_id_ctx.get(),
    )


@router.get("/readyz", response_model=ReadinessResponse)
def readyz(db: Session = Depends(get_db)) -> ReadinessResponse:
    """Database connectivity readiness check returning 503 if PostgreSQL is unreachable."""
    if not check_database_readiness(db):
        raise ServiceUnavailableError(
            "Database is unavailable.",
            code="DATABASE_UNAVAILABLE",
        )
    return ReadinessResponse(
        status="ready",
        database="ok",
        request_id=request_id_ctx.get(),
    )
