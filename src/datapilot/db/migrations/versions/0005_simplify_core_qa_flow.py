"""Drop obsolete department governance, preferences, skills, and semantic_events tables.

Revision ID: 0005_simplify_core_qa_flow
Revises: 0004_llm_model_profiles
Create Date: 2026-12-20 12:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0005_simplify_core_qa_flow"
down_revision: str | None = "0004_llm_model_profiles"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(sa.text("DROP TABLE IF EXISTS department_table_grants"))
    op.execute(sa.text("DROP TABLE IF EXISTS department_invitations"))
    op.execute(sa.text("DROP TABLE IF EXISTS department_members"))
    op.execute(sa.text("DROP TABLE IF EXISTS departments"))
    op.execute(sa.text("DROP TABLE IF EXISTS user_preferences"))
    op.execute(sa.text("DROP TABLE IF EXISTS skills"))
    op.execute(sa.text("DROP TABLE IF EXISTS semantic_events"))
    op.execute(sa.text("DROP INDEX IF EXISTS ix_roles_dept_id"))
    op.execute(sa.text("ALTER TABLE roles DROP COLUMN IF EXISTS dept_id"))


def downgrade() -> None:
    op.add_column("roles", sa.Column("dept_id", sa.Text(), nullable=True))
    op.create_index("ix_roles_dept_id", "roles", ["dept_id"])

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
        "departments",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("dept_key", sa.Text(), nullable=False, unique=True),
        sa.Column("display_name", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("created_by", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_table(
        "department_members",
        sa.Column(
            "dept_id",
            sa.Text(),
            sa.ForeignKey("departments.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "user_id",
            sa.Text(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("member_role", sa.Text(), nullable=False, server_default=sa.text("'member'")),
        sa.Column(
            "joined_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_index("ix_department_members_user_id", "department_members", ["user_id"])

    op.create_table(
        "department_invitations",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column(
            "dept_id",
            sa.Text(),
            sa.ForeignKey("departments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("code", sa.Text(), nullable=False, unique=True),
        sa.Column("created_by", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("max_uses", sa.Integer(), nullable=True),
        sa.Column("used_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_index("ix_department_invitations_dept_id", "department_invitations", ["dept_id"])

    op.create_table(
        "department_table_grants",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column(
            "dept_id",
            sa.Text(),
            sa.ForeignKey("departments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("table_fqn", sa.Text(), nullable=False),
        sa.Column(
            "allowed_columns",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "pii_columns",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "allow_all_columns",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("dept_id", "table_fqn", name="uq_department_table_grants_dept_table"),
    )
    op.create_index("ix_department_table_grants_dept_id", "department_table_grants", ["dept_id"])
