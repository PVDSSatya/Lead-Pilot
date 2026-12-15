"""Shared pytest configuration and database fixtures."""

from __future__ import annotations

import os
from collections.abc import Generator
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

# Provide safe isolated defaults before importing app modules during unit tests.
os.environ.setdefault("APP_ENV", "test")
os.environ.setdefault("APP_BASE_URL", "http://localhost:8000")
os.environ.setdefault(
    "DATABASE_URL",
    "postgresql+psycopg://leadpilot:test_only_local_db_pw@localhost:5432/leadpilot",
)
os.environ.setdefault("N8N_SERVICE_TOKEN", "test_only_n8n_service_token_0123456789abcdef")
os.environ.setdefault("SESSION_SECRET", "test_only_session_secret_0123456789abcdef")
os.environ.setdefault("INTAKE_SOURCE_TOKEN", "test_only_intake_source_token_0123456789abcdef")
os.environ.setdefault("CRM_DRY_RUN", "true")
os.environ.setdefault("EMAIL_DRY_RUN", "true")
os.environ.setdefault("LLM_DRY_RUN", "true")
os.environ.setdefault("EXTERNAL_ACTIONS_PAUSED", "false")

from app.config import get_settings
from app.db.session import get_engine, get_session_factory, reset_db_caches

BACKEND_ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = (
    BACKEND_ROOT / "config"
    if (BACKEND_ROOT / "config").is_dir()
    else BACKEND_ROOT.parent / "config"
)


@pytest.fixture(autouse=True)
def _clear_settings_cache() -> Generator[None, None, None]:
    get_settings.cache_clear()
    reset_db_caches()
    yield
    get_settings.cache_clear()
    reset_db_caches()


@pytest.fixture()
def db_session() -> Generator[Session, None, None]:
    """Yield a PostgreSQL session wrapped in a transaction that rolls back after the test."""
    engine = get_engine()
    connection = engine.connect()
    transaction = connection.begin()
    session_factory = get_session_factory()
    session = session_factory(bind=connection)
    try:
        session.execute(text("SELECT 1"))
        yield session
    finally:
        session.close()
        if transaction.is_active:
            transaction.rollback()
        connection.close()
