"""Enable pgvector and create semantic_embeddings table with halfvec(1024) HNSW index."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import HALFVEC

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Enable pgvector extension and create semantic_embeddings table and indexes."""
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.create_table(
        "semantic_embeddings",
        sa.Column("id", sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column("domain_code", sa.Text(), nullable=False),
        sa.Column("asset_type", sa.Text(), nullable=False),
        sa.Column("asset_key", sa.Text(), nullable=False),
        sa.Column("search_text", sa.Text(), nullable=False),
        sa.Column("content_hash", sa.Text(), nullable=False),
        sa.Column("model_name", sa.Text(), nullable=False),
        sa.Column("embedding", HALFVEC(1024), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "domain_code",
            "asset_type",
            "asset_key",
            name="uq_semantic_embeddings_domain_type_key",
        ),
        sa.CheckConstraint(
            "asset_type IN ('domain', 'table', 'column', 'metric', 'rule', 'verified_query')",
            name="ck_semantic_embeddings_asset_type",
        ),
    )
    op.create_index(
        "ix_semantic_embeddings_model_hash",
        "semantic_embeddings",
        ["model_name", "content_hash"],
    )
    op.create_index(
        "ix_semantic_embeddings_domain_type",
        "semantic_embeddings",
        ["domain_code", "asset_type"],
    )
    op.create_index(
        "ix_semantic_embeddings_hnsw",
        "semantic_embeddings",
        ["embedding"],
        postgresql_using="hnsw",
        postgresql_ops={"embedding": "halfvec_cosine_ops"},
    )


def downgrade() -> None:
    """Drop semantic_embeddings table and indexes without dropping shared vector extension."""
    op.drop_index("ix_semantic_embeddings_hnsw", table_name="semantic_embeddings")
    op.drop_index("ix_semantic_embeddings_domain_type", table_name="semantic_embeddings")
    op.drop_index("ix_semantic_embeddings_model_hash", table_name="semantic_embeddings")
    op.drop_table("semantic_embeddings")
