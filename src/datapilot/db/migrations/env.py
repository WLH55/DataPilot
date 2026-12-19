"""Alembic migration environment backed by SQLAlchemy 2.0 Core and psycopg3."""

from __future__ import annotations

import os
from logging.config import fileConfig

from alembic import context

from datapilot.db.config import DatabaseSettings
from datapilot.db.engine import create_sync_engine
from datapilot.db.tables import METADATA

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = METADATA


def _resolve_settings() -> DatabaseSettings:
    env_url = os.environ.get("DATAPILOT_DATABASE_URL")
    if env_url:
        return DatabaseSettings(database_url=env_url)
    ini_url = config.get_main_option("sqlalchemy.url")
    if ini_url:
        return DatabaseSettings(database_url=ini_url)
    return DatabaseSettings()


def run_migrations_offline() -> None:
    """Run migrations in offline SQL generation mode."""
    settings = _resolve_settings()
    context.configure(
        url=settings.database_url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations online using a synchronous psycopg3 SQLAlchemy Core engine."""
    settings = _resolve_settings()
    engine = create_sync_engine(settings)
    try:
        with engine.connect() as connection:
            context.configure(
                connection=connection,
                target_metadata=target_metadata,
                compare_type=True,
            )
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
