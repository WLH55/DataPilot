"""Shared pytest configuration for DataPilot test suites."""

from __future__ import annotations

from datapilot.db.engine import ensure_compatible_event_loop_policy


def pytest_configure() -> None:
    """Configure SelectorEventLoop on Windows so psycopg3 async works cleanly."""
    ensure_compatible_event_loop_policy()
