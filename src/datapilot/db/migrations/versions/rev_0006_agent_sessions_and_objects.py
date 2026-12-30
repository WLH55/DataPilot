"""Create agent_sessions, agent_turns, and agent_data_objects tables (Spec B)."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create multi-turn session, lossless turn, and DataObject lineage tables."""
    op.create_table(
        "agent_sessions",
        sa.Column("session_id", sa.Text(), nullable=False),
        sa.Column("actor", sa.Text(), server_default=sa.text("'default'"), nullable=False),
        sa.Column("domain_code", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), server_default=sa.text("'active'"), nullable=False),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("access_scope_hash", sa.Text(), nullable=True),
        sa.Column(
            "visible_table_refs",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "working_messages",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("compression_summary", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("session_id"),
        sa.CheckConstraint(
            "status IN ('active', 'waiting_user', 'completed', 'failed')",
            name="ck_agent_sessions_status",
        ),
        sa.CheckConstraint("version >= 1", name="ck_agent_sessions_version"),
    )
    op.create_index(
        "ix_agent_sessions_actor_updated",
        "agent_sessions",
        ["actor", "updated_at"],
    )

    op.create_table(
        "agent_turns",
        sa.Column("id", sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column("session_id", sa.Text(), nullable=False),
        sa.Column("turn_index", sa.Integer(), nullable=False),
        sa.Column("user_question", sa.Text(), nullable=False),
        sa.Column("assistant_answer", sa.Text(), nullable=False),
        sa.Column(
            "grounding_severity",
            sa.Text(),
            server_default=sa.text("'pass'"),
            nullable=False,
        ),
        sa.Column(
            "produced_obj_ids",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "tool_trace",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "token_usage",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["agent_sessions.session_id"],
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("session_id", "turn_index", name="uq_agent_turns_session_turn"),
        sa.CheckConstraint("turn_index >= 1", name="ck_agent_turns_turn_index"),
    )

    op.create_table(
        "agent_data_objects",
        sa.Column("session_id", sa.Text(), nullable=False),
        sa.Column("obj_id", sa.Text(), nullable=False),
        sa.Column("turn_index", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column(
            "source_kind",
            sa.Text(),
            server_default=sa.text("'warehouse'"),
            nullable=False,
        ),
        sa.Column("domain_code", sa.Text(), nullable=True),
        sa.Column("datasource_code", sa.Text(), nullable=True),
        sa.Column("sql", sa.Text(), nullable=False),
        sa.Column(
            "columns_meta",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("row_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("is_truncated", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("lane", sa.Text(), server_default=sa.text("'green'"), nullable=False),
        sa.Column(
            "yellow_reasons",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("parquet_uri", sa.Text(), nullable=True),
        sa.Column(
            "parent_obj_ids",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "referenced_tables",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "watermark_snapshot",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("access_scope_hash", sa.Text(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("invalidated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("session_id", "obj_id", name="pk_agent_data_objects"),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["agent_sessions.session_id"],
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "source_kind IN ('warehouse', 'duckdb')",
            name="ck_agent_data_objects_source_kind",
        ),
        sa.CheckConstraint("lane IN ('green', 'yellow')", name="ck_agent_data_objects_lane"),
    )
    op.create_index(
        "ix_agent_data_objects_expires_at",
        "agent_data_objects",
        ["expires_at"],
    )
    op.create_index(
        "ix_agent_data_objects_session_created",
        "agent_data_objects",
        ["session_id", "created_at"],
    )


def downgrade() -> None:
    """Drop agent_data_objects, agent_turns, and agent_sessions cleanly."""
    op.drop_index("ix_agent_data_objects_session_created", table_name="agent_data_objects")
    op.drop_index("ix_agent_data_objects_expires_at", table_name="agent_data_objects")
    op.drop_table("agent_data_objects")
    op.drop_table("agent_turns")
    op.drop_index("ix_agent_sessions_actor_updated", table_name="agent_sessions")
    op.drop_table("agent_sessions")
