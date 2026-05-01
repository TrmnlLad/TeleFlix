"""Profiles persistence engine + session factory (Bigplans4 §4.3).

Async SQLAlchemy 2.0 over an aiosqlite driver. WAL journal + NORMAL
synchronous via per-connection PRAGMAs (event hook). NullPool is the
default for ``sqlite+aiosqlite``; right for our household-scale
concurrency (3-5 simultaneous requests max).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from fastapi import Depends
from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.config import get_settings

_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def db_path() -> Path:
    settings = get_settings()
    if settings.profiles_db_path:
        return Path(settings.profiles_db_path)
    backend_root = Path(__file__).resolve().parents[2]
    return backend_root / ".cache" / "teleflix-profiles.sqlite"


async def init_engine() -> None:
    """Called from main.py lifespan startup. Idempotent."""
    global _engine, _session_factory
    if _engine is not None:
        return
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    _engine = create_async_engine(
        f"sqlite+aiosqlite:///{path}",
        echo=False,
        future=True,
    )
    _session_factory = async_sessionmaker(_engine, expire_on_commit=False)


async def shutdown_engine() -> None:
    """Called from main.py lifespan finally. Idempotent."""
    global _engine, _session_factory
    if _engine is None:
        return
    await _engine.dispose()
    _engine = None
    _session_factory = None


def session_factory() -> async_sessionmaker[AsyncSession]:
    """Accessor for the lifespan startup hook (auto_import / reconcile /
    cache hydrate). Raises if the engine isn't initialized yet — caller
    should have called ``init_engine`` first.
    """
    if _session_factory is None:
        raise RuntimeError("profiles engine not initialized")
    return _session_factory


async def get_db() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency. Yields a session per request, commits on
    successful exit, rolls back on exception. Service-layer functions
    DO NOT call session.commit() themselves — the transaction boundary
    lives in this dependency.
    """
    factory = session_factory()
    async with factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


SessionDep = Depends(get_db)


@event.listens_for(Engine, "connect")
def _set_sqlite_pragmas(dbapi_conn: Any, _connection_record: Any) -> None:
    """Per-connection PRAGMAs. Matches the EPG store's writer config —
    WAL gives concurrent reads while writes are in flight, NORMAL is the
    SQLite default for a single-process WAL setup. The first connection
    setting WAL wins for the whole DB; this hook ensures every fresh
    connection inherits the right journal mode regardless of init
    ordering.
    """
    cursor = dbapi_conn.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA synchronous=NORMAL")
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()
