"""Alembic online migration environment for DataPilot PostgreSQL storage."""

from __future__ import annotations

from alembic import context
from sqlalchemy import create_engine, pool

from datapilot.core.env import load_env_mapping
from datapilot.db.tables import metadata, normalize_psycopg_url

config = context.config
target_metadata = metadata


def _resolve_database_url() -> str:
    raw = config.get_main_option("sqlalchemy.url") or load_env_mapping().get(
        "DATAPILOT_DATABASE_URL", ""
    )
    if not raw.strip():
        raise RuntimeError("DATAPILOT_DATABASE_URL is required to run Alembic migrations")
    return normalize_psycopg_url(raw)


def run_migrations_online() -> None:
    """Run migrations against a live PostgreSQL connection using psycopg3."""
    connectable = create_engine(_resolve_database_url(), poolclass=pool.NullPool)
    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


run_migrations_online()
