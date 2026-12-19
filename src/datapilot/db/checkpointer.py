"""PostgreSQL 17 LangGraph checkpointer bridge over psycopg3 AsyncConnectionPool."""

from __future__ import annotations

import re
from collections.abc import Callable
from types import TracebackType
from typing import Any
from urllib.parse import quote, unquote

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

from datapilot.core.errors import FailClosedError
from datapilot.db.config import REQUIRED_URL_PREFIX, DatabaseSettings
from datapilot.db.engine import ensure_compatible_event_loop_policy

_PSYCOPG_CONNINFO_PREFIX = "postgresql://"
_SAFE_SCHEME_RE = re.compile(r"^[A-Za-z0-9+.-]{1,32}$")
_FORBIDDEN_URL_CHARS = ("\r", "\n", "\x00")
_REDACTED_SECRET = "***"

type PoolFactory = Callable[..., Any]
type SaverFactory = Callable[[Any], BaseCheckpointSaver[Any]]


def _extract_scheme(raw_url: str) -> str:
    if "://" in raw_url:
        candidate = raw_url.split("://", 1)[0]
    elif ":" in raw_url:
        candidate = raw_url.split(":", 1)[0]
    else:
        return "<missing>"
    if _SAFE_SCHEME_RE.fullmatch(candidate):
        return candidate
    return "<invalid>"


def _extract_secret_tokens(database_url: str, conninfo: str) -> tuple[str, ...]:
    tokens: list[str] = []
    try:
        parsed = make_url(database_url.strip())
    except (ArgumentError, ValueError):
        parsed = None
    raw_password = parsed.password if parsed is not None else None
    if raw_password:
        for variant in (
            conninfo,
            database_url.strip(),
            raw_password,
            quote(raw_password, safe=""),
            unquote(raw_password),
        ):
            if variant and variant not in tokens:
                tokens.append(variant)
    return tuple(tokens)


def _contains_secret(exc: BaseException, secret_tokens: tuple[str, ...]) -> bool:
    if not secret_tokens:
        return False
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        haystacks = (str(current), repr(current), *(repr(arg) for arg in current.args))
        for text in haystacks:
            if any(token in text for token in secret_tokens):
                return True
        current = current.__cause__ or current.__context__
    return False


def _scrub_message(text: str, secret_tokens: tuple[str, ...], redacted_url: str) -> str:
    cleaned = text
    for token in secret_tokens:
        if token.startswith(("postgresql://", "postgresql+psycopg://")):
            cleaned = cleaned.replace(token, redacted_url)
        else:
            cleaned = cleaned.replace(token, _REDACTED_SECRET)
    return cleaned


def normalize_psycopg_conninfo(database_url: str) -> str:
    """Convert a strict ``postgresql+psycopg://`` URL to psycopg ``postgresql://`` conninfo.

    Rejects empty, malformed, control-character, out-of-range-port, or non-psycopg URLs with
    ``FailClosedError("INVALID_DATABASE_URL")`` without leaking credentials.
    """
    if any(ch in database_url for ch in _FORBIDDEN_URL_CHARS):
        raise FailClosedError(
            "INVALID_DATABASE_URL",
            "Database URL contains forbidden control characters.",
        )
    cleaned = database_url.strip()
    if not cleaned or not cleaned.startswith(REQUIRED_URL_PREFIX):
        scheme = _extract_scheme(cleaned) if cleaned else "<empty>"
        raise FailClosedError(
            "INVALID_DATABASE_URL",
            f"Database URL must start with '{REQUIRED_URL_PREFIX}' (got scheme '{scheme}').",
        )
    try:
        parsed = make_url(cleaned)
    except (ArgumentError, ValueError):
        raise FailClosedError(
            "INVALID_DATABASE_URL",
            "Database URL is malformed and cannot be parsed.",
        ) from None
    if parsed.drivername != "postgresql+psycopg" or not parsed.host or not parsed.database:
        raise FailClosedError(
            "INVALID_DATABASE_URL",
            "Database URL must specify postgresql+psycopg, host, and database name.",
        )
    if parsed.port is not None and not (1 <= parsed.port <= 65535):
        raise FailClosedError(
            "INVALID_DATABASE_URL",
            "Database URL port must be between 1 and 65535.",
        )
    return f"{_PSYCOPG_CONNINFO_PREFIX}{cleaned.removeprefix(REQUIRED_URL_PREFIX)}"


def _default_pool_factory(
    conninfo: str,
    *,
    min_size: int,
    max_size: int,
    timeout: float,
    kwargs: dict[str, Any],
) -> AsyncConnectionPool[Any]:
    return AsyncConnectionPool(
        conninfo=conninfo,
        min_size=min_size,
        max_size=max_size,
        open=False,
        timeout=timeout,
        kwargs=kwargs,
    )


def _default_saver_factory(pool: Any) -> AsyncPostgresSaver:
    return AsyncPostgresSaver(pool)


