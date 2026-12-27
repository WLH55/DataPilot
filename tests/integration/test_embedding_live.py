"""Optional live OpenAI-compatible embedding integration test."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import create_async_engine

from datapilot.db.tables import (
    EMBEDDING_DIMENSIONS,
    normalize_psycopg_url,
    semantic_active_releases,
    semantic_assets,
    semantic_domain_releases,
    semantic_embeddings,
)
from datapilot.llm import EmbeddingConfig, OpenAIEmbeddingClient
from datapilot.semantic.assets import AssetType, DomainAsset
from datapilot.semantic.store import SemanticAssetStore

REPO_ROOT = Path(__file__).resolve().parents[2]
_SMOKE_DOMAIN = "live_embed_smoke"


@pytest.mark.integration
async def test_live_openai_compatible_embedding_roundtrip() -> None:
    """Verify real Embedding API endpoint returns valid 1024-dim vectors (and syncs to PG)."""
    config = EmbeddingConfig.from_env(required=False)
    if config is None:
        pytest.skip("DATAPILOT_EMBED_* env vars not set; skipping live embedding integration test")

    async with OpenAIEmbeddingClient(config) as embedder:
        vectors = await embedder.embed_texts(["广告消耗美元花费", "用户留存率统计"])
        assert len(vectors) == 2
        assert all(len(vec) == EMBEDDING_DIMENSIONS for vec in vectors)

        db_url = os.environ.get("DATAPILOT_TEST_DATABASE_URL", "").strip()
        if not db_url:
            return

        normalized_url = normalize_psycopg_url(db_url)
        alembic_cfg = Config(str(REPO_ROOT / "alembic.ini"))
        alembic_cfg.set_main_option("sqlalchemy.url", normalized_url)
        command.upgrade(alembic_cfg, "head")

        engine = create_async_engine(normalized_url)
        try:
            store = SemanticAssetStore(engine, embedder=embedder)
            await store.upsert_asset(
                AssetType.DOMAIN,
                DomainAsset(
                    code=_SMOKE_DOMAIN,
                    name="实网向量冒烟模块",
                    description="用于验证真实 Embedding 接口写入 halfvec(1024)",
                ),
                actor="integration-test",
            )
            snap = await store.publish(_SMOKE_DOMAIN, actor="integration-test")
            assert snap.embedding_sync is not None
            assert snap.embedding_sync.status == "synced"
            assert snap.embedding_sync.embedded_count + snap.embedding_sync.unchanged_count >= 1

            async with engine.connect() as conn:
                row = (
                    (
                        await conn.execute(
                            select(semantic_embeddings.c.model_name).where(
                                semantic_embeddings.c.domain_code == _SMOKE_DOMAIN,
                                semantic_embeddings.c.asset_type == "domain",
                            )
                        )
                    )
                    .scalars()
                    .one()
                )
                assert row == embedder.model_name
        finally:
            async with engine.begin() as conn:
                await conn.execute(
                    delete(semantic_embeddings).where(
                        semantic_embeddings.c.domain_code == _SMOKE_DOMAIN
                    )
                )
                await conn.execute(
                    delete(semantic_active_releases).where(
                        semantic_active_releases.c.domain_code == _SMOKE_DOMAIN
                    )
                )
                await conn.execute(
                    delete(semantic_domain_releases).where(
                        semantic_domain_releases.c.domain_code == _SMOKE_DOMAIN
                    )
                )
                await conn.execute(
                    delete(semantic_assets).where(semantic_assets.c.domain_code == _SMOKE_DOMAIN)
                )
            await engine.dispose()
