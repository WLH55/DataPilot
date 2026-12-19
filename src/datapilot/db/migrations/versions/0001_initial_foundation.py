"""Initial foundation schema for DataPilot PG 17 metadata, semantic layer, memory, and audit.

Revision ID: 0001_initial_foundation
Revises:
Create Date: 2026-12-19 00:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import HALFVEC
from sqlalchemy.dialects import postgresql

revision: str = "0001_initial_foundation"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")

    op.create_table(
        "datasources",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("name", sa.Text(), nullable=False, unique=True),
        sa.Column("dialect", sa.Text(), nullable=False),
        sa.Column("host", sa.Text(), nullable=False),
        sa.Column("port", sa.Integer(), nullable=False),
        sa.Column("username", sa.Text(), nullable=False),
        sa.Column("encrypted_password", sa.Text(), nullable=False),
        sa.Column("database", sa.Text(), nullable=False),
        sa.Column(
            "connect_timeout_sec", sa.Integer(), nullable=False, server_default=sa.text("10")
        ),
        sa.Column("query_timeout_sec", sa.Integer(), nullable=False, server_default=sa.text("30")),
        sa.Column(
            "exec_mem_limit_bytes",
            sa.BigInteger(),
            nullable=False,
            server_default=sa.text("2147483648"),
        ),
        sa.Column("workload_group", sa.Text(), nullable=True),
        sa.Column("max_partitions", sa.Integer(), nullable=False, server_default=sa.text("90")),
        sa.Column(
            "max_full_scan_rows", sa.Integer(), nullable=False, server_default=sa.text("500000")
        ),
        sa.Column(
            "forbidden_catalogs",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[\"mysql_catalog\"]'::jsonb"),
        ),
        sa.Column(
            "extra_options",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_index("ix_datasources_dialect_active", "datasources", ["dialect", "is_active"])

    op.create_table(
        "semantic_tables",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("datasource_id", sa.Text(), nullable=False, server_default=sa.text("'default'")),
        sa.Column("dialect", sa.Text(), nullable=False),
        sa.Column("table_fqn", sa.Text(), nullable=False),
        sa.Column("display_name", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("description", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column(
            "synonyms", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")
        ),
        sa.Column("table_role", sa.Text(), nullable=False, server_default=sa.text("'fact'")),
        sa.Column("storage_model", sa.Text(), nullable=True),
        sa.Column(
            "primary_key",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("partition_column", sa.Text(), nullable=True),
        sa.Column("partition_format", sa.Text(), nullable=False, server_default=sa.text("'date'")),
        sa.Column(
            "max_partition_span_days", sa.Integer(), nullable=True, server_default=sa.text("90")
        ),
        sa.Column(
            "required_filters",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "time_columns",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("row_count_estimate", sa.BigInteger(), nullable=True),
        sa.Column("schema_fingerprint", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'draft'")),
        sa.Column("semantic_version", sa.Text(), nullable=False, server_default=sa.text("'v1'")),
        sa.Column(
            "metadata_json",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("datasource_id", "table_fqn", name="uq_semantic_tables_ds_fqn"),
    )
    op.create_index("ix_semantic_tables_datasource_id", "semantic_tables", ["datasource_id"])
    op.create_index("ix_semantic_tables_status", "semantic_tables", ["status"])
    op.create_index(
        "ix_semantic_tables_table_fqn_trgm",
        "semantic_tables",
        ["table_fqn"],
        postgresql_using="gin",
        postgresql_ops={"table_fqn": "gin_trgm_ops"},
    )
    op.create_index(
        "ix_semantic_tables_description_trgm",
        "semantic_tables",
        ["description"],
        postgresql_using="gin",
        postgresql_ops={"description": "gin_trgm_ops"},
    )

    op.create_table(
        "semantic_columns",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column(
            "table_id",
            sa.Text(),
            sa.ForeignKey("semantic_tables.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("column_name", sa.Text(), nullable=False),
        sa.Column("data_type", sa.Text(), nullable=False),
        sa.Column("logical_type", sa.Text(), nullable=False, server_default=sa.text("'dimension'")),
        sa.Column("description", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column(
            "synonyms", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")
        ),
        sa.Column("additivity", sa.Text(), nullable=False, server_default=sa.text("'none'")),
        sa.Column("is_nullable", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("is_primary_key", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column(
            "is_partition_key", sa.Boolean(), nullable=False, server_default=sa.text("false")
        ),
        sa.Column("is_time_column", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("is_pii", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("is_forbidden", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("distinct_ratio", sa.Float(), nullable=True),
        sa.Column("date_format", sa.Text(), nullable=True),
        sa.Column(
            "sample_values",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("ordinal_position", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'draft'")),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("table_id", "column_name", name="uq_semantic_columns_table_col"),
    )
    op.create_index("ix_semantic_columns_table_id", "semantic_columns", ["table_id"])
    op.create_index(
        "ix_semantic_columns_column_name_trgm",
        "semantic_columns",
        ["column_name"],
        postgresql_using="gin",
        postgresql_ops={"column_name": "gin_trgm_ops"},
    )
    op.create_index(
        "ix_semantic_columns_description_trgm",
        "semantic_columns",
        ["description"],
        postgresql_using="gin",
        postgresql_ops={"description": "gin_trgm_ops"},
    )

    op.create_table(
        "semantic_terms",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("name", sa.Text(), nullable=False, unique=True),
        sa.Column("display_name", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("description", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column(
            "synonyms", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")
        ),
        sa.Column(
            "related_tables",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "related_columns",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("domain", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'draft'")),
        sa.Column("semantic_version", sa.Text(), nullable=False, server_default=sa.text("'v1'")),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_index("ix_semantic_terms_status", "semantic_terms", ["status"])
    op.create_index(
        "ix_semantic_terms_name_trgm",
        "semantic_terms",
        ["name"],
        postgresql_using="gin",
        postgresql_ops={"name": "gin_trgm_ops"},
    )
    op.create_index(
        "ix_semantic_terms_description_trgm",
        "semantic_terms",
        ["description"],
        postgresql_using="gin",
        postgresql_ops={"description": "gin_trgm_ops"},
    )

    op.create_table(
        "semantic_metrics",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("name", sa.Text(), nullable=False, unique=True),
        sa.Column("display_name", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("description", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column(
            "synonyms", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")
        ),
        sa.Column("expression", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("additivity", sa.Text(), nullable=False, server_default=sa.text("'additive'")),
        sa.Column("unit", sa.Text(), nullable=True),
        sa.Column(
            "routes", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")
        ),
        sa.Column(
            "required_dimensions",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "default_filters",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("domain", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'draft'")),
        sa.Column("semantic_version", sa.Text(), nullable=False, server_default=sa.text("'v1'")),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_index("ix_semantic_metrics_status", "semantic_metrics", ["status"])
    op.create_index(
        "ix_semantic_metrics_name_trgm",
        "semantic_metrics",
        ["name"],
        postgresql_using="gin",
        postgresql_ops={"name": "gin_trgm_ops"},
    )
    op.create_index(
        "ix_semantic_metrics_display_name_trgm",
        "semantic_metrics",
        ["display_name"],
        postgresql_using="gin",
        postgresql_ops={"display_name": "gin_trgm_ops"},
    )
    op.create_index(
        "ix_semantic_metrics_description_trgm",
        "semantic_metrics",
        ["description"],
        postgresql_using="gin",
        postgresql_ops={"description": "gin_trgm_ops"},
    )

    op.create_table(
        "semantic_rules",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("rule_key", sa.Text(), nullable=False, unique=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("rule_type", sa.Text(), nullable=False, server_default=sa.text("'general'")),
        sa.Column("rule_body", sa.Text(), nullable=False),
        sa.Column(
            "applies_to_tables",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "applies_to_metrics",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("severity", sa.Text(), nullable=False, server_default=sa.text("'warning'")),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'active'")),
        sa.Column("semantic_version", sa.Text(), nullable=False, server_default=sa.text("'v1'")),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_index("ix_semantic_rules_status", "semantic_rules", ["status"])

    op.create_table(
        "semantic_events",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("event_key", sa.Text(), nullable=False, unique=True),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("event_type", sa.Text(), nullable=False, server_default=sa.text("'business'")),
        sa.Column("start_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("end_time", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "affected_tables",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "affected_metrics",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "metadata_json",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'active'")),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_index("ix_semantic_events_time_window", "semantic_events", ["start_time", "end_time"])

    op.create_table(
        "value_anchors",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column(
            "table_id",
            sa.Text(),
            sa.ForeignKey("semantic_tables.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("table_fqn", sa.Text(), nullable=False),
        sa.Column("column_name", sa.Text(), nullable=False),
        sa.Column("raw_value", sa.Text(), nullable=False),
        sa.Column("normalized_value", sa.Text(), nullable=False),
        sa.Column("display_label", sa.Text(), nullable=True),
        sa.Column("frequency", sa.BigInteger(), nullable=False, server_default=sa.text("1")),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint(
            "table_id", "column_name", "raw_value", name="uq_value_anchors_table_col_val"
        ),
    )
    op.create_index("ix_value_anchors_table_id", "value_anchors", ["table_id"])
    op.create_index("ix_value_anchors_table_fqn_col", "value_anchors", ["table_fqn", "column_name"])
    op.create_index(
        "ix_value_anchors_normalized_value_trgm",
        "value_anchors",
        ["normalized_value"],
        postgresql_using="gin",
        postgresql_ops={"normalized_value": "gin_trgm_ops"},
    )

    op.create_table(
        "semantic_fewshots",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("question", sa.Text(), nullable=False),
        sa.Column("sql", sa.Text(), nullable=False),
        sa.Column("dialect", sa.Text(), nullable=False, server_default=sa.text("'mysql'")),
        sa.Column(
            "referenced_tables",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "referenced_metrics",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("notes", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'certified'")),
        sa.Column("semantic_version", sa.Text(), nullable=False, server_default=sa.text("'v1'")),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_index("ix_semantic_fewshots_status", "semantic_fewshots", ["status"])
    op.create_index(
        "ix_semantic_fewshots_question_trgm",
        "semantic_fewshots",
        ["question"],
        postgresql_using="gin",
        postgresql_ops={"question": "gin_trgm_ops"},
    )

    op.create_table(
        "semantic_embeddings",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("collection", sa.Text(), nullable=False),
        sa.Column("asset_id", sa.Text(), nullable=False),
        sa.Column("parent_table_id", sa.Text(), nullable=True),
        sa.Column("model_name", sa.Text(), nullable=False),
        sa.Column("dimensions", sa.Integer(), nullable=False),
        sa.Column("content_hash", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("source_text", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("embedding", HALFVEC(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint(
            "collection",
            "asset_id",
            "model_name",
            name="uq_semantic_embeddings_coll_asset_model",
        ),
    )
    op.create_index(
        "ix_semantic_embeddings_collection_dims",
        "semantic_embeddings",
        ["collection", "dimensions"],
    )
    op.create_index(
        "ix_semantic_embeddings_parent_table_id",
        "semantic_embeddings",
        ["parent_table_id"],
    )

    op.create_table(
        "data_objects",
        sa.Column("obj_id", sa.Text(), primary_key=True),
        sa.Column("session_id", sa.Text(), nullable=False),
        sa.Column("user_id", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("source_kind", sa.Text(), nullable=False),
        sa.Column(
            "upstream_ids",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("filter_signature", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("parquet_uri", sa.Text(), nullable=False),
        sa.Column(
            "columns_json",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("row_count", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'active'")),
        sa.Column("stale_reason", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_data_objects_session_id", "data_objects", ["session_id"])
    op.create_index("ix_data_objects_expires_at", "data_objects", ["expires_at"])

    op.create_table(
        "user_preferences",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("scope", sa.Text(), nullable=False),
        sa.Column("owner_id", sa.Text(), nullable=False),
        sa.Column("preference_key", sa.Text(), nullable=False),
        sa.Column("preference_value", postgresql.JSONB(), nullable=False),
        sa.Column("description", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'proposed'")),
        sa.Column("superseded_by", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "last_used_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_index(
        "ix_user_preferences_scope_owner_status",
        "user_preferences",
        ["scope", "owner_id", "status"],
    )
    op.create_index(
        "uq_user_preferences_active_key",
        "user_preferences",
        ["scope", "owner_id", "preference_key"],
        unique=True,
        postgresql_where=sa.text("status = 'active'"),
    )

    op.create_table(
        "skills",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("skill_key", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("scope", sa.Text(), nullable=False, server_default=sa.text("'enterprise'")),
        sa.Column("owner_id", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("content_markdown", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column(
            "config_json",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("version", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("created_by", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("skill_key", "scope", "owner_id", name="uq_skills_key_scope_owner"),
    )
    op.create_index("ix_skills_kind_active", "skills", ["kind", "is_active"])

    op.create_table(
        "audit_traces",
        sa.Column("trace_id", sa.Text(), primary_key=True),
        sa.Column("session_id", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("user_id", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("dept_id", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("request_text", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("mode", sa.Text(), nullable=False, server_default=sa.text("'fast'")),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'ok'")),
        sa.Column("error_code", sa.Text(), nullable=True),
        sa.Column("total_tokens", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("prompt_tokens", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("completion_tokens", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("latency_ms", sa.Float(), nullable=False, server_default=sa.text("0")),
        sa.Column(
            "spans_json", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")
        ),
        sa.Column(
            "metadata_json",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "started_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_audit_traces_session_started", "audit_traces", ["session_id", "started_at"])
    op.create_index("ix_audit_traces_user_started", "audit_traces", ["user_id", "started_at"])

    op.create_table(
        "sql_audit_logs",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("trace_id", sa.Text(), nullable=False),
        sa.Column("session_id", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("user_id", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("datasource_id", sa.Text(), nullable=True),
        sa.Column("dialect", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("raw_sql", sa.Text(), nullable=False),
        sa.Column("rewritten_sql", sa.Text(), nullable=True),
        sa.Column(
            "accessed_tables",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("rls_rewritten", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("decision", sa.Text(), nullable=False),
        sa.Column("block_gate", sa.Text(), nullable=True),
        sa.Column("block_code", sa.Text(), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("row_count", sa.BigInteger(), nullable=True),
        sa.Column("elapsed_ms", sa.Float(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_index("ix_sql_audit_logs_trace_id", "sql_audit_logs", ["trace_id"])
    op.create_index("ix_sql_audit_logs_user_created", "sql_audit_logs", ["user_id", "created_at"])
    op.create_index(
        "ix_sql_audit_logs_decision_created", "sql_audit_logs", ["decision", "created_at"]
    )


def downgrade() -> None:
    op.drop_table("sql_audit_logs")
    op.drop_table("audit_traces")
    op.drop_table("skills")
    op.drop_table("user_preferences")
    op.drop_table("data_objects")
    op.drop_table("semantic_embeddings")
    op.drop_table("semantic_fewshots")
    op.drop_table("value_anchors")
    op.drop_table("semantic_events")
    op.drop_table("semantic_rules")
    op.drop_table("semantic_metrics")
    op.drop_table("semantic_terms")
    op.drop_table("semantic_columns")
    op.drop_table("semantic_tables")
    op.drop_table("datasources")
