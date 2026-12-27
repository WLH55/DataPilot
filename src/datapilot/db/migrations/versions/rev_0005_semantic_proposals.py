"""Create semantic_proposals staging table for exploratory asset review."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create semantic_proposals table and status/domain indexes."""
    op.create_table(
        "semantic_proposals",
        sa.Column("id", sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column("domain_code", sa.Text(), nullable=True),
        sa.Column("proposal_type", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("source_sql", sa.Text(), nullable=True),
        sa.Column("rationale", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), server_default=sa.text("'pending'"), nullable=False),
        sa.Column("proposed_by", sa.Text(), nullable=False),
        sa.Column("reviewed_by", sa.Text(), nullable=True),
        sa.Column("review_note", sa.Text(), nullable=True),
        sa.Column("applied_asset_key", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint(
            "proposal_type IN ('metric', 'join', 'rule', 'verified_query')",
            name="ck_semantic_proposals_type",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'approved', 'rejected')",
            name="ck_semantic_proposals_status",
        ),
    )
    op.create_index(
        "ix_semantic_proposals_domain_status",
        "semantic_proposals",
        ["domain_code", "status"],
    )
    op.create_index(
        "ix_semantic_proposals_status_created",
        "semantic_proposals",
        ["status", "created_at"],
    )


def downgrade() -> None:
    """Drop semantic_proposals table and indexes."""
    op.drop_index("ix_semantic_proposals_status_created", table_name="semantic_proposals")
    op.drop_index("ix_semantic_proposals_domain_status", table_name="semantic_proposals")
    op.drop_table("semantic_proposals")
