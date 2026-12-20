"""Add two-tier department governance, invitations, ceilings, and encrypted LLM model configs.

Revision ID: 0003_governance_and_llm_config
Revises: 0002_auth_rbac_and_workbench
Create Date: 2026-12-20 03:45:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0003_governance_and_llm_config"
down_revision: str | None = "0002_auth_rbac_and_workbench"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("roles", sa.Column("dept_id", sa.Text(), nullable=True))
    op.create_index("ix_roles_dept_id", "roles", ["dept_id"])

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
        sa.Column(
            "member_role",
            sa.Text(),
            nullable=False,
            server_default=sa.text("'member'"),
        ),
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

    op.create_table(
        "llm_model_configs",
        sa.Column("role_key", sa.Text(), primary_key=True),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("base_url", sa.Text(), nullable=True),
        sa.Column("encrypted_api_key", sa.Text(), nullable=True),
        sa.Column("model", sa.Text(), nullable=True),
        sa.Column("timeout_sec", sa.Float(), nullable=True),
        sa.Column("max_retries", sa.Integer(), nullable=True),
        sa.Column("updated_by", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )

    # Normalize pre-existing mixed-case/padded users.dept_id so FK/equality checks align.
    op.execute(
        sa.text(
            """
            UPDATE users
            SET dept_id = LOWER(TRIM(dept_id))
            WHERE TRIM(dept_id) <> '' AND dept_id <> LOWER(TRIM(dept_id))
            """
        )
    )

    # Backfill existing non-empty users.dept_id values into first-class departments and memberships.
    op.execute(
        sa.text(
            """
            INSERT INTO departments (id, dept_key, display_name, description, created_by)
            SELECT DISTINCT
                LOWER(TRIM(dept_id)) AS id,
                LOWER(TRIM(dept_id)) AS dept_key,
                TRIM(dept_id) AS display_name,
                'Migrated department' AS description,
                'migration_0003' AS created_by
            FROM users
            WHERE TRIM(dept_id) <> ''
            ON CONFLICT (dept_key) DO NOTHING
            """
        )
    )
    op.execute(
        sa.text(
            """
            INSERT INTO department_members (dept_id, user_id, member_role)
            SELECT
                d.id,
                u.id,
                CASE WHEN u.is_admin THEN 'owner' ELSE 'member' END
            FROM users u
            JOIN departments d ON d.dept_key = LOWER(TRIM(u.dept_id))
            WHERE TRIM(u.dept_id) <> ''
            ON CONFLICT (dept_id, user_id) DO NOTHING
            """
        )
    )


def downgrade() -> None:
    op.drop_table("llm_model_configs")
    op.drop_index("ix_department_table_grants_dept_id", table_name="department_table_grants")
    op.drop_table("department_table_grants")
    op.drop_index("ix_department_invitations_dept_id", table_name="department_invitations")
    op.drop_table("department_invitations")
    op.drop_index("ix_department_members_user_id", table_name="department_members")
    op.drop_table("department_members")
    op.drop_table("departments")
    op.drop_index("ix_roles_dept_id", table_name="roles")
    op.drop_column("roles", "dept_id")
