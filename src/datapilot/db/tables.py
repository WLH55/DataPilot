"""SQLAlchemy 2.0 Core schema definitions for DataPilot PostgreSQL storage."""

from __future__ import annotations

from pgvector.sqlalchemy import HALFVEC
from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Integer,
    MetaData,
    PrimaryKeyConstraint,
    Table,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB

from datapilot.core.contracts import EMBEDDING_DIMENSIONS

metadata = MetaData()

semantic_assets = Table(
    "semantic_assets",
    metadata,
    Column("id", BigInteger, Identity(), primary_key=True),
    Column("asset_type", Text, nullable=False),
    Column("asset_key", Text, nullable=False),
    Column("domain_code", Text, nullable=True),
    Column("table_ref", Text, nullable=True),
    Column("content", JSONB, nullable=False),
    Column("status", Text, nullable=False, server_default=text("'active'")),
    Column("updated_by", Text, nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    UniqueConstraint("asset_type", "asset_key", name="uq_semantic_assets_type_key"),
    CheckConstraint("status IN ('active', 'disabled')", name="ck_semantic_assets_status"),
    Index("ix_semantic_assets_type_domain", "asset_type", "domain_code"),
    Index("ix_semantic_assets_type_table", "asset_type", "table_ref"),
    Index(
        "ix_semantic_assets_join_left_table",
        text("(content ->> 'left_table_ref')"),
        postgresql_where=text("asset_type = 'join'"),
    ),
    Index(
        "ix_semantic_assets_join_right_table",
        text("(content ->> 'right_table_ref')"),
        postgresql_where=text("asset_type = 'join'"),
    ),
)

semantic_domain_releases = Table(
    "semantic_domain_releases",
    metadata,
    Column("id", BigInteger, Identity(), primary_key=True),
    Column("domain_code", Text, nullable=False),
    Column("version", Integer, nullable=False),
    Column("package", JSONB, nullable=False),
    Column("published_by", Text, nullable=False),
    Column("published_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    UniqueConstraint("domain_code", "version", name="uq_semantic_domain_releases_domain_ver"),
    UniqueConstraint("domain_code", "id", name="uq_semantic_domain_releases_domain_id"),
)

semantic_active_releases = Table(
    "semantic_active_releases",
    metadata,
    Column("domain_code", Text, primary_key=True),
    Column("release_id", BigInteger, nullable=False),
    Column("updated_by", Text, nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    ForeignKeyConstraint(
        ["domain_code", "release_id"],
        ["semantic_domain_releases.domain_code", "semantic_domain_releases.id"],
        name="fk_semantic_active_releases_domain_release",
    ),
)

warehouse_datasources = Table(
    "warehouse_datasources",
    metadata,
    Column("code", Text, primary_key=True),
    Column("name", Text, nullable=False),
    Column("engine", Text, nullable=False),
    Column("host", Text, nullable=False),
    Column("port", Integer, nullable=False),
    Column("database_name", Text, nullable=False),
    Column("username", Text, nullable=False),
    Column("encrypted_password", Text, nullable=False),
    Column("options", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("status", Text, nullable=False, server_default=text("'active'")),
    Column("updated_by", Text, nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    CheckConstraint("engine IN ('doris', 'mysql')", name="ck_warehouse_datasources_engine"),
    CheckConstraint("port BETWEEN 1 AND 65535", name="ck_warehouse_datasources_port"),
    CheckConstraint("status IN ('active', 'disabled')", name="ck_warehouse_datasources_status"),
)

warehouse_table_states = Table(
    "warehouse_table_states",
    metadata,
    Column("table_ref", Text, primary_key=True),
    Column("schema_fingerprint", Text, nullable=False),
    Column("columns_snapshot", JSONB, nullable=False),
    Column("key_model", Text, nullable=True),
    Column("suggested_grain", Text, nullable=True),
    Column("watermark_date", Text, nullable=True),
    Column("schema_synced_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("watermark_checked_at", DateTime(timezone=True), nullable=True),
)

semantic_drift_issues = Table(
    "semantic_drift_issues",
    metadata,
    Column("id", BigInteger, Identity(), primary_key=True),
    Column("domain_code", Text, nullable=True),
    Column("asset_type", Text, nullable=False),
    Column("asset_key", Text, nullable=False),
    Column("table_ref", Text, nullable=False),
    Column("column_name", Text, nullable=True),
    Column("drift_kind", Text, nullable=False),
    Column("status", Text, nullable=False, server_default=text("'incompatible'")),
    Column("detail", Text, nullable=False),
    Column("detected_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("resolved_at", DateTime(timezone=True), nullable=True),
    CheckConstraint(
        "drift_kind IN ('table_missing', 'column_dropped', 'column_type_changed')",
        name="ck_semantic_drift_issues_kind",
    ),
    CheckConstraint(
        "status IN ('incompatible', 'resolved')",
        name="ck_semantic_drift_issues_status",
    ),
    Index(
        "uq_semantic_drift_issues_active",
        "asset_type",
        "asset_key",
        "table_ref",
        text("LOWER(COALESCE(column_name, ''))"),
        unique=True,
        postgresql_where=text("status = 'incompatible'"),
    ),
    Index("ix_semantic_drift_issues_domain_status", "domain_code", "status"),
)

semantic_embeddings = Table(
    "semantic_embeddings",
    metadata,
    Column("id", BigInteger, Identity(), primary_key=True),
    Column("domain_code", Text, nullable=False),
    Column("asset_type", Text, nullable=False),
    Column("asset_key", Text, nullable=False),
    Column("search_text", Text, nullable=False),
    Column("content_hash", Text, nullable=False),
    Column("model_name", Text, nullable=False),
    Column("embedding", HALFVEC(EMBEDDING_DIMENSIONS), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    UniqueConstraint(
        "domain_code",
        "asset_type",
        "asset_key",
        name="uq_semantic_embeddings_domain_type_key",
    ),
    CheckConstraint(
        "asset_type IN ('domain', 'table', 'column', 'metric', 'rule', 'verified_query')",
        name="ck_semantic_embeddings_asset_type",
    ),
    Index("ix_semantic_embeddings_model_hash", "model_name", "content_hash"),
    Index("ix_semantic_embeddings_domain_type", "domain_code", "asset_type"),
    Index(
        "ix_semantic_embeddings_hnsw",
        "embedding",
        postgresql_using="hnsw",
        postgresql_ops={"embedding": "halfvec_cosine_ops"},
    ),
)

semantic_proposals = Table(
    "semantic_proposals",
    metadata,
    Column("id", BigInteger, Identity(), primary_key=True),
    Column("domain_code", Text, nullable=True),
    Column("proposal_type", Text, nullable=False),
    Column("title", Text, nullable=False),
    Column("payload", JSONB, nullable=False),
    Column("source_sql", Text, nullable=True),
    Column("rationale", Text, nullable=True),
    Column("status", Text, nullable=False, server_default=text("'pending'")),
    Column("proposed_by", Text, nullable=False),
    Column("reviewed_by", Text, nullable=True),
    Column("review_note", Text, nullable=True),
    Column("applied_asset_key", Text, nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("reviewed_at", DateTime(timezone=True), nullable=True),
    CheckConstraint(
        "proposal_type IN ('metric', 'join', 'rule', 'verified_query')",
        name="ck_semantic_proposals_type",
    ),
    CheckConstraint(
        "status IN ('pending', 'approved', 'rejected')",
        name="ck_semantic_proposals_status",
    ),
    Index("ix_semantic_proposals_domain_status", "domain_code", "status"),
    Index("ix_semantic_proposals_status_created", "status", "created_at"),
)

agent_sessions = Table(
    "agent_sessions",
    metadata,
    Column("session_id", Text, primary_key=True),
    Column("actor", Text, nullable=False, server_default=text("'default'")),
    Column("domain_code", Text, nullable=True),
    Column("status", Text, nullable=False, server_default=text("'active'")),
    Column("version", Integer, nullable=False, server_default=text("1")),
    Column("access_scope_hash", Text, nullable=True),
    Column("visible_table_refs", JSONB, nullable=False, server_default=text("'[]'::jsonb")),
    Column("working_messages", JSONB, nullable=False, server_default=text("'[]'::jsonb")),
    Column("compression_summary", Text, nullable=True),
    Column("pending_ask", JSONB(none_as_null=True), nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    CheckConstraint(
        "status IN ('active', 'waiting_user', 'completed', 'failed')",
        name="ck_agent_sessions_status",
    ),
    CheckConstraint("version >= 1", name="ck_agent_sessions_version"),
    Index("ix_agent_sessions_actor_updated", "actor", "updated_at"),
)

agent_turns = Table(
    "agent_turns",
    metadata,
    Column("id", BigInteger, Identity(), primary_key=True),
    Column(
        "session_id",
        Text,
        ForeignKey("agent_sessions.session_id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("turn_index", Integer, nullable=False),
    Column("user_question", Text, nullable=False),
    Column("assistant_answer", Text, nullable=False),
    Column("grounding_severity", Text, nullable=False, server_default=text("'pass'")),
    Column("produced_obj_ids", JSONB, nullable=False, server_default=text("'[]'::jsonb")),
    Column("tool_trace", JSONB, nullable=False, server_default=text("'[]'::jsonb")),
    Column("token_usage", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("report_blocks", JSONB, nullable=False, server_default=text("'[]'::jsonb")),
    Column("frozen_objects", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("judge_review", JSONB(none_as_null=True), nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    UniqueConstraint("session_id", "turn_index", name="uq_agent_turns_session_turn"),
    CheckConstraint("turn_index >= 1", name="ck_agent_turns_turn_index"),
    Index(
        "ix_agent_turns_reports_session_created",
        "session_id",
        "created_at",
        postgresql_where=text("jsonb_array_length(report_blocks) > 0"),
    ),
)

agent_data_objects = Table(
    "agent_data_objects",
    metadata,
    Column(
        "session_id",
        Text,
        ForeignKey("agent_sessions.session_id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("obj_id", Text, nullable=False),
    Column("turn_index", Integer, nullable=False, server_default=text("1")),
    Column("source_kind", Text, nullable=False, server_default=text("'warehouse'")),
    Column("domain_code", Text, nullable=True),
    Column("datasource_code", Text, nullable=True),
    Column("sql", Text, nullable=False),
    Column("columns_meta", JSONB, nullable=False, server_default=text("'[]'::jsonb")),
    Column("row_count", Integer, nullable=False, server_default=text("0")),
    Column("is_truncated", Boolean, nullable=False, server_default=text("false")),
    Column("lane", Text, nullable=False, server_default=text("'green'")),
    Column("yellow_reasons", JSONB, nullable=False, server_default=text("'[]'::jsonb")),
    Column("parquet_uri", Text, nullable=True),
    Column("parent_obj_ids", JSONB, nullable=False, server_default=text("'[]'::jsonb")),
    Column("referenced_tables", JSONB, nullable=False, server_default=text("'[]'::jsonb")),
    Column("watermark_snapshot", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("access_scope_hash", Text, nullable=True),
    Column("expires_at", DateTime(timezone=True), nullable=True),
    Column("invalidated_at", DateTime(timezone=True), nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    PrimaryKeyConstraint("session_id", "obj_id", name="pk_agent_data_objects"),
    CheckConstraint(
        "source_kind IN ('warehouse', 'duckdb')",
        name="ck_agent_data_objects_source_kind",
    ),
    CheckConstraint("lane IN ('green', 'yellow')", name="ck_agent_data_objects_lane"),
    Index("ix_agent_data_objects_expires_at", "expires_at"),
    Index("ix_agent_data_objects_session_created", "session_id", "created_at"),
)


def normalize_psycopg_url(url: str) -> str:
    """Normalize plain PostgreSQL URLs to use the psycopg3 SQLAlchemy dialect."""
    stripped = url.strip()
    if stripped.startswith("postgresql://"):
        return f"postgresql+psycopg://{stripped.removeprefix('postgresql://')}"
    return stripped
