"""Unified structlog runtime logging setup, stdlib/Uvicorn capture, and context helpers."""

from __future__ import annotations

import json
import logging
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, TextIO

import structlog

from datapilot.core.env import AppEnv
from datapilot.observability.redaction import redact_and_truncate_processor
from datapilot.observability.rotation import (
    DEFAULT_MAX_BYTES,
    DEFAULT_RETENTION_DAYS,
    DailySizeRotatingFileHandler,
)

__all__ = [
    "LogFormat",
    "LoggingConfig",
    "bind_log_context",
    "bound_log_context",
    "clear_log_context",
    "configure_logging",
    "get_logger",
    "reset_logging",
]

LogFormat = Literal["auto", "console", "json"]
_MANAGED_ATTR = "_datapilot_managed"
_NOISY_THIRD_PARTY_LOGGERS: tuple[str, ...] = (
    "httpx",
    "httpcore",
    "openai._base_client",
)


@dataclass(frozen=True, slots=True)
class LoggingConfig:
    """Runtime logging configuration resolved from ApiSettings or CLI defaults."""

    env: AppEnv = "dev"
    level: str = "INFO"
    log_dir: str | None = None
    log_format: LogFormat = "auto"
    max_bytes: int = DEFAULT_MAX_BYTES
    retention_days: int = DEFAULT_RETENTION_DAYS
    console_stream: TextIO | None = None


def _json_dumps(value: Any, **_kwargs: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _resolve_level(level: str) -> int:
    numeric = getattr(logging, level.strip().upper(), None)
    if isinstance(numeric, int):
        return numeric
    return logging.INFO


def _should_colorize(stream: TextIO) -> bool:
    isatty = getattr(stream, "isatty", None)
    if callable(isatty):
        try:
            return bool(isatty())
        except Exception:
            return False
    return False


def _remove_managed_handlers() -> None:
    root = logging.getLogger()
    for handler in list(root.handlers):
        if getattr(handler, _MANAGED_ATTR, False):
            root.removeHandler(handler)
            try:
                handler.flush()
            except Exception:
                pass
            try:
                handler.close()
            except Exception:
                pass


def _build_shared_processors() -> list[structlog.types.Processor]:
    return [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.processors.TimeStamper(fmt="iso", utc=False, key="ts"),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
        redact_and_truncate_processor,
    ]


def configure_logging(config: LoggingConfig | None = None) -> None:
    """Configure structlog and stdlib root handlers idempotently."""
    cfg = config or LoggingConfig()
    root_level = _resolve_level(cfg.level)
    shared_processors = _build_shared_processors()

    structlog.configure(
        processors=[
            *shared_processors,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=False,
    )

    json_formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared_processors,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            structlog.processors.JSONRenderer(serializer=_json_dumps),
        ],
    )

    stream = cfg.console_stream if cfg.console_stream is not None else sys.stdout
    use_json_console = cfg.log_format == "json" or (cfg.log_format == "auto" and cfg.env == "prod")
    console_formatter: logging.Formatter = (
        json_formatter
        if use_json_console
        else structlog.stdlib.ProcessorFormatter(
            foreign_pre_chain=shared_processors,
            processors=[
                structlog.stdlib.ProcessorFormatter.remove_processors_meta,
                structlog.dev.ConsoleRenderer(colors=_should_colorize(stream)),
            ],
        )
    )

    _remove_managed_handlers()
    root = logging.getLogger()
    root.setLevel(root_level)

    console_handler = logging.StreamHandler(stream)
    console_handler.setLevel(root_level)
    console_handler.setFormatter(console_formatter)
    setattr(console_handler, _MANAGED_ATTR, True)
    root.addHandler(console_handler)

    if cfg.log_dir and cfg.log_dir.strip():
        log_path = Path(cfg.log_dir.strip())
        try:
            log_path.mkdir(parents=True, exist_ok=True)

            app_handler = DailySizeRotatingFileHandler(
                log_path / "app.jsonl",
                max_bytes=cfg.max_bytes,
                retention_days=cfg.retention_days,
            )
            app_handler.setLevel(root_level)
            app_handler.setFormatter(json_formatter)
            setattr(app_handler, _MANAGED_ATTR, True)
            root.addHandler(app_handler)

            error_handler = DailySizeRotatingFileHandler(
                log_path / "error.jsonl",
                max_bytes=cfg.max_bytes,
                retention_days=cfg.retention_days,
            )
            error_handler.setLevel(logging.WARNING)
            error_handler.setFormatter(json_formatter)
            setattr(error_handler, _MANAGED_ATTR, True)
            root.addHandler(error_handler)
        except OSError as exc:
            try:
                sys.stderr.write(
                    f"[datapilot.logging] Failed to initialize file log handlers in {log_path}: "
                    f"{exc}; continuing with console logging only\n"
                )
            except Exception:
                pass

    # Unify Uvicorn logs into root pipeline and silence duplicate uvicorn.access lines.
    uvicorn_access = logging.getLogger("uvicorn.access")
    uvicorn_access.handlers.clear()
    uvicorn_access.propagate = False
    uvicorn_access.disabled = True

    for name in ("uvicorn", "uvicorn.error"):
        uv_logger = logging.getLogger(name)
        uv_logger.handlers.clear()
        uv_logger.setLevel(logging.NOTSET)
        uv_logger.propagate = True

    # Keep wire-level HTTP client loggers clamped at WARNING even under DEBUG so raw
    # Authorization / Set-Cookie header byte tuples are never dumped to logs.
    for noisy in _NOISY_THIRD_PARTY_LOGGERS:
        logging.getLogger(noisy).setLevel(logging.WARNING)


def _configure_stdlib_fallback() -> None:
    """Bind structlog to stdlib logging by default so unconfigured calls never print to stdout."""
    structlog.configure(
        processors=[
            *_build_shared_processors(),
            structlog.processors.KeyValueRenderer(key_order=["ts", "level", "event"]),
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=False,
    )


def reset_logging() -> None:
    """Close DataPilot-managed handlers and clear structlog context (for clean test teardown)."""
    _remove_managed_handlers()
    structlog.contextvars.clear_contextvars()
    _configure_stdlib_fallback()


_configure_stdlib_fallback()


def get_logger(name: str | None = None) -> structlog.stdlib.BoundLogger:
    """Return a structlog logger backed by Python stdlib logging."""
    logger: structlog.stdlib.BoundLogger = structlog.stdlib.get_logger(name)
    return logger


def bind_log_context(**kwargs: Any) -> None:
    """Bind non-None structured fields into the active asyncio/thread logging context."""
    filtered = {k: v for k, v in kwargs.items() if v is not None}
    if filtered:
        structlog.contextvars.bind_contextvars(**filtered)


def clear_log_context() -> None:
    """Clear all bound fields in the current logging context."""
    structlog.contextvars.clear_contextvars()


@contextmanager
def bound_log_context(**kwargs: Any) -> Iterator[None]:
    """Temporarily bind non-None structured fields and restore prior context on exit."""
    filtered = {k: v for k, v in kwargs.items() if v is not None}
    with structlog.contextvars.bound_contextvars(**filtered):
        yield
