"""Shared pytest fixtures for DataPilot tests."""

from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import AsyncIterator, Iterator, Mapping
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from datapilot.core.env import load_env_mapping
from datapilot.db.tables import metadata, normalize_psycopg_url
from datapilot.observability import reset_logging

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

REPO_ROOT = Path(__file__).resolve().parents[1]
TEST_DB_URL_ENV = "DATAPILOT_TEST_DATABASE_URL"


def resolve_test_db_url_from_env(
    repo_root: Path = REPO_ROOT,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Resolve DATAPILOT_TEST_DATABASE_URL via layered test dotenv + process env."""
    merged = load_env_mapping(app_env="test", base_dir=repo_root, environ=environ)
    return merged.get(TEST_DB_URL_ENV, "").strip()


def validate_test_db_url(raw_url: str) -> str:
    """Normalize and fail closed if the target PostgreSQL database name lacks 'test'."""
    normalized = normalize_psycopg_url(raw_url)
    parsed = make_url(normalized)
    db_name = (parsed.database or "").strip()
    if not db_name or "test" not in db_name.lower():
        raise ValueError(
            f"Refusing to run destructive PostgreSQL test fixtures against non-test database "
            f"'{db_name or '<empty>'}': database name in {TEST_DB_URL_ENV} must contain 'test'"
        )
    return normalized


def build_truncate_tables_sql() -> str:
    """Build a dynamic TRUNCATE statement covering every table in SQLAlchemy metadata."""
    table_names = [f'"{table.name}"' for table in reversed(metadata.sorted_tables)]
    return f"TRUNCATE {', '.join(table_names)} RESTART IDENTITY CASCADE"


def _resolve_test_db_url() -> str:
    raw = resolve_test_db_url_from_env()
    if not raw:
        if os.environ.get("GITHUB_ACTIONS") == "true":
            pytest.fail(f"{TEST_DB_URL_ENV} must be set when running in GitHub Actions")
        pytest.skip(f"{TEST_DB_URL_ENV} is not set; skipping PostgreSQL storage tests")
    try:
        return validate_test_db_url(raw)
    except ValueError as exc:
        pytest.fail(str(exc))


@pytest.fixture(autouse=True)
def _isolate_test_logging(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Prevent tests from writing into repo .datapilot_data/logs and close handlers on teardown."""
    if "DATAPILOT_LOG_DIR" not in os.environ:
        monkeypatch.setenv("DATAPILOT_LOG_DIR", "")
    yield
    reset_logging()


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
            await conn.execute(text(build_truncate_tables_sql()))
        yield engine
    finally:
        await engine.dispose()
