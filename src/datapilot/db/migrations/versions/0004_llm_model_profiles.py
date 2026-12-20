"""Add reusable encrypted llm_model_profiles registry and profile_id role binding FK.

Revision ID: 0004_llm_model_profiles
Revises: 0003_governance_and_llm_config
Create Date: 2026-12-20 09:30:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004_llm_model_profiles"
down_revision: str | None = "0003_governance_and_llm_config"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "llm_model_profiles",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("name", sa.Text(), nullable=False, unique=True),
        sa.Column("model_type", sa.Text(), nullable=False),
        sa.Column("base_url", sa.Text(), nullable=False),
        sa.Column("encrypted_api_key", sa.Text(), nullable=True),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("timeout_sec", sa.Float(), nullable=True),
        sa.Column("max_retries", sa.Integer(), nullable=True),
        sa.Column("description", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("created_by", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("updated_by", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_index("ix_llm_model_profiles_model_type", "llm_model_profiles", ["model_type"])

    op.add_column("llm_model_configs", sa.Column("profile_id", sa.Text(), nullable=True))
    op.create_foreign_key(
        "fk_llm_model_configs_profile_id",
        "llm_model_configs",
        "llm_model_profiles",
        ["profile_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index("ix_llm_model_configs_profile_id", "llm_model_configs", ["profile_id"])


def downgrade() -> None:
    op.drop_index("ix_llm_model_configs_profile_id", table_name="llm_model_configs")
    op.drop_constraint("fk_llm_model_configs_profile_id", "llm_model_configs", type_="foreignkey")
    op.drop_column("llm_model_configs", "profile_id")
    op.drop_index("ix_llm_model_profiles_model_type", table_name="llm_model_profiles")
    op.drop_table("llm_model_profiles")
