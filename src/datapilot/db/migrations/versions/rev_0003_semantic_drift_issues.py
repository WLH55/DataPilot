"""Create semantic_drift_issues table for column-level schema drift isolation."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create zero-FK semantic_drift_issues table and active partial unique index."""
    op.create_table(
        "semantic_drift_issues",
        sa.Column("id", sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column("domain_code", sa.Text(), nullable=True),
        sa.Column("asset_type", sa.Text(), nullable=False),
        sa.Column("asset_key", sa.Text(), nullable=False),
        sa.Column("table_ref", sa.Text(), nullable=False),
        sa.Column("column_name", sa.Text(), nullable=True),
        sa.Column("drift_kind", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), server_default=sa.text("'incompatible'"), nullable=False),
        sa.Column("detail", sa.Text(), nullable=False),
        sa.Column(
            "detected_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint(
            "drift_kind IN ('table_missing', 'column_dropped', 'column_type_changed')",
            name="ck_semantic_drift_issues_kind",
        ),
        sa.CheckConstraint(
            "status IN ('incompatible', 'resolved')",
            name="ck_semantic_drift_issues_status",
        ),
    )
    op.create_index(
        "uq_semantic_drift_issues_active",
        "semantic_drift_issues",
        ["asset_type", "asset_key", "table_ref", sa.text("LOWER(COALESCE(column_name, ''))")],
        unique=True,
        postgresql_where=sa.text("status = 'incompatible'"),
    )
    op.create_index(
        "ix_semantic_drift_issues_domain_status",
        "semantic_drift_issues",
        ["domain_code", "status"],
    )


def downgrade() -> None:
    """Drop semantic_drift_issues table and indexes."""
    op.drop_index("ix_semantic_drift_issues_domain_status", table_name="semantic_drift_issues")
    op.drop_index("uq_semantic_drift_issues_active", table_name="semantic_drift_issues")
    op.drop_table("semantic_drift_issues")
