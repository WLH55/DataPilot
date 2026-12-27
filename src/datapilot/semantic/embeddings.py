"""Canonical 6-asset search text hashing and incremental pgvector synchronization."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import delete, func, select, tuple_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncEngine

from datapilot.db.tables import (
    EMBEDDING_DIMENSIONS,
    semantic_active_releases,
    semantic_domain_releases,
    semantic_embeddings,
)
from datapilot.llm.embedding import EmbeddingClient, EmbeddingError, validate_embedding_vector
from datapilot.semantic.assets import (
    AssetType,
    ColumnAsset,
    CompositeMetricAsset,
    DomainAsset,
    JoinAsset,
    RuleAsset,
    SemanticAsset,
    SingleMetricAsset,
    TableAsset,
    ValueAnchorAsset,
    VerifiedQueryAsset,
    asset_type_of,
    compute_asset_key,
)
from datapilot.semantic.release import ReleasePackage, parse_release_package

EMBEDDABLE_ASSET_TYPES = frozenset(
    {
        AssetType.DOMAIN,
        AssetType.TABLE,
        AssetType.COLUMN,
        AssetType.METRIC,
        AssetType.RULE,
        AssetType.VERIFIED_QUERY,
    }
)

EmbeddingSyncStatus = Literal["synced", "skipped", "failed"]

_UPSERT_CHUNK_SIZE = 200
_DELETE_CHUNK_SIZE = 500
_HASH_QUERY_CHUNK_SIZE = 1000

__all__ = [
    "EMBEDDABLE_ASSET_TYPES",
    "EmbeddingDocument",
    "EmbeddingSyncResult",
    "EmbeddingSyncStatus",
    "build_asset_search_text",
    "compute_content_hash",
    "extract_release_embedding_documents",
    "rebuild_all_embeddings",
    "sync_domain_embeddings",
]


@dataclass(frozen=True, slots=True)
class EmbeddingDocument:
    """Single publish-scoped semantic asset text ready for fingerprinting and embedding."""

    domain_code: str
    asset_type: AssetType
    asset_key: str
    search_text: str
    content_hash: str


@dataclass(frozen=True, slots=True)
class EmbeddingSyncResult:
    """Outcome summary returned by incremental sync, rebuild, or publish/rollback hooks."""

    domain_code: str
    status: EmbeddingSyncStatus
    model_name: str | None = None
    embedded_count: int = 0
    api_text_count: int = 0
    reused_count: int = 0
    unchanged_count: int = 0
    deleted_count: int = 0
    error: str | None = None
    stale_skipped: bool = False


def _collapse_ws(value: str | None) -> str:
    if not value:
        return ""
    return " ".join(value.split())


def _dedupe_synonyms(synonyms: Sequence[str]) -> str:
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw in synonyms:
        item = _collapse_ws(raw)
        if not item:
            continue
        key = item.casefold()
        if key not in seen:
            seen.add(key)
            cleaned.append(item)
    return ", ".join(cleaned)


def _join_parts(*parts: str) -> str:
    return " | ".join(part for part in parts if part)


def build_asset_search_text(asset: SemanticAsset) -> str | None:
    """Build canonical retrieval text for an embeddable semantic asset, or None to exclude."""
    if isinstance(asset, (ValueAnchorAsset, JoinAsset)):
        return None
    if isinstance(asset, DomainAsset):
        return _join_parts(
            _collapse_ws(asset.name),
            asset.code,
            _dedupe_synonyms(asset.synonyms),
            _collapse_ws(asset.description),
        )
    if isinstance(asset, TableAsset):
        return _join_parts(
            _collapse_ws(asset.name),
            asset.table_fqn,
            _dedupe_synonyms(asset.synonyms),
            _collapse_ws(asset.grain),
            _collapse_ws(asset.description),
        )
    if isinstance(asset, ColumnAsset):
        if asset.privacy == "pii":
            return None
        return _join_parts(
            _collapse_ws(asset.name),
            asset.column_name,
            _dedupe_synonyms(asset.synonyms),
            _collapse_ws(asset.description),
        )
    if isinstance(asset, SingleMetricAsset):
        return _join_parts(
            _collapse_ws(asset.name),
            asset.code,
            _dedupe_synonyms(asset.synonyms),
            _collapse_ws(asset.description),
        )
    if isinstance(asset, CompositeMetricAsset):
        return _join_parts(
            _collapse_ws(asset.name),
            asset.code,
            _dedupe_synonyms(asset.synonyms),
            _collapse_ws(asset.description),
            _collapse_ws(asset.algorithm),
        )
    if isinstance(asset, RuleAsset):
        return _join_parts(
            _collapse_ws(asset.name),
            asset.code,
            _dedupe_synonyms(asset.synonyms),
            _collapse_ws(asset.description),
        )
    if isinstance(asset, VerifiedQueryAsset):
        return _join_parts(
            _collapse_ws(asset.question),
            _collapse_ws(asset.note),
        )
    return None


def compute_content_hash(search_text: str) -> str:
    """Compute canonical lowercase SHA-256 hex digest for search_text."""
    return hashlib.sha256(search_text.encode("utf-8")).hexdigest()


def extract_release_embedding_documents(package: ReleasePackage) -> list[EmbeddingDocument]:
    """Extract deterministically sorted embeddable documents from a ReleasePackage."""
    domain_code = package.domain.code
    candidates: list[SemanticAsset] = [
        package.domain,
        *package.tables,
        *package.columns,
        *package.metrics,
        *package.rules,
        *package.verified_queries,
    ]
    docs: list[EmbeddingDocument] = []
    for asset in candidates:
        search_text = build_asset_search_text(asset)
        if not search_text:
            continue
        docs.append(
            EmbeddingDocument(
                domain_code=domain_code,
                asset_type=asset_type_of(asset),
                asset_key=compute_asset_key(asset),
                search_text=search_text,
                content_hash=compute_content_hash(search_text),
            )
        )
    docs.sort(key=lambda item: (item.asset_type.value, item.asset_key))
    return docs


def _normalize_db_vector(raw: Any) -> list[float]:
    to_list = getattr(raw, "to_list", None)
    seq: Sequence[Any] = to_list() if callable(to_list) else raw
    return validate_embedding_vector(seq, expected_dim=EMBEDDING_DIMENSIONS)


async def sync_domain_embeddings(
    engine: AsyncEngine,
    domain_code: str,
    package: ReleasePackage,
    embedder: EmbeddingClient,
    *,
    force_rebuild: bool = False,
    expected_release_id: int | None = None,
    in_run_cache: dict[str, list[float]] | None = None,
) -> EmbeddingSyncResult:
    """Incrementally sync or force-rebuild semantic_embeddings for one published module."""
    if embedder.dimensions != EMBEDDING_DIMENSIONS:
        raise EmbeddingError(
            f"EmbeddingClient 维度 ({embedder.dimensions}) 与表结构 "
            f"halfvec({EMBEDDING_DIMENSIONS}) 不一致"
        )
    model_name = embedder.model_name.strip()
    if not model_name:
        raise EmbeddingError("EmbeddingClient.model_name 不能为空")

    docs = extract_release_embedding_documents(package)
    desired: dict[tuple[str, str], EmbeddingDocument] = {
        (doc.asset_type.value, doc.asset_key): doc for doc in docs
    }

    async with engine.connect() as conn:
        existing_rows = (
            (
                await conn.execute(
                    select(
                        semantic_embeddings.c.asset_type,
                        semantic_embeddings.c.asset_key,
                        semantic_embeddings.c.model_name,
                        semantic_embeddings.c.content_hash,
                    ).where(semantic_embeddings.c.domain_code == domain_code)
                )
            )
            .mappings()
            .all()
        )
        existing_map: dict[tuple[str, str], tuple[str, str]] = {
            (str(row["asset_type"]), str(row["asset_key"])): (
                str(row["model_name"]),
                str(row["content_hash"]),
            )
            for row in existing_rows
        }

        phase1_to_delete = [key for key in existing_map if key not in desired]
        pending: list[EmbeddingDocument] = []
        unchanged_count = 0
        for key, doc in desired.items():
            if not force_rebuild and existing_map.get(key) == (model_name, doc.content_hash):
                unchanged_count += 1
            else:
                pending.append(doc)

        reused_map: dict[str, list[float]] = {}
        if in_run_cache:
            for doc in pending:
                cached = in_run_cache.get(doc.content_hash)
                if cached is not None:
                    reused_map[doc.content_hash] = cached

        if not force_rebuild and pending:
            candidate_hashes = sorted(
                {doc.content_hash for doc in pending if doc.content_hash not in reused_map}
            )
            for start in range(0, len(candidate_hashes), _HASH_QUERY_CHUNK_SIZE):
                hash_chunk = candidate_hashes[start : start + _HASH_QUERY_CHUNK_SIZE]
                reusable_stmt = (
                    select(
                        semantic_embeddings.c.content_hash,
                        semantic_embeddings.c.embedding,
                    )
                    .distinct(semantic_embeddings.c.content_hash)
                    .where(
                        semantic_embeddings.c.model_name == model_name,
                        semantic_embeddings.c.content_hash.in_(hash_chunk),
                    )
                    .order_by(semantic_embeddings.c.content_hash, semantic_embeddings.c.id.desc())
                )
                reusable_rows = (await conn.execute(reusable_stmt)).mappings().all()
                for row in reusable_rows:
                    reused_map[str(row["content_hash"])] = _normalize_db_vector(row["embedding"])

    if not pending and not phase1_to_delete:
        return EmbeddingSyncResult(
            domain_code=domain_code,
            status="synced",
            model_name=model_name,
            unchanged_count=unchanged_count,
        )

    to_embed_by_hash: dict[str, str] = {}
    for doc in pending:
        if doc.content_hash not in reused_map and doc.content_hash not in to_embed_by_hash:
            to_embed_by_hash[doc.content_hash] = doc.search_text

    computed_map: dict[str, list[float]] = {}
    if to_embed_by_hash:
        hashes = list(to_embed_by_hash.keys())
        texts = [to_embed_by_hash[h] for h in hashes]
        raw_vectors = await embedder.embed_texts(texts)
        if len(raw_vectors) != len(hashes):
            raise EmbeddingError(
                f"EmbeddingClient 返回条数不匹配: 期望 {len(hashes)} 条，实际 {len(raw_vectors)}"
            )
        for digest, raw_vec in zip(hashes, raw_vectors, strict=True):
            validated = validate_embedding_vector(raw_vec, expected_dim=EMBEDDING_DIMENSIONS)
            computed_map[digest] = validated
            if in_run_cache is not None:
                in_run_cache[digest] = validated

    upsert_rows: list[dict[str, Any]] = []
    embedded_count = 0
    reused_count = 0
    for doc in pending:
        if doc.content_hash in reused_map:
            vec = reused_map[doc.content_hash]
            reused_count += 1
        else:
            vec = computed_map[doc.content_hash]
            embedded_count += 1
        upsert_rows.append(
            {
                "domain_code": domain_code,
                "asset_type": doc.asset_type.value,
                "asset_key": doc.asset_key,
                "search_text": doc.search_text,
                "content_hash": doc.content_hash,
                "model_name": model_name,
                "embedding": vec,
            }
        )

    async with engine.begin() as conn:
        current_release_id = await conn.scalar(
            select(semantic_active_releases.c.release_id)
            .where(semantic_active_releases.c.domain_code == domain_code)
            .with_for_update()
        )
        if expected_release_id is not None and current_release_id != expected_release_id:
            return EmbeddingSyncResult(
                domain_code=domain_code,
                status="skipped",
                model_name=model_name,
                stale_skipped=True,
            )

        live_rows = (
            (
                await conn.execute(
                    select(
                        semantic_embeddings.c.asset_type,
                        semantic_embeddings.c.asset_key,
                    ).where(semantic_embeddings.c.domain_code == domain_code)
                )
            )
            .mappings()
            .all()
        )
        live_keys = {(str(row["asset_type"]), str(row["asset_key"])) for row in live_rows}
        live_to_delete = sorted(live_keys - desired.keys())

        for start in range(0, len(live_to_delete), _DELETE_CHUNK_SIZE):
            chunk = live_to_delete[start : start + _DELETE_CHUNK_SIZE]
            await conn.execute(
                delete(semantic_embeddings).where(
                    semantic_embeddings.c.domain_code == domain_code,
                    tuple_(
                        semantic_embeddings.c.asset_type,
                        semantic_embeddings.c.asset_key,
                    ).in_(chunk),
                )
            )

        for start in range(0, len(upsert_rows), _UPSERT_CHUNK_SIZE):
            batch_rows = upsert_rows[start : start + _UPSERT_CHUNK_SIZE]
            stmt = pg_insert(semantic_embeddings).values(batch_rows)
            stmt = stmt.on_conflict_do_update(
                index_elements=["domain_code", "asset_type", "asset_key"],
                set_={
                    "search_text": stmt.excluded.search_text,
                    "content_hash": stmt.excluded.content_hash,
                    "model_name": stmt.excluded.model_name,
                    "embedding": stmt.excluded.embedding,
                    "updated_at": func.now(),
                },
            )
            await conn.execute(stmt)

    return EmbeddingSyncResult(
        domain_code=domain_code,
        status="synced",
        model_name=model_name,
        embedded_count=embedded_count,
        api_text_count=len(to_embed_by_hash),
        reused_count=reused_count,
        unchanged_count=unchanged_count,
        deleted_count=len(live_to_delete),
    )


async def _load_active_domain_package(
    engine: AsyncEngine,
    domain_code: str,
) -> tuple[int, ReleasePackage] | None:
    async with engine.connect() as conn:
        row = (
            (
                await conn.execute(
                    select(
                        semantic_active_releases.c.release_id,
                        semantic_domain_releases.c.package,
                    )
                    .join(
                        semantic_domain_releases,
                        (
                            semantic_active_releases.c.domain_code
                            == semantic_domain_releases.c.domain_code
                        )
                        & (semantic_active_releases.c.release_id == semantic_domain_releases.c.id),
                    )
                    .where(semantic_active_releases.c.domain_code == domain_code)
                )
            )
            .mappings()
            .one_or_none()
        )
    if row is None:
        return None
    return int(row["release_id"]), parse_release_package(row["package"])


async def rebuild_all_embeddings(
    engine: AsyncEngine,
    embedder: EmbeddingClient,
) -> tuple[list[EmbeddingSyncResult], int]:
    """Force-rebuild embeddings for all active published domains and prune orphan domains."""
    async with engine.connect() as conn:
        domain_codes = [
            str(code)
            for code in (
                await conn.execute(
                    select(semantic_active_releases.c.domain_code).order_by(
                        semantic_active_releases.c.domain_code
                    )
                )
            )
            .scalars()
            .all()
        ]

    in_run_cache: dict[str, list[float]] = {}
    results: list[EmbeddingSyncResult] = []
    for domain_code in domain_codes:
        res: EmbeddingSyncResult | None = None
        for _attempt in range(2):
            loaded = await _load_active_domain_package(engine, domain_code)
            if loaded is None:
                res = None
                break
            release_id, package = loaded
            res = await sync_domain_embeddings(
                engine,
                domain_code,
                package,
                embedder,
                force_rebuild=True,
                expected_release_id=release_id,
                in_run_cache=in_run_cache,
            )
            if not res.stale_skipped:
                break
        if res is not None:
            results.append(res)

    async with engine.begin() as conn:
        active_exists = select(semantic_active_releases.c.domain_code).where(
            semantic_active_releases.c.domain_code == semantic_embeddings.c.domain_code
        )
        delete_result = await conn.execute(
            delete(semantic_embeddings).where(~active_exists.exists())
        )
        orphan_deleted = int(delete_result.rowcount or 0)

    return results, orphan_deleted
