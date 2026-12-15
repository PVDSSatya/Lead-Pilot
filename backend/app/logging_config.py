"""Structured JSON logging with correlation ID propagation and secret/PII redaction."""

from __future__ import annotations

import json
import logging
import re
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

request_id_ctx: ContextVar[str] = ContextVar("request_id", default="-")

_SENSITIVE_KEY_TOKENS = (
    "password",
    "secret",
    "token",
    "authorization",
    "cookie",
    "api_key",
    "dsn",
    "database_url",
    "email",
    "raw_payload",
    "prompt",
    "body",
    "message_text",
)

_BEARER_PATTERN = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-+/=]+", re.IGNORECASE)
_DSN_CREDENTIAL_PATTERN = re.compile(r"(postgresql(?:\+psycopg)?://[^:\s]+:)[^@\s]+(@)")


def _redact_string(value: str) -> str:
    scrubbed = _BEARER_PATTERN.sub(r"\1[REDACTED]", value)
    return _DSN_CREDENTIAL_PATTERN.sub(r"\1[REDACTED]\2", scrubbed)


def redact_value(key: str, value: Any) -> Any:
    """Redact values whose key suggests credentials or raw PII."""
    lowered = key.lower()
    if any(token in lowered for token in _SENSITIVE_KEY_TOKENS):
        return "[REDACTED]"
    if isinstance(value, dict):
        return {k: redact_value(str(k), v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_value(key, item) for item in value]
    if isinstance(value, str):
        return _redact_string(value)
    return value


class JsonRedactingFormatter(logging.Formatter):
    """Emit structured single-line JSON logs with redacted secrets and correlation ID."""

    _RESERVED = frozenset(
        {
            "args",
            "asctime",
            "created",
            "exc_info",
            "exc_text",
            "filename",
            "funcName",
            "levelname",
            "levelno",
            "lineno",
            "module",
            "msecs",
            "message",
            "msg",
            "name",
            "pathname",
            "process",
            "processName",
            "relativeCreated",
            "stack_info",
            "thread",
            "threadName",
            "taskName",
        }
    )

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "request_id": request_id_ctx.get(),
            "message": _redact_string(record.getMessage()),
        }
        for key, value in record.__dict__.items():
            if key not in self._RESERVED and not key.startswith("_"):
                payload[key] = redact_value(key, value)
        if record.exc_info:
            exc_cls = record.exc_info[0]
            payload["exception_type"] = exc_cls.__name__ if exc_cls else "Error"
        return json.dumps(payload, ensure_ascii=False)


def configure_logging(level: str = "INFO") -> None:
    """Configure root and uvicorn loggers to emit structured redacted JSON."""
    handler = logging.StreamHandler()
    handler.setFormatter(JsonRedactingFormatter())

    root_logger = logging.getLogger()
    root_logger.handlers.clear()
    root_logger.addHandler(handler)
    root_logger.setLevel(level)

    for logger_name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        target = logging.getLogger(logger_name)
        target.handlers.clear()
        target.addHandler(handler)
        target.propagate = False
        target.setLevel(level)
