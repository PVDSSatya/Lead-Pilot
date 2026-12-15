"""Integration tests verifying Alembic migrations and PostgreSQL schema parity."""

from __future__ import annotations

import pytest
from alembic.config import Config
from sqlalchemy import inspect

from alembic import command
from app.config import get_settings
from app.db.session import get_engine
from tests.conftest import BACKEND_ROOT

pytestmark = pytest.mark.integration

_EXPECTED_TABLES = {
    "icp_versions",
    "reviewers",
    "contacts",
    "inquiries",
    "assessments",
    "approvals",
    "jobs",
    "audit_events",
    "alembic_version",
}


def test_expected_tables_and_indexes_exist_in_postgres() -> None:
    engine = get_engine()
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    assert _EXPECTED_TABLES.issubset(tables)

    inquiry_indexes = {idx["name"] for idx in inspector.get_indexes("inquiries")}
    assert {"inquiries_queue_idx", "inquiries_contact_idx"}.issubset(inquiry_indexes)

    job_indexes = {idx["name"] for idx in inspector.get_indexes("jobs")}
    assert {"jobs_due_idx", "jobs_lease_idx"}.issubset(job_indexes)

    audit_indexes = {idx["name"] for idx in inspector.get_indexes("audit_events")}
    assert {"audit_inquiry_idx", "audit_retention_idx"}.issubset(audit_indexes)


def test_alembic_schema_matches_orm_models_without_drift() -> None:
    settings = get_settings()
    alembic_cfg = Config(str(BACKEND_ROOT / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    alembic_cfg.set_main_option("sqlalchemy.url", settings.sqlalchemy_database_url())

    # Raises CommandError if ORM metadata differs from migrated PostgreSQL schema.
    command.check(alembic_cfg)
