"""PostgreSQL 17 persistence layer with psycopg3 pool, SQLAlchemy Core, and Alembic."""

from __future__ import annotations

from datapilot.db.checkpointer import (
    PoolFactory,
    PostgresCheckpointerManager,
    SaverFactory,
    create_postgres_checkpointer,
    normalize_psycopg_conninfo,
)
from datapilot.db.config import DEFAULT_DATABASE_URL, DatabaseSettings
from datapilot.db.datasources import (
    DatasourceCreate,
    DatasourceDialect,
    DatasourceRecord,
    DatasourceRepository,
)
from datapilot.db.engine import (
    DatabasePool,
    create_async_engine,
    create_sync_engine,
    ensure_compatible_event_loop_policy,
)
from datapilot.db.tables import (
    METADATA,
    audit_traces,
    data_objects,
    datasources,
    semantic_columns,
    semantic_embeddings,
    semantic_events,
    semantic_fewshots,
    semantic_metrics,
    semantic_rules,
    semantic_tables,
    semantic_terms,
    skills,
    sql_audit_logs,
    user_preferences,
    value_anchors,
)

__all__ = [
    "DEFAULT_DATABASE_URL",
    "METADATA",
    "DatabasePool",
    "DatabaseSettings",
    "DatasourceCreate",
    "DatasourceDialect",
    "DatasourceRecord",
    "DatasourceRepository",
    "PoolFactory",
    "PostgresCheckpointerManager",
    "SaverFactory",
    "audit_traces",
    "create_async_engine",
    "create_postgres_checkpointer",
    "create_sync_engine",
    "data_objects",
    "datasources",
    "ensure_compatible_event_loop_policy",
    "normalize_psycopg_conninfo",
    "semantic_columns",
    "semantic_embeddings",
    "semantic_events",
    "semantic_fewshots",
    "semantic_metrics",
    "semantic_rules",
    "semantic_tables",
    "semantic_terms",
    "skills",
    "sql_audit_logs",
    "user_preferences",
    "value_anchors",
]
