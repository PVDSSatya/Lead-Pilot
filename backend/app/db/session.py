"""SQLAlchemy engine creation, session management, and DB health probes."""

from __future__ import annotations

from collections.abc import Generator
from functools import lru_cache

from fastapi import Depends
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings, get_settings

_ENGINE_CACHE: dict[str, Engine] = {}


def _get_engine_for_url(database_url: str) -> Engine:
    engine = _ENGINE_CACHE.get(database_url)
    if engine is None:
        engine = create_engine(
            database_url,
            pool_pre_ping=True,
            pool_size=5,
            max_overflow=10,
            pool_timeout=10,
            connect_args={"connect_timeout": 5},
            future=True,
        )
        _ENGINE_CACHE[database_url] = engine
    return engine


def get_engine() -> Engine:
    """Return a cached bounded PostgreSQL SQLAlchemy engine for default settings."""
    return _get_engine_for_url(get_settings().sqlalchemy_database_url())


@lru_cache(maxsize=4)
def get_session_factory(database_url: str | None = None) -> sessionmaker[Session]:
    """Return cached sessionmaker bound to the specified or configured PostgreSQL URL."""
    resolved_url = database_url or get_settings().sqlalchemy_database_url()
    return sessionmaker(
        bind=_get_engine_for_url(resolved_url),
        autoflush=False,
        autocommit=False,
        expire_on_commit=False,
    )


def get_db(settings: Settings = Depends(get_settings)) -> Generator[Session, None, None]:
    """Yield a transactional database session and ensure closure."""
    session = get_session_factory(settings.sqlalchemy_database_url())()
    try:
        yield session
    finally:
        session.close()


def check_database_readiness(session: Session) -> bool:
    """Verify PostgreSQL connectivity with a minimal bounded read probe."""
    try:
        result = session.execute(text("SELECT 1")).scalar_one()
        return int(result) == 1
    except SQLAlchemyError:
        return False


def reset_db_caches() -> None:
    """Dispose cached engines and clear session factories (primarily for tests)."""
    get_session_factory.cache_clear()
    for engine in list(_ENGINE_CACHE.values()):
        engine.dispose()
    _ENGINE_CACHE.clear()
