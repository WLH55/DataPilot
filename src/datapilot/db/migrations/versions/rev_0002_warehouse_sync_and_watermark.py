"""Create warehouse_datasources and warehouse_table_states tables."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create read-only warehouse datasource config and machine table state tables."""
    op.create_table(
        "warehouse_datasources",
        sa.Column("code", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("engine", sa.Text(), nullable=False),
        sa.Column("host", sa.Text(), nullable=False),
        sa.Column("port", sa.Integer(), nullable=False),
        sa.Column("database_name", sa.Text(), nullable=False),
        sa.Column("username", sa.Text(), nullable=False),
        sa.Column("encrypted_password", sa.Text(), nullable=False),
        sa.Column("options", JSONB(), server_default=sa.text("'{}'::jsonb"), nullable=False),
        sa.Column("status", sa.Text(), server_default=sa.text("'active'"), nullable=False),
        sa.Column("updated_by", sa.Text(), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("code"),
        sa.CheckConstraint("engine IN ('doris', 'mysql')", name="ck_warehouse_datasources_engine"),
        sa.CheckConstraint("port BETWEEN 1 AND 65535", name="ck_warehouse_datasources_port"),
        sa.CheckConstraint(
            "status IN ('active', 'disabled')", name="ck_warehouse_datasources_status"
        ),
    )

    op.create_table(
        "warehouse_table_states",
        sa.Column("table_ref", sa.Text(), nullable=False),
        sa.Column("schema_fingerprint", sa.Text(), nullable=False),
        sa.Column("columns_snapshot", JSONB(), nullable=False),
        sa.Column("key_model", sa.Text(), nullable=True),
        sa.Column("suggested_grain", sa.Text(), nullable=True),
        sa.Column("watermark_date", sa.Text(), nullable=True),
        sa.Column(
            "schema_synced_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("watermark_checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("table_ref"),
    )


def downgrade() -> None:
    """Drop warehouse_table_states and warehouse_datasources tables."""
    op.drop_table("warehouse_table_states")
    op.drop_table("warehouse_datasources")
