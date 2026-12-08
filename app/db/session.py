"""
app/db/session.py
-----------------
Async database engine, session factory, and FastAPI dependency for the
Agentic Software Development Workflow.

This module is the **only** place in the application that knows how to open a
database connection. Every other module that needs database access receives a
session through FastAPI's dependency injection system (get_db) or by calling
the session factory directly in background tasks.

Architecture decisions
----------------------

1. Why async?
   FastAPI is built on asyncio (via Starlette). Every HTTP request handler is
   a coroutine. If we used a *synchronous* SQLAlchemy session inside an async
   handler, the DB query would block the entire event loop — no other requests
   could be served while that query runs. The async engine + AsyncSession
   combination lets SQLAlchemy hand control back to asyncio during I/O, so the
   event loop stays free.

2. Why a module-level engine + factory (not per-request)?
   Creating an engine is expensive: it establishes a connection pool, reads
   config, etc. The engine is created *once* at module import time and reused
   across the lifetime of the process. The session factory (async_sessionmaker)
   is a lightweight factory object; creating it once is also the right pattern.

3. Why yield in get_db?
   FastAPI's dependency injection treats `yield` as a split between setup and
   teardown. The code before `yield` runs before the route handler; the code
   after `yield` (in the finally block) always runs after the handler returns,
   even if it raised an exception. This guarantees the session is always closed.

4. Why enable SQLite foreign keys explicitly?
   SQLite disables foreign key constraints by default (PRAGMA foreign_keys=0)
   for backward compatibility. Without enabling it, inserting a Plan row that
   references a non-existent Job would succeed silently, allowing orphaned data.
   We enable it on every new connection via an event listener so the behaviour
   matches what PostgreSQL would give us in production.

5. Why is_sqlite check?
   The FK pragma is SQLite-specific. If the application is ever pointed at
   PostgreSQL (by changing DATABASE_URL), the event listener must not run —
   executing a SQLite PRAGMA against PostgreSQL raises an error. The check
   makes the codebase safe to migrate.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import get_settings
from app.db.models import Base

logger = logging.getLogger(__name__)


# =============================================================================
# Engine
# =============================================================================


def mask_database_url(url: str) -> str:
    """Mask any password/credentials in a database URL before logging or diagnostics."""
    if not url or url.startswith("sqlite"):
        return url.split("///")[0] if "///" in url else url
    try:
        parsed = urlsplit(url)
        if parsed.password is not None:
            user = parsed.username or ""
            host_part = parsed.hostname or ""
            if parsed.port is not None:
                host_part = f"{host_part}:{parsed.port}"
            netloc = f"{user}:***@{host_part}" if user else f"***@{host_part}"
            return urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))
        return url
    except Exception:
        return "<redacted-db-url>"


def _build_engine(database_url: str | None = None) -> AsyncEngine:
    """
    Create and configure an async SQLAlchemy engine for SQLite or PostgreSQL.
    """
    settings = get_settings()
    url = database_url or settings.database_url
    is_debug = settings.is_debug

    engine_kwargs: dict[str, Any] = {
        "echo": is_debug,
        "pool_pre_ping": True,
    }

    if url.startswith("sqlite"):
        engine_kwargs["connect_args"] = {"check_same_thread": False}
    elif url.startswith("postgresql+asyncpg://"):
        engine_kwargs["pool_size"] = settings.db_pool_size
        engine_kwargs["max_overflow"] = settings.db_max_overflow
        engine_kwargs["pool_timeout"] = settings.db_pool_timeout_seconds
        engine_kwargs["connect_args"] = {"timeout": settings.db_connect_timeout_seconds}

    engine = create_async_engine(url, **engine_kwargs)

    if url.startswith("sqlite"):

        @event.listens_for(engine.sync_engine, "connect")
        def _enable_sqlite_foreign_keys(dbapi_connection: Any, _connection_record: Any) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()
            logger.debug("SQLite PRAGMA foreign_keys=ON applied to new connection")

    logger.info("Database engine created: %s", mask_database_url(url))
    return engine


# Module-level engine — created once when this module is first imported.
# Tests that need a different database URL must create their own engine using
# _build_engine(url) and not rely on this module-level instance.
engine: AsyncEngine = _build_engine()


# =============================================================================
# Session factory
# =============================================================================

# async_sessionmaker is the SQLAlchemy 2.x replacement for the older
# sessionmaker + AsyncSession combination. It is a factory object that
# produces AsyncSession instances pre-configured with our engine.
#
# expire_on_commit=False
#   After commit(), SQLAlchemy normally marks every attribute on every ORM
#   object as "expired", meaning the next access triggers a fresh SELECT.
#   In an async context this is dangerous: if a route handler accesses an
#   expired attribute after committing, SQLAlchemy tries to issue an implicit
#   lazy SELECT — which does not work in async mode and raises an error.
#   Setting expire_on_commit=False keeps attribute values in memory after
#   commit, so callers can safely read them without an open session.
AsyncSessionLocal: async_sessionmaker[AsyncSession] = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


# =============================================================================
# Database initialisation
# =============================================================================


async def init_db() -> None:
    """
    Initialize database schema in development/testing, or validate connectivity
    in production (where Alembic migrations manage the schema).
    """
    settings = get_settings()
    should_create = (
        settings.auto_create_tables
        if settings.auto_create_tables is not None
        else settings.environment != "production"
    )
    if should_create:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        logger.info("Database tables verified / created")
    else:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        logger.info("Production database connectivity verified (Alembic-managed schema)")


async def check_db_health(db_engine: AsyncEngine | None = None) -> bool:
    """Execute a lightweight connectivity check against the database."""
    target_engine = db_engine or engine
    try:
        async with target_engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        return True
    except Exception as exc:
        logger.warning("Database health check failed: %s", exc)
        return False


async def dispose_db() -> None:
    """
    Close and dispose of the module-level database engine.

    Called during application shutdown (registered in the FastAPI
    lifespan context manager in app/main.py) to gracefully terminate
    all pooled connections and release resources.
    """
    await engine.dispose()
    logger.info("Database engine disposed")


# =============================================================================
# FastAPI dependency
# =============================================================================


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """
    FastAPI dependency that yields one AsyncSession per HTTP request.

    Usage in a route handler
    ------------------------
        from fastapi import Depends
        from sqlalchemy.ext.asyncio import AsyncSession
        from app.db.session import get_db

        @router.get("/jobs/{job_id}")
        async def get_job(job_id: int, db: AsyncSession = Depends(get_db)):
            result = await db.get(Job, job_id)
            ...

    Lifecycle
    ---------
    1. FastAPI calls get_db() before invoking the route handler.
    2. A new AsyncSession is created from AsyncSessionLocal.
    3. The session is yielded into the route handler as `db`.
    4. Upon context exit, AsyncSession.__aexit__ automatically closes
       the session, releasing its connection back to the pool.

    Why not commit inside get_db?
    The service layer is responsible for committing transactions at the
    appropriate business logic boundary. get_db() only manages the session
    lifecycle (open / close), not the transaction boundary (commit / rollback).
    This keeps session management and business logic cleanly separated.

    Error handling
    --------------
    If the route handler raises an exception, FastAPI propagates it after
    __aexit__ runs. The session is closed (and any uncommitted transaction
    is implicitly rolled back by SQLAlchemy) before the exception reaches
    FastAPI's error handler.
    """
    async with AsyncSessionLocal() as session:
        yield session
