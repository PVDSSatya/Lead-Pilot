"""FastAPI application factory, security middleware, and exception handlers."""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import SQLAlchemyError
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.api import admin, health, intake, jobs, reports, review, ui
from app.config import Settings, get_settings
from app.db.session import reset_db_caches
from app.domain.errors import AppError
from app.domain.models import ErrorDetail, ErrorResponse
from app.logging_config import configure_logging, request_id_ctx

logger = logging.getLogger(__name__)

_REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_STATIC_DIR = Path(__file__).resolve().parent / "static"


def _resolve_request_id(request: Request) -> str:
    candidate = request.headers.get("X-Request-ID", "").strip()
    if candidate and _REQUEST_ID_PATTERN.fullmatch(candidate):
        return candidate
    return str(uuid.uuid4())


def _error_json_response(
    *,
    status_code: int,
    code: str,
    message: str,
    request_id: str,
) -> JSONResponse:
    payload = ErrorResponse(
        error=ErrorDetail(code=code, message=message),
        request_id=request_id,
    ).model_dump()
    return JSONResponse(
        status_code=status_code,
        content=payload,
        headers={"X-Request-ID": request_id},
    )


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build and configure the FastAPI application instance."""
    resolved_settings = settings or get_settings()
    configure_logging(resolved_settings.log_level)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncGenerator[None, None]:
        logger.info("leadpilot_api_starting", extra={"config": resolved_settings.safe_summary()})
        yield
        logger.info("leadpilot_api_stopping")
        reset_db_caches()

    enable_docs = resolved_settings.app_env == "development"
    application = FastAPI(
        title="LeadPilot AI",
        version="0.1.0",
        docs_url="/docs" if enable_docs else None,
        redoc_url=None,
        openapi_url="/openapi.json" if enable_docs else None,
        lifespan=lifespan,
    )

    if settings is not None:
        application.dependency_overrides[get_settings] = lambda: resolved_settings

    @application.middleware("http")
    async def request_context_and_security_middleware(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        req_id = _resolve_request_id(request)
        token = request_id_ctx.set(req_id)
        try:
            max_bytes = (
                resolved_settings.max_intake_body_bytes
                if request.url.path == "/v1/intake"
                else 1_048_576
            )
            content_length = request.headers.get("content-length")
            if content_length is not None:
                try:
                    parsed_len = int(content_length)
                except ValueError:
                    return _error_json_response(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        code="INVALID_CONTENT_LENGTH",
                        message="Invalid Content-Length header.",
                        request_id=req_id,
                    )
                if parsed_len > max_bytes:
                    return _error_json_response(
                        status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                        code="PAYLOAD_TOO_LARGE",
                        message="Request body exceeds allowed size limit.",
                        request_id=req_id,
                    )

            response = await call_next(request)
            response.headers["X-Request-ID"] = req_id
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["X-Frame-Options"] = "DENY"
            response.headers["Referrer-Policy"] = "no-referrer"
            response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; style-src 'self'; form-action 'self'; "
                "frame-ancestors 'none'; base-uri 'self'"
            )
            if resolved_settings.app_env in ("staging", "production") or str(
                resolved_settings.app_base_url
            ).startswith("https://"):
                response.headers["Strict-Transport-Security"] = (
                    "max-age=31536000; includeSubDomains"
                )
            if not request.url.path.startswith("/static"):
                response.headers["Cache-Control"] = "no-store"
            return response
        finally:
            request_id_ctx.reset(token)

    @application.exception_handler(AppError)
    async def handle_app_error(_: Request, exc: AppError) -> JSONResponse:
        return _error_json_response(
            status_code=exc.status_code,
            code=exc.code,
            message=exc.message,
            request_id=request_id_ctx.get(),
        )

    @application.exception_handler(RequestValidationError)
    async def handle_validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        is_malformed_json = any(err.get("type") == "json_invalid" for err in exc.errors())
        if is_malformed_json:
            return _error_json_response(
                status_code=status.HTTP_400_BAD_REQUEST,
                code="MALFORMED_JSON",
                message="Malformed JSON request body.",
                request_id=request_id_ctx.get(),
            )
        return _error_json_response(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            code="VALIDATION_ERROR",
            message="Request validation failed.",
            request_id=request_id_ctx.get(),
        )

    @application.exception_handler(StarletteHTTPException)
    @application.exception_handler(HTTPException)
    async def handle_http_exception(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        code_map = {
            400: "BAD_REQUEST",
            401: "UNAUTHORIZED",
            403: "FORBIDDEN",
            404: "NOT_FOUND",
            405: "METHOD_NOT_ALLOWED",
            409: "CONFLICT",
            413: "PAYLOAD_TOO_LARGE",
            422: "VALIDATION_ERROR",
            429: "RATE_LIMITED",
            503: "SERVICE_UNAVAILABLE",
        }
        code = code_map.get(exc.status_code, "HTTP_ERROR")
        message = str(exc.detail) if exc.status_code < 500 else "Internal server error."
        return _error_json_response(
            status_code=exc.status_code,
            code=code,
            message=message,
            request_id=request_id_ctx.get(),
        )

    @application.exception_handler(SQLAlchemyError)
    async def handle_db_error(_: Request, exc: SQLAlchemyError) -> JSONResponse:
        logger.error("database_error", extra={"error_class": type(exc).__name__})
        return _error_json_response(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            code="DATABASE_UNAVAILABLE",
            message="Database is unavailable.",
            request_id=request_id_ctx.get(),
        )

    @application.exception_handler(Exception)
    async def handle_unexpected_error(_: Request, exc: Exception) -> JSONResponse:
        logger.exception("unhandled_application_error", extra={"error_class": type(exc).__name__})
        return _error_json_response(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            code="INTERNAL_ERROR",
            message="An internal error occurred.",
            request_id=request_id_ctx.get(),
        )

    if _STATIC_DIR.is_dir():
        application.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")

    application.include_router(health.router)
    application.include_router(intake.router)
    application.include_router(review.router)
    application.include_router(ui.router)
    application.include_router(jobs.router)
    application.include_router(jobs.v1_jobs_router)
    application.include_router(reports.router)
    application.include_router(admin.router)

    @application.get("/", tags=["health"])
    def root() -> dict[str, Any]:
        return {
            "service": "leadpilot-api",
            "status": "ok",
            "request_id": request_id_ctx.get(),
        }

    return application


_cached_app: FastAPI | None = None


def get_app() -> FastAPI:
    """Return cached default FastAPI application instance."""
    global _cached_app
    if _cached_app is None:
        _cached_app = create_app()
    return _cached_app


def __getattr__(name: str) -> Any:
    if name == "app":
        return get_app()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
