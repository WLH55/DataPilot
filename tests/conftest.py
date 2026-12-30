"""Shared pytest fixtures for DataPilot tests."""

from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from datapilot.db.tables import normalize_psycopg_url

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

REPO_ROOT = Path(__file__).resolve().parents[1]


def _resolve_test_db_url() -> str:
    raw = os.environ.get("DATAPILOT_TEST_DATABASE_URL", "").strip()
    if not raw:
        if os.environ.get("GITHUB_ACTIONS") == "true":
            pytest.fail("DATAPILOT_TEST_DATABASE_URL must be set when running in GitHub Actions")
        pytest.skip("DATAPILOT_TEST_DATABASE_URL is not set; skipping PostgreSQL storage tests")
    return normalize_psycopg_url(raw)


@pytest.fixture(scope="session")
def migrated_pg_url() -> str:
    """Run Alembic migrations once per session and return the test database URL."""
    url = _resolve_test_db_url()
    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "head")
    return url


@pytest.fixture
async def pg_engine(migrated_pg_url: str) -> AsyncIterator[AsyncEngine]:
    """Provide a clean PostgreSQL AsyncEngine truncated before each test case."""
    engine = create_async_engine(migrated_pg_url)
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "TRUNCATE agent_data_objects, agent_turns, agent_sessions, "
                    "semantic_proposals, semantic_embeddings, semantic_drift_issues, "
                    "warehouse_table_states, warehouse_datasources, semantic_active_releases, "
                    "semantic_domain_releases, semantic_assets RESTART IDENTITY CASCADE"
                )
            )
        yield engine
    finally:
        await engine.dispose()
