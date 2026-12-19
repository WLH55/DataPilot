"""Structured logging with structlog contextvars trace binding."""

from __future__ import annotations

import logging
from typing import Any, TextIO

import structlog
from structlog.typing import FilteringBoundLogger

_TRACE_CONTEXT_KEYS = ("trace_id", "session_id", "user_id")


def _resolve_level(level: str | int) -> int:
    if isinstance(level, bool):
        raise ValueError(f"Invalid logging level: {level!r}")
    if isinstance(level, int):
        return level
    mapping = logging.getLevelNamesMapping()
    normalized = level.strip().upper()
    resolved = mapping.get(normalized)
    if resolved is None:
        raise ValueError(f"Unknown logging level: {level!r}")
    return resolved


def configure_logging(
    level: str | int = "INFO",
    json_output: bool = True,
    *,
    stream: TextIO | None = None,
) -> None:
    """Configure structlog with contextvars merging, ISO UTC timestamps, and JSON/console output."""
    numeric_level = _resolve_level(level)
    renderer: structlog.typing.Processor = (
        structlog.processors.JSONRenderer(ensure_ascii=False)
        if json_output
        else structlog.dev.ConsoleRenderer()
    )
    processors: list[structlog.typing.Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
        renderer,
    ]
    structlog.configure(
        processors=processors,
        wrapper_class=structlog.make_filtering_bound_logger(numeric_level),
        context_class=dict,
        logger_factory=structlog.PrintLoggerFactory(file=stream),
        cache_logger_on_first_use=False,
    )


def bind_trace_context(
    *,
    trace_id: str,
    session_id: str | None = None,
    user_id: str | None = None,
) -> None:
    """Bind request trace identifiers into structlog contextvars for the current execution flow."""
    cleaned_trace_id = trace_id.strip()
    if not cleaned_trace_id:
        raise ValueError("trace_id must be non-empty.")
    structlog.contextvars.unbind_contextvars(*_TRACE_CONTEXT_KEYS)
    values: dict[str, Any] = {"trace_id": cleaned_trace_id}
    if session_id is not None and session_id.strip():
        values["session_id"] = session_id.strip()
    if user_id is not None and user_id.strip():
        values["user_id"] = user_id.strip()
    structlog.contextvars.bind_contextvars(**values)


def clear_trace_context() -> None:
    """Clear bound trace identifiers from structlog contextvars."""
    structlog.contextvars.unbind_contextvars(*_TRACE_CONTEXT_KEYS)


def get_logger(name: str) -> FilteringBoundLogger:
    """Return a structured logger bound with its module/component name."""
    cleaned = name.strip()
    if not cleaned:
        raise ValueError("Logger name must be non-empty.")
    bound: FilteringBoundLogger = structlog.get_logger(cleaned).bind(logger=cleaned)
    return bound


__all__ = [
    "bind_trace_context",
    "clear_trace_context",
    "configure_logging",
    "get_logger",
]
