"""Create semantic asset store tables."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create semantic_assets, semantic_domain_releases, and semantic_active_releases."""
    op.create_table(
        "semantic_assets",
        sa.Column("id", sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column("asset_type", sa.Text(), nullable=False),
        sa.Column("asset_key", sa.Text(), nullable=False),
        sa.Column("domain_code", sa.Text(), nullable=True),
        sa.Column("table_ref", sa.Text(), nullable=True),
        sa.Column("content", JSONB(), nullable=False),
        sa.Column("status", sa.Text(), server_default=sa.text("'active'"), nullable=False),
        sa.Column("updated_by", sa.Text(), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("asset_type", "asset_key", name="uq_semantic_assets_type_key"),
        sa.CheckConstraint("status IN ('active', 'disabled')", name="ck_semantic_assets_status"),
    )
    op.create_index(
        "ix_semantic_assets_type_domain",
        "semantic_assets",
        ["asset_type", "domain_code"],
    )
    op.create_index(
        "ix_semantic_assets_type_table",
        "semantic_assets",
        ["asset_type", "table_ref"],
    )
    op.create_index(
        "ix_semantic_assets_join_left_table",
        "semantic_assets",
        [sa.text("(content ->> 'left_table_ref')")],
        postgresql_where=sa.text("asset_type = 'join'"),
    )
    op.create_index(
        "ix_semantic_assets_join_right_table",
        "semantic_assets",
        [sa.text("(content ->> 'right_table_ref')")],
        postgresql_where=sa.text("asset_type = 'join'"),
    )

    op.create_table(
        "semantic_domain_releases",
        sa.Column("id", sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column("domain_code", sa.Text(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("package", JSONB(), nullable=False),
        sa.Column("published_by", sa.Text(), nullable=False),
        sa.Column(
            "published_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "domain_code", "version", name="uq_semantic_domain_releases_domain_ver"
        ),
        sa.UniqueConstraint("domain_code", "id", name="uq_semantic_domain_releases_domain_id"),
    )

    op.create_table(
        "semantic_active_releases",
        sa.Column("domain_code", sa.Text(), nullable=False),
        sa.Column("release_id", sa.BigInteger(), nullable=False),
        sa.Column("updated_by", sa.Text(), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["domain_code", "release_id"],
            ["semantic_domain_releases.domain_code", "semantic_domain_releases.id"],
            name="fk_semantic_active_releases_domain_release",
        ),
        sa.PrimaryKeyConstraint("domain_code"),
    )


def downgrade() -> None:
    """Drop semantic asset store tables in reverse dependency order."""
    op.drop_table("semantic_active_releases")
    op.drop_table("semantic_domain_releases")
    op.drop_index("ix_semantic_assets_join_right_table", table_name="semantic_assets")
    op.drop_index("ix_semantic_assets_join_left_table", table_name="semantic_assets")
    op.drop_index("ix_semantic_assets_type_table", table_name="semantic_assets")
    op.drop_index("ix_semantic_assets_type_domain", table_name="semantic_assets")
    op.drop_table("semantic_assets")
