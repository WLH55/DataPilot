"""SQLAlchemy 2.0 Core + psycopg3 sync/async engine helpers and pool lifecycle."""

from __future__ import annotations

import asyncio
import sys
from types import TracebackType

from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.ext.asyncio import create_async_engine as _sa_create_async_engine

from datapilot.db.config import DatabaseSettings


def ensure_compatible_event_loop_policy() -> None:
    """Configure WindowsSelectorEventLoopPolicy on Windows so psycopg3 async works."""
    if sys.platform == "win32":
        policy = asyncio.get_event_loop_policy()
        if not isinstance(policy, asyncio.WindowsSelectorEventLoopPolicy):
            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


def _connect_args(settings: DatabaseSettings) -> dict[str, str]:
    return {"options": f"-c statement_timeout={settings.statement_timeout_ms}"}


def create_sync_engine(settings: DatabaseSettings | None = None) -> Engine:
    """Create a synchronous SQLAlchemy 2.0 Core engine backed by psycopg3."""
    cfg = settings or DatabaseSettings()
    return create_engine(
        cfg.database_url,
        pool_size=cfg.pool_size,
        max_overflow=cfg.max_overflow,
        pool_timeout=cfg.pool_timeout,
        pool_pre_ping=True,
        connect_args=_connect_args(cfg),
    )


def create_async_engine(settings: DatabaseSettings | None = None) -> AsyncEngine:
    """Create an async SQLAlchemy 2.0 Core engine backed by psycopg3."""
    ensure_compatible_event_loop_policy()
    cfg = settings or DatabaseSettings()
    return _sa_create_async_engine(
        cfg.database_url,
        pool_size=cfg.pool_size,
        max_overflow=cfg.max_overflow,
        pool_timeout=cfg.pool_timeout,
        pool_pre_ping=True,
        connect_args=_connect_args(cfg),
    )


class DatabasePool:
    """Async SQLAlchemy Core engine lifecycle wrapper with health check and clean disposal."""

    def __init__(
        self,
        settings: DatabaseSettings | None = None,
        *,
        engine: AsyncEngine | None = None,
    ) -> None:
        self._settings = settings or DatabaseSettings()
        self._engine = engine if engine is not None else create_async_engine(self._settings)

    @property
    def settings(self) -> DatabaseSettings:
        return self._settings

    @property
    def engine(self) -> AsyncEngine:
        return self._engine

    async def ping(self) -> bool:
        """Verify PostgreSQL connectivity via a lightweight SELECT 1 probe."""
        try:
            async with self._engine.connect() as conn:
                result = await conn.execute(text("SELECT 1"))
                return result.scalar() == 1
        except (SQLAlchemyError, OSError):
            return False

    async def dispose(self) -> None:
        """Close all pooled connections cleanly."""
        await self._engine.dispose()

    async def __aenter__(self) -> DatabasePool:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.dispose()

    def __repr__(self) -> str:
        return f"DatabasePool(database_url={self._settings.redacted_url()!r})"

    __str__ = __repr__
