"""SQLAlchemy 2.0 Core schema definitions for DataPilot PostgreSQL storage."""

from __future__ import annotations

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKeyConstraint,
    Identity,
    Index,
    Integer,
    MetaData,
    Table,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB

metadata = MetaData()

semantic_assets = Table(
    "semantic_assets",
    metadata,
    Column("id", BigInteger, Identity(), primary_key=True),
    Column("asset_type", Text, nullable=False),
    Column("asset_key", Text, nullable=False),
    Column("domain_code", Text, nullable=True),
    Column("table_ref", Text, nullable=True),
    Column("content", JSONB, nullable=False),
    Column("status", Text, nullable=False, server_default=text("'active'")),
    Column("updated_by", Text, nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    UniqueConstraint("asset_type", "asset_key", name="uq_semantic_assets_type_key"),
    CheckConstraint("status IN ('active', 'disabled')", name="ck_semantic_assets_status"),
    Index("ix_semantic_assets_type_domain", "asset_type", "domain_code"),
    Index("ix_semantic_assets_type_table", "asset_type", "table_ref"),
    Index(
        "ix_semantic_assets_join_left_table",
        text("(content ->> 'left_table_ref')"),
        postgresql_where=text("asset_type = 'join'"),
    ),
    Index(
        "ix_semantic_assets_join_right_table",
        text("(content ->> 'right_table_ref')"),
        postgresql_where=text("asset_type = 'join'"),
    ),
)

semantic_domain_releases = Table(
    "semantic_domain_releases",
    metadata,
    Column("id", BigInteger, Identity(), primary_key=True),
    Column("domain_code", Text, nullable=False),
    Column("version", Integer, nullable=False),
    Column("package", JSONB, nullable=False),
    Column("published_by", Text, nullable=False),
    Column("published_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    UniqueConstraint("domain_code", "version", name="uq_semantic_domain_releases_domain_ver"),
    UniqueConstraint("domain_code", "id", name="uq_semantic_domain_releases_domain_id"),
)

semantic_active_releases = Table(
    "semantic_active_releases",
    metadata,
    Column("domain_code", Text, primary_key=True),
    Column("release_id", BigInteger, nullable=False),
    Column("updated_by", Text, nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    ForeignKeyConstraint(
        ["domain_code", "release_id"],
        ["semantic_domain_releases.domain_code", "semantic_domain_releases.id"],
        name="fk_semantic_active_releases_domain_release",
    ),
)


def normalize_psycopg_url(url: str) -> str:
    """Normalize plain PostgreSQL URLs to use the psycopg3 SQLAlchemy dialect."""
    stripped = url.strip()
    if stripped.startswith("postgresql://"):
        return f"postgresql+psycopg://{stripped.removeprefix('postgresql://')}"
    return stripped
