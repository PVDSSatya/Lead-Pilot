"""Lead intake API router."""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, Request, status
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.auth import require_source_token
from app.config import Settings, get_settings
from app.db.session import get_db
from app.domain.errors import BadRequestError, DomainValidationError, PayloadTooLargeError
from app.domain.models import IntakeResponse
from app.domain.validation import IntakeRequest, classify_validation_error
from app.logging_config import request_id_ctx
from app.services.intake import process_intake, record_rejected_intake_audit

router = APIRouter(prefix="/v1", tags=["intake"])


async def _read_bounded_body(request: Request, max_bytes: int) -> bytes:
    """Read request stream up to max_bytes without buffering unbounded payloads."""
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > max_bytes:
            raise PayloadTooLargeError("Request body exceeds allowed size limit.")
        chunks.append(chunk)
    return b"".join(chunks)


@router.post(
    "/intake",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=IntakeResponse,
    dependencies=[Depends(require_source_token)],
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": IntakeRequest.model_json_schema(),
                }
            },
        }
    },
)
async def ingest_lead(
    request: Request,
    settings: Settings = Depends(get_settings),
    db: Session = Depends(get_db),
) -> IntakeResponse:
    """Validate, deduplicate, and durably persist an inbound lead inquiry."""
    req_id = request_id_ctx.get()
    raw_bytes = await _read_bounded_body(request, settings.max_intake_body_bytes)

    try:
        decoded = raw_bytes.decode("utf-8")
        raw_obj: Any = json.loads(decoded)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        record_rejected_intake_audit(
            db,
            error_code="MALFORMED_JSON",
            invalid_fields=["body"],
            request_id=req_id,
        )
        raise BadRequestError("Malformed JSON request body.", code="MALFORMED_JSON") from exc

    if not isinstance(raw_obj, dict):
        record_rejected_intake_audit(
            db,
            error_code="VALIDATION_ERROR",
            invalid_fields=["body"],
            request_id=req_id,
        )
        raise DomainValidationError(
            "Request body must be a JSON object.",
            code="VALIDATION_ERROR",
        )

    try:
        intake = IntakeRequest.model_validate(raw_obj)
    except ValidationError as exc:
        error_code, message, fields = classify_validation_error(exc.errors())
        record_rejected_intake_audit(
            db,
            error_code=error_code,
            invalid_fields=fields,
            request_id=req_id,
        )
        raise DomainValidationError(message, code=error_code) from exc

    result = process_intake(db, settings=settings, intake=intake, request_id=req_id)
    return IntakeResponse(
        inquiry_id=result.inquiry_id,
        status=result.status,
        duplicate_event=result.duplicate_event,
        request_id=req_id,
    )