class PostgresCheckpointerManager:
    """Async lifecycle wrapper for LangGraph ``AsyncPostgresSaver`` backed by ``psycopg3``."""

    def __init__(
        self,
        settings: DatabaseSettings | None = None,
        *,
        min_size: int = 1,
        max_size: int | None = None,
        setup_on_open: bool = True,
        pool_factory: PoolFactory | None = None,
        saver_factory: SaverFactory | None = None,
    ) -> None:
        ensure_compatible_event_loop_policy()
        cfg = settings or DatabaseSettings()
        if min_size < 1:
            raise ValueError("min_size must be >= 1.")
        effective_max = max_size if max_size is not None else max(min_size, cfg.pool_size)
        if effective_max < min_size:
            raise ValueError("max_size must be >= min_size.")

        self._settings = cfg
        self._conninfo = normalize_psycopg_conninfo(cfg.database_url)
        self._secret_tokens = _extract_secret_tokens(cfg.database_url, self._conninfo)
        self._min_size = min_size
        self._max_size = effective_max
        self._setup_on_open = setup_on_open
        self._pool_factory: PoolFactory = pool_factory or _default_pool_factory
        self._saver_factory: SaverFactory = saver_factory or _default_saver_factory
        self._pool: Any | None = None
        self._saver: BaseCheckpointSaver[Any] | None = None

    @property
    def settings(self) -> DatabaseSettings:
        return self._settings

    @property
    def is_open(self) -> bool:
        return self._pool is not None and self._saver is not None

    @property
    def saver(self) -> BaseCheckpointSaver[Any]:
        if self._saver is None:
            raise RuntimeError(
                "PostgresCheckpointerManager is not open; await open() or use 'async with'."
            )
        return self._saver

    async def open(self) -> BaseCheckpointSaver[Any]:
        """Open the psycopg3 pool, instantiate AsyncPostgresSaver, and run setup()."""
        if self._saver is not None:
            return self._saver

        ensure_compatible_event_loop_policy()
        pool: Any | None = None
        try:
            pool = self._pool_factory(
                self._conninfo,
                min_size=self._min_size,
                max_size=self._max_size,
                timeout=self._settings.pool_timeout,
                kwargs={
                    "autocommit": True,
                    "prepare_threshold": 0,
                    "row_factory": dict_row,
                },
            )
            await pool.open(wait=True, timeout=self._settings.pool_timeout)
            saver = self._saver_factory(pool)
            if self._setup_on_open:
                setup_fn = getattr(saver, "setup", None)
                if callable(setup_fn):
                    await setup_fn()
        except Exception as exc:
            if pool is not None:
                try:
                    await pool.close()
                except Exception:
                    pass
            if _contains_secret(exc, self._secret_tokens):
                redacted = _scrub_message(
                    str(exc),
                    self._secret_tokens,
                    self._settings.redacted_url(),
                ).strip()
                detail = redacted or type(exc).__name__
                raise FailClosedError(
                    "CHECKPOINTER_OPEN_FAILED",
                    f"Failed to initialize Postgres checkpointer: {detail}",
                ) from None
            raise
        except BaseException:
            if pool is not None:
                try:
                    await pool.close()
                except Exception:
                    pass
            raise

        self._pool = pool
        self._saver = saver
        return saver

    async def close(self) -> None:
        """Close the underlying psycopg3 pool and release the checkpointer handle."""
        pool = self._pool
        self._pool = None
        self._saver = None
        if pool is not None:
            await pool.close()

    async def __aenter__(self) -> PostgresCheckpointerManager:
        await self.open()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()

    def __repr__(self) -> str:
        return (
            f"PostgresCheckpointerManager(database_url={self._settings.redacted_url()!r}, "
            f"min_size={self._min_size}, max_size={self._max_size})"
        )

    __str__ = __repr__


def create_postgres_checkpointer(
    settings: DatabaseSettings | None = None,
    *,
    database_url: str | None = None,
    min_size: int = 1,
    max_size: int | None = None,
    setup_on_open: bool = True,
    pool_factory: PoolFactory | None = None,
    saver_factory: SaverFactory | None = None,
) -> PostgresCheckpointerManager:
    """Build a PostgresCheckpointerManager ready for ``async with`` or ``await open()``."""
    if settings is not None and database_url is not None:
        raise ValueError("Provide either settings or database_url, not both.")
    resolved_settings = (
        DatabaseSettings(database_url=database_url)
        if database_url is not None
        else (settings or DatabaseSettings())
    )
    return PostgresCheckpointerManager(
        resolved_settings,
        min_size=min_size,
        max_size=max_size,
        setup_on_open=setup_on_open,
        pool_factory=pool_factory,
        saver_factory=saver_factory,
    )


__all__ = [
    "PoolFactory",
    "PostgresCheckpointerManager",
    "SaverFactory",
    "create_postgres_checkpointer",
    "normalize_psycopg_conninfo",
]
