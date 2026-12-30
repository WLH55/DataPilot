"""Online hybrid semantic retrieval, single-domain locking, drift isolation, and book-flipping."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import OrderedDict, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal

import sqlglot
from sqlalchemy import and_, or_, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlglot import exp

from datapilot.core.errors import NotFoundError
from datapilot.db.tables import (
    semantic_active_releases,
    semantic_domain_releases,
    semantic_drift_issues,
    semantic_embeddings,
    warehouse_table_states,
)
from datapilot.llm.embedding import EmbeddingClient, EmbeddingError
from datapilot.semantic.assets import (
    AssetType,
    ColumnAsset,
    CompositeMetricAsset,
    DomainAsset,
    JoinAsset,
    MetricAsset,
    RuleAsset,
    SingleMetricAsset,
    TableAsset,
    ValueAnchorAsset,
    VerifiedQueryAsset,
    compute_asset_key,
)
from datapilot.semantic.bm25 import (
    BM25Index,
    MatchedValueAnchor,
    match_value_anchors,
    normalize_lookup_text,
    rrf_fuse,
)
from datapilot.semantic.embeddings import extract_release_embedding_documents
from datapilot.semantic.join_graph import JoinPathsResult, LocalJoinGraph
from datapilot.semantic.release import ReleasePackage, parse_release_package

RetrievalStatus = Literal["ok", "needs_clarification", "no_access"]
RetrievalMode = Literal["hybrid", "bm25_only"]
_DocKey = tuple[AssetType, str]

__all__ = [
    "AccessScope",
    "BlockedAssetNotice",
    "DomainCandidate",
    "MetricCatalogItem",
    "RetrievalConfig",
    "RetrievalMode",
    "RetrievalResult",
    "RetrievalStatus",
    "SemanticRetriever",
    "SmallModuleCatalog",
    "TableCatalogItem",
    "TableDetailView",
    "TableExpandResult",
    "VisibilityWhitelist",
    "compute_access_scope_hash",
]


@dataclass(frozen=True, slots=True)
class AccessScope:
    """Caller-supplied Gate-1/Gate-2 permission scope; PII columns are always stripped."""

    allowed_table_refs: frozenset[str] | None = None
    can_view_masked: bool = True
    can_view_confidential: bool = False
    rls_filters: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    rls_bypass: bool = False

    def allows_table(self, table_ref: str) -> bool:
        """Return True when the caller is authorized to see table_ref."""
        if self.allowed_table_refs is None:
            return True
        return table_ref in self.allowed_table_refs

    def allows_column(self, col: ColumnAsset) -> bool:
        """Return True when column privacy is permitted under Gate-1 policy."""
        if col.privacy == "pii":
            return False
        if col.privacy == "confidential":
            return self.can_view_confidential
        if col.privacy == "masked":
            return self.can_view_masked
        return True

    def rls_values_for(self, dimension: str) -> tuple[str, ...] | None:
        """Return non-empty allowed RLS values for dimension, or None if missing/empty."""
        dim_cf = dimension.strip().casefold()
        if not dim_cf:
            return None
        merged: list[str] = []
        seen: set[str] = set()
        for key, raw_values in self.rls_filters.items():
            if key.strip().casefold() != dim_cf:
                continue
            for val in raw_values:
                cleaned = str(val).strip()
                if cleaned and cleaned not in seen:
                    seen.add(cleaned)
                    merged.append(cleaned)
        return tuple(merged) if merged else None


def compute_access_scope_hash(scope: AccessScope) -> str:
    """Compute a deterministic SHA-256 fingerprint for an AccessScope."""
    norm_rls: dict[str, list[str]] = {}
    for key, raw_values in scope.rls_filters.items():
        dim = key.strip().casefold()
        if not dim:
            continue
        bucket = norm_rls.setdefault(dim, [])
        for val in raw_values:
            cleaned = str(val).strip()
            if cleaned and cleaned not in bucket:
                bucket.append(cleaned)
    canonical_rls = {dim: sorted(vals) for dim, vals in sorted(norm_rls.items()) if vals}
    payload = {
        "allowed_table_refs": (
            sorted(scope.allowed_table_refs) if scope.allowed_table_refs is not None else None
        ),
        "can_view_masked": bool(scope.can_view_masked),
        "can_view_confidential": bool(scope.can_view_confidential),
        "rls_filters": canonical_rls,
        "rls_bypass": bool(scope.rls_bypass),
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class VisibilityWhitelist:
    """Deterministic table/column whitelist handed to downstream SQL AST guardrails."""

    allowed_tables: tuple[str, ...] = ()
    allowed_columns_by_table: dict[str, tuple[str, ...]] = field(default_factory=dict)
    masked_columns_by_table: dict[str, tuple[str, ...]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class BlockedAssetNotice:
    """Incompatible schema-drift notice kept separate so AI refuses honestly instead of guessing."""

    asset_type: AssetType
    asset_key: str
    table_ref: str
    column_name: str | None
    drift_kind: str
    detail: str


@dataclass(frozen=True, slots=True)
class TableCatalogItem:
    """One-line table summary included in small-module catalogs."""

    table_ref: str
    name: str
    grain: str | None = None


@dataclass(frozen=True, slots=True)
class MetricCatalogItem:
    """One-line metric summary included in small-module catalogs."""

    code: str
    name: str
    unit: str | None = None


@dataclass(frozen=True, slots=True)
class SmallModuleCatalog:
    """Compact full-module directory emitted when visible healthy tables <= threshold."""

    tables: tuple[TableCatalogItem, ...]
    metrics: tuple[MetricCatalogItem, ...]


@dataclass(frozen=True, slots=True)
class TableDetailView:
    """Expanded table metadata with Gate-1 filtered columns and latest watermark date."""

    table: TableAsset
    columns: tuple[ColumnAsset, ...]
    watermark_date: str | None = None
    matched_columns: tuple[str, ...] = ()
    rls_columns: tuple[ColumnAsset, ...] = field(default=(), repr=False)


@dataclass(frozen=True, slots=True)
class DomainCandidate:
    """Candidate report module returned when user clarification is required."""

    domain_code: str
    name: str
    description: str
    score: float
    matched_highlights: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class RetrievalConfig:
    """Tunable funnel quotas, thresholds, and cache sizing for SemanticRetriever."""

    candidate_pool_size: int = 30
    rrf_k: int = 60
    top_k_metrics: int = 8
    top_k_tables: int = 6
    top_k_rules: int = 5
    top_k_verified_queries: int = 3
    min_vector_cosine_sim: float = 0.25
    verified_query_min_cosine_sim: float = 0.35
    small_module_table_limit: int = 25
    domain_clear_lead_ratio: float = 1.35
    default_join_hops: int = 2
    fallback_join_max_hops: int = 5
    fallback_join_max_paths: int = 5
    bm25_cache_max_entries: int = 32


@dataclass(frozen=True, slots=True)
class RetrievalResult:
    """Structured context payload returned by retrieve_context."""

    status: RetrievalStatus
    retrieval_mode: RetrievalMode
    warnings: tuple[str, ...] = ()
    domain: DomainAsset | None = None
    release_id: int | None = None
    release_version: int | None = None
    clarification_candidates: tuple[DomainCandidate, ...] = ()
    metrics: tuple[MetricAsset, ...] = ()
    tables: tuple[TableDetailView, ...] = ()
    joins: tuple[JoinAsset, ...] = ()
    fallback_join_paths: tuple[JoinPathsResult, ...] = ()
    value_anchors: tuple[MatchedValueAnchor, ...] = ()
    rules: tuple[RuleAsset, ...] = ()
    verified_queries: tuple[VerifiedQueryAsset, ...] = ()
    blocked_assets: tuple[BlockedAssetNotice, ...] = ()
    catalog: SmallModuleCatalog | None = None
    visibility_whitelist: VisibilityWhitelist = field(default_factory=VisibilityWhitelist)


@dataclass(frozen=True, slots=True)
class TableExpandResult:
    """Full table inspection payload returned by expand_table (book-flipping)."""

    domain_code: str
    release_version: int
    table_view: TableDetailView
    value_anchors: tuple[ValueAnchorAsset, ...]
    rules: tuple[RuleAsset, ...]
    direct_joins: tuple[JoinAsset, ...]
    blocked_assets: tuple[BlockedAssetNotice, ...]
    visibility_whitelist: VisibilityWhitelist


@dataclass(frozen=True, slots=True)
class _ActiveReleaseRecord:
    domain_code: str
    release_id: int
    version: int
    package: ReleasePackage


@dataclass(frozen=True, slots=True)
class _ScopedDomainAssets:
    domain: DomainAsset
    tables: dict[str, TableAsset]
    columns_by_table: dict[str, tuple[ColumnAsset, ...]]
    rls_columns_by_table: dict[str, tuple[ColumnAsset, ...]]
    value_anchors: tuple[ValueAnchorAsset, ...]
    joins: dict[str, JoinAsset]
    metrics_by_code: dict[str, MetricAsset]
    rules_by_code: dict[str, RuleAsset]
    verified_queries_by_code: dict[str, VerifiedQueryAsset]
    blocked_assets: tuple[BlockedAssetNotice, ...]
    blocked_table_refs: frozenset[str]
    allowed_doc_keys: frozenset[_DocKey]
    asset_display_names: dict[_DocKey, str]


def _extract_sql_table_names(sql: str) -> set[str]:
    """Best-effort lowercase table names (both full db.tbl and short tbl) from SQL AST."""
    names: set[str] = set()
    try:
        parsed = sqlglot.parse_one(sql, read="mysql")
    except sqlglot.errors.ParseError:
        return names
    for tbl in parsed.find_all(exp.Table):
        short = (tbl.name or "").strip().casefold()
        db = (tbl.db or "").strip().casefold()
        if short:
            names.add(short)
        if db and short:
            names.add(f"{db}.{short}")
    return names


def _table_ref_aliases(table_ref: str) -> set[str]:
    fqn = table_ref.split(":", 1)[-1].strip().casefold()
    short = fqn.split(".")[-1]
    return {fqn, short} if short else {fqn}


def _query_mentions_domain(query: str, domain: DomainAsset) -> bool:
    query_cf = query.casefold()
    query_compact = normalize_lookup_text(query)
    for term in (domain.name, domain.code, *domain.synonyms):
        cleaned = term.strip()
        if not cleaned:
            continue
        compact = normalize_lookup_text(cleaned)
        if not compact:
            continue
        if compact.isascii() and compact.replace("_", "").isalnum():
            if re.search(rf"(?<![a-z0-9_]){re.escape(compact)}(?![a-z0-9_])", query_cf):
                return True
        elif compact in query_compact:
            return True
    return False


def _build_visibility_whitelist(
    table_views: Sequence[TableDetailView],
) -> VisibilityWhitelist:
    allowed_tables = tuple(sorted({tv.table.table_ref for tv in table_views}))
    allowed_cols: dict[str, tuple[str, ...]] = {}
    masked_cols: dict[str, tuple[str, ...]] = {}
    for tv in table_views:
        ref = tv.table.table_ref
        allowed_cols[ref] = tuple(sorted(col.column_name for col in tv.columns))
        masked = tuple(sorted(col.column_name for col in tv.columns if col.privacy == "masked"))
        if masked:
            masked_cols[ref] = masked
    return VisibilityWhitelist(
        allowed_tables=allowed_tables,
        allowed_columns_by_table=allowed_cols,
        masked_columns_by_table=masked_cols,
    )


def _scope_package_assets(
    package: ReleasePackage,
    scope: AccessScope,
    raw_drift_notices: Sequence[BlockedAssetNotice],
) -> _ScopedDomainAssets:
    """Apply Gate-1 AccessScope pruning and Spec 2-B drift isolation over a ReleasePackage."""
    visible_tables = {
        tbl.table_ref: tbl for tbl in package.tables if scope.allows_table(tbl.table_ref)
    }
    visible_table_refs = set(visible_tables)
    hidden_table_aliases: set[str] = set()
    for tbl in package.tables:
        if tbl.table_ref not in visible_table_refs:
            hidden_table_aliases.update(_table_ref_aliases(tbl.table_ref))

    cols_by_table_list: dict[str, list[ColumnAsset]] = defaultdict(list)
    rls_cols_by_table_list: dict[str, list[ColumnAsset]] = defaultdict(list)
    visible_col_pairs: set[tuple[str, str]] = set()
    for col in package.columns:
        if col.table_ref not in visible_table_refs:
            continue
        if col.rls_dimension:
            rls_cols_by_table_list[col.table_ref].append(col)
        if scope.allows_column(col):
            cols_by_table_list[col.table_ref].append(col)
            visible_col_pairs.add((col.table_ref, col.column_name))
    columns_by_table = {
        ref: tuple(sorted(cols, key=lambda c: c.column_name))
        for ref, cols in cols_by_table_list.items()
    }
    rls_columns_by_table = {
        ref: tuple(sorted(cols, key=lambda c: c.column_name))
        for ref, cols in rls_cols_by_table_list.items()
    }

    # Filter drift notices to assets actually belonging to this release and authorized tables.
    release_asset_keys: set[_DocKey] = {
        (AssetType.DOMAIN, compute_asset_key(package.domain)),
        *((AssetType.TABLE, compute_asset_key(t)) for t in package.tables),
        *((AssetType.COLUMN, compute_asset_key(c)) for c in package.columns),
        *((AssetType.JOIN, compute_asset_key(j)) for j in package.joins),
        *((AssetType.METRIC, compute_asset_key(m)) for m in package.metrics),
        *((AssetType.RULE, compute_asset_key(r)) for r in package.rules),
        *((AssetType.VERIFIED_QUERY, compute_asset_key(vq)) for vq in package.verified_queries),
    }
    scoped_blocked: list[BlockedAssetNotice] = []
    blocked_keys: set[_DocKey] = set()
    blocked_table_refs: set[str] = set()
    for notice in raw_drift_notices:
        if (notice.asset_type, notice.asset_key) not in release_asset_keys:
            continue
        if not scope.allows_table(notice.table_ref):
            continue
        scoped_blocked.append(notice)
        blocked_keys.add((notice.asset_type, notice.asset_key))
        if notice.asset_type is AssetType.TABLE and notice.drift_kind == "table_missing":
            blocked_table_refs.add(notice.table_ref)

    # Filter joins: both endpoints authorized and not marked incompatible.
    visible_joins: dict[str, JoinAsset] = {}
    for join in package.joins:
        jkey = compute_asset_key(join)
        if (AssetType.JOIN, jkey) in blocked_keys:
            continue
        if (
            join.left_table_ref in visible_table_refs
            and join.right_table_ref in visible_table_refs
            and join.left_table_ref not in blocked_table_refs
            and join.right_table_ref not in blocked_table_refs
        ):
            visible_joins[jkey] = join

    # Filter metrics: first single-table metrics, then fixed-point composite metrics.
    single_metrics: dict[str, SingleMetricAsset] = {}
    composite_candidates: list[CompositeMetricAsset] = []
    for metric in package.metrics:
        mkey = compute_asset_key(metric)
        if (AssetType.METRIC, mkey) in blocked_keys:
            continue
        if isinstance(metric, SingleMetricAsset):
            kept_routes = [
                route
                for route in metric.routes
                if route.table_ref in visible_table_refs
                and route.table_ref not in blocked_table_refs
            ]
            if kept_routes:
                single_metrics[metric.code] = metric.model_copy(update={"routes": kept_routes})
        else:
            composite_candidates.append(metric)

    visible_metrics: dict[str, MetricAsset] = dict(single_metrics)
    changed = True
    while changed:
        changed = False
        for comp in composite_candidates:
            if comp.code in visible_metrics:
                continue
            tables_ok = all(
                ref in visible_table_refs and ref not in blocked_table_refs
                for ref in comp.depends_on_tables
            )
            deps_ok = all(dep_code in visible_metrics for dep_code in comp.depends_on_metrics)
            if tables_ok and deps_ok:
                visible_metrics[comp.code] = comp
                changed = True

    # Filter rules: keep unbound rules or rules with at least one authorized target.
    visible_rules: dict[str, RuleAsset] = {}
    for rule in package.rules:
        rkey = compute_asset_key(rule)
        if (AssetType.RULE, rkey) in blocked_keys:
            continue
        had_bindings = bool(rule.bound_table_refs or rule.bound_metric_codes)
        kept_tables = [ref for ref in rule.bound_table_refs if ref in visible_table_refs]
        kept_metrics = [code for code in rule.bound_metric_codes if code in visible_metrics]
        if had_bindings and not kept_tables and not kept_metrics:
            continue
        visible_rules[rule.code] = rule.model_copy(
            update={"bound_table_refs": kept_tables, "bound_metric_codes": kept_metrics}
        )

    # Filter verified queries: drop blocked queries and queries referencing hidden tables.
    visible_vqs: dict[str, VerifiedQueryAsset] = {}
    for vq in package.verified_queries:
        vkey = compute_asset_key(vq)
        if (AssetType.VERIFIED_QUERY, vkey) in blocked_keys:
            continue
        if hidden_table_aliases:
            referenced = _extract_sql_table_names(vq.sql)
            if referenced & hidden_table_aliases:
                continue
        visible_vqs[vq.code] = vq

    # Filter value anchors to authorized non-hidden columns.
    visible_anchors = tuple(
        anchor
        for anchor in package.value_anchors
        if (anchor.table_ref, anchor.column_name) in visible_col_pairs
        and anchor.table_ref not in blocked_table_refs
    )

    # Build allowed_doc_keys and display names for scoring & clarification highlights.
    allowed_doc_keys: set[_DocKey] = {(AssetType.DOMAIN, compute_asset_key(package.domain))}
    display_names: dict[_DocKey, str] = {
        (AssetType.DOMAIN, compute_asset_key(package.domain)): package.domain.name
    }
    for tbl in visible_tables.values():
        if tbl.table_ref in blocked_table_refs:
            continue
        dk = (AssetType.TABLE, compute_asset_key(tbl))
        allowed_doc_keys.add(dk)
        display_names[dk] = f"表:{tbl.name}"
    for cols in columns_by_table.values():
        for col in cols:
            if col.table_ref in blocked_table_refs:
                continue
            dk = (AssetType.COLUMN, compute_asset_key(col))
            allowed_doc_keys.add(dk)
            display_names[dk] = f"列:{col.name}"
    for metric in visible_metrics.values():
        dk = (AssetType.METRIC, compute_asset_key(metric))
        allowed_doc_keys.add(dk)
        display_names[dk] = f"指标:{metric.name}"
    for rule in visible_rules.values():
        dk = (AssetType.RULE, compute_asset_key(rule))
        allowed_doc_keys.add(dk)
        display_names[dk] = f"规则:{rule.name}"
    for vq in visible_vqs.values():
        dk = (AssetType.VERIFIED_QUERY, compute_asset_key(vq))
        allowed_doc_keys.add(dk)
        display_names[dk] = f"案例:{vq.question}"

    return _ScopedDomainAssets(
        domain=package.domain,
        tables=visible_tables,
        columns_by_table=columns_by_table,
        rls_columns_by_table=rls_columns_by_table,
        value_anchors=visible_anchors,
        joins=visible_joins,
        metrics_by_code=visible_metrics,
        rules_by_code=visible_rules,
        verified_queries_by_code=visible_vqs,
        blocked_assets=tuple(scoped_blocked),
        blocked_table_refs=frozenset(blocked_table_refs),
        allowed_doc_keys=frozenset(allowed_doc_keys),
        asset_display_names=display_names,
    )


class SemanticRetriever:
    """Online hybrid semantic retriever with single-domain isolation and book-flipping."""

    def __init__(
        self,
        engine: AsyncEngine,
        *,
        embedder: EmbeddingClient | None = None,
        config: RetrievalConfig | None = None,
    ) -> None:
        self._engine = engine
        self._embedder = embedder
        self._config = config if config is not None else RetrievalConfig()
        self._bm25_cache: OrderedDict[tuple[str, int], BM25Index[_DocKey]] = OrderedDict()

    def _get_or_build_bm25(self, release: _ActiveReleaseRecord) -> BM25Index[_DocKey]:
        cache_key = (release.domain_code, release.release_id)
        cached = self._bm25_cache.get(cache_key)
        if cached is not None:
            self._bm25_cache.move_to_end(cache_key)
            return cached
        docs = extract_release_embedding_documents(release.package)
        index: BM25Index[_DocKey] = BM25Index(
            [((doc.asset_type, doc.asset_key), doc.search_text) for doc in docs]
        )
        self._bm25_cache[cache_key] = index
        while len(self._bm25_cache) > self._config.bm25_cache_max_entries:
            self._bm25_cache.popitem(last=False)
        return index

    async def _load_active_releases(
        self,
        domain_code: str | None = None,
    ) -> list[_ActiveReleaseRecord]:
        stmt = (
            select(
                semantic_active_releases.c.domain_code,
                semantic_active_releases.c.release_id,
                semantic_domain_releases.c.version,
                semantic_domain_releases.c.package,
            )
            .join(
                semantic_domain_releases,
                and_(
                    semantic_active_releases.c.domain_code
                    == semantic_domain_releases.c.domain_code,
                    semantic_active_releases.c.release_id == semantic_domain_releases.c.id,
                ),
            )
            .order_by(semantic_active_releases.c.domain_code)
        )
        if domain_code is not None:
            stmt = stmt.where(semantic_active_releases.c.domain_code == domain_code)
        async with self._engine.connect() as conn:
            rows = (await conn.execute(stmt)).mappings().all()
        return [
            _ActiveReleaseRecord(
                domain_code=str(row["domain_code"]),
                release_id=int(row["release_id"]),
                version=int(row["version"]),
                package=parse_release_package(row["package"]),
            )
            for row in rows
        ]

    async def _load_incompatible_drifts(
        self,
        domain_code: str,
    ) -> list[BlockedAssetNotice]:
        stmt = (
            select(
                semantic_drift_issues.c.asset_type,
                semantic_drift_issues.c.asset_key,
                semantic_drift_issues.c.table_ref,
                semantic_drift_issues.c.column_name,
                semantic_drift_issues.c.drift_kind,
                semantic_drift_issues.c.detail,
            )
            .where(
                semantic_drift_issues.c.status == "incompatible",
                or_(
                    semantic_drift_issues.c.domain_code == domain_code,
                    semantic_drift_issues.c.domain_code.is_(None),
                ),
            )
            .order_by(
                semantic_drift_issues.c.asset_type,
                semantic_drift_issues.c.asset_key,
                semantic_drift_issues.c.table_ref,
            )
        )
        async with self._engine.connect() as conn:
            rows = (await conn.execute(stmt)).mappings().all()
        return [
            BlockedAssetNotice(
                asset_type=AssetType(str(row["asset_type"])),
                asset_key=str(row["asset_key"]),
                table_ref=str(row["table_ref"]),
                column_name=str(row["column_name"]) if row["column_name"] is not None else None,
                drift_kind=str(row["drift_kind"]),
                detail=str(row["detail"]),
            )
            for row in rows
        ]

    async def _load_watermarks(self, table_refs: Sequence[str]) -> dict[str, str | None]:
        unique_refs = sorted(set(table_refs))
        if not unique_refs:
            return {}
        stmt = select(
            warehouse_table_states.c.table_ref,
            warehouse_table_states.c.watermark_date,
        ).where(warehouse_table_states.c.table_ref.in_(unique_refs))
        async with self._engine.connect() as conn:
            rows = (await conn.execute(stmt)).mappings().all()
        return {
            str(row["table_ref"]): (
                str(row["watermark_date"]) if row["watermark_date"] is not None else None
            )
            for row in rows
        }

    async def _embed_query_once(
        self,
        query: str,
    ) -> tuple[list[float] | None, str | None, str | None]:
        """Embed user query once; returns (vector, model_name, warning_or_none)."""
        if self._embedder is None:
            return None, None, "未配置 Embedding 服务，已降级为纯 BM25 检索"
        try:
            vectors = await self._embedder.embed_texts([query])
            if len(vectors) != 1:
                return None, None, "Embedding 返回条数异常，已降级为纯 BM25 检索"
            return vectors[0], self._embedder.model_name.strip(), None
        except (EmbeddingError, ValueError) as exc:
            return None, None, f"Embedding 接口不可用，已降级为纯 BM25 检索: {exc}"

    async def _vector_search_domains(
        self,
        domain_codes: Sequence[str],
        model_name: str,
        query_vec: Sequence[float],
        *,
        limit: int,
        exclude_domain_rows: bool,
    ) -> tuple[list[tuple[str, _DocKey, float]], bool, str | None]:
        """Run pgvector halfvec cosine search with iterative scan; fail-open on SQL errors."""
        dist_expr = semantic_embeddings.c.embedding.cosine_distance(list(query_vec)).label(
            "distance"
        )
        where_clauses = [
            semantic_embeddings.c.domain_code.in_(list(domain_codes)),
            semantic_embeddings.c.model_name == model_name,
        ]
        if exclude_domain_rows:
            where_clauses.append(semantic_embeddings.c.asset_type != AssetType.DOMAIN.value)
        stmt = (
            select(
                semantic_embeddings.c.domain_code,
                semantic_embeddings.c.asset_type,
                semantic_embeddings.c.asset_key,
                dist_expr,
            )
            .where(*where_clauses)
            .order_by(dist_expr.asc(), semantic_embeddings.c.id.asc())
            .limit(limit)
        )
        try:
            async with self._engine.begin() as conn:
                try:
                    async with conn.begin_nested():
                        await conn.execute(text("SET LOCAL hnsw.iterative_scan = relaxed_order"))
                except SQLAlchemyError:
                    # Older pgvector instances without iterative_scan roll back savepoint cleanly.
                    pass
                rows = (await conn.execute(stmt)).mappings().all()
        except SQLAlchemyError as exc:
            return [], False, f"向量检索查询失败，已降级为纯 BM25 检索: {exc}"

        if not rows:
            return [], False, f"当前模块尚未同步模型 {model_name} 的向量，已降级为纯 BM25 检索"

        min_sim = self._config.min_vector_cosine_sim
        hits: list[tuple[str, _DocKey, float]] = []
        for row in rows:
            raw_dist = row["distance"]
            if raw_dist is None:
                continue
            dist = float(raw_dist)
            if not math.isfinite(dist):
                continue
            sim = 1.0 - dist
            if sim < min_sim:
                continue
            hits.append(
                (
                    str(row["domain_code"]),
                    (AssetType(str(row["asset_type"])), str(row["asset_key"])),
                    sim,
                )
            )
        return hits, True, None

    async def _resolve_target_domain(
        self,
        query: str,
        *,
        domain_code: str | None,
        scope: AccessScope,
        query_vec: Sequence[float] | None,
        model_name: str | None,
        warnings: list[str],
    ) -> tuple[_ActiveReleaseRecord | None, _ScopedDomainAssets | None, RetrievalResult | None]:
        """Resolve a single target module or return clarification/no_access result."""
        if domain_code is not None:
            releases = await self._load_active_releases(domain_code)
            if not releases:
                raise NotFoundError(f"active release not found: {domain_code}")
            rel = releases[0]
            drifts = await self._load_incompatible_drifts(rel.domain_code)
            scoped = _scope_package_assets(rel.package, scope, drifts)
            if rel.package.tables and not scoped.tables:
                return (
                    None,
                    None,
                    RetrievalResult(
                        status="no_access",
                        retrieval_mode="bm25_only",
                        warnings=(f"当前权限下无法访问模块 {domain_code} 的任何数据表",),
                        domain=rel.package.domain,
                        release_id=rel.release_id,
                        release_version=rel.version,
                    ),
                )
            return rel, scoped, None

        all_releases = await self._load_active_releases()
        accessible: list[tuple[_ActiveReleaseRecord, _ScopedDomainAssets]] = []
        for rel in all_releases:
            drifts = await self._load_incompatible_drifts(rel.domain_code)
            scoped = _scope_package_assets(rel.package, scope, drifts)
            if rel.package.tables and not scoped.tables:
                continue
            accessible.append((rel, scoped))

        if not accessible:
            return (
                None,
                None,
                RetrievalResult(
                    status="no_access",
                    retrieval_mode="bm25_only",
                    warnings=("当前无有权访问的已发布报表模块",),
                ),
            )

        if len(accessible) == 1:
            return accessible[0][0], accessible[0][1], None

        # Step 1: exact mention of module name / code / synonym.
        exact_hits = [
            (rel, scoped)
            for rel, scoped in accessible
            if _query_mentions_domain(query, rel.package.domain)
        ]
        if len(exact_hits) == 1:
            return exact_hits[0][0], exact_hits[0][1], None
        if len(exact_hits) >= 2:
            candidates = tuple(
                DomainCandidate(
                    domain_code=rel.domain_code,
                    name=rel.package.domain.name,
                    description=rel.package.domain.description,
                    score=1.0,
                    matched_highlights=(f"问句提及模块:{rel.package.domain.name}",),
                )
                for rel, _scoped in exact_hits
            )
            return (
                None,
                None,
                RetrievalResult(
                    status="needs_clarification",
                    retrieval_mode="hybrid" if query_vec is not None else "bm25_only",
                    warnings=(
                        *warnings,
                        "问句同时提及多个报表模块，请确认要查询哪一个（跨模块对比需分模块各查一次）",
                    ),
                    clarification_candidates=candidates,
                ),
            )

        # Step 2: cross-module hybrid scoring using normalized relevance magnitudes
        # (avoids RRF k=60 rank compression flattening large relevance gaps across domains).
        bm25_raw_by_item: dict[tuple[str, AssetType, str], float] = {}
        anchor_bonus: dict[str, float] = {}
        anchor_highlights: dict[str, list[str]] = defaultdict(list)
        scoped_by_code = {rel.domain_code: (rel, scoped) for rel, scoped in accessible}

        for rel, scoped in accessible:
            bm25 = self._get_or_build_bm25(rel)
            hits = bm25.search(query, top_k=5, allowed_keys=scoped.allowed_doc_keys)
            for (atype, akey), score in hits:
                bm25_raw_by_item[(rel.domain_code, atype, akey)] = score
            anchors = match_value_anchors(query, scoped.value_anchors)
            if anchors:
                anchor_bonus[rel.domain_code] = 0.35
                for anc in anchors[:2]:
                    anchor_highlights[rel.domain_code].append(f"编码:{anc.matched_term}")

        max_bm25 = max(bm25_raw_by_item.values(), default=0.0)
        vec_sim_by_item: dict[tuple[str, AssetType, str], float] = {}
        used_vector = False
        if query_vec is not None and model_name is not None:
            accessible_codes = [rel.domain_code for rel, _ in accessible]
            async with self._engine.connect() as conn:
                synced_codes = {
                    str(code)
                    for code in (
                        await conn.execute(
                            select(semantic_embeddings.c.domain_code)
                            .distinct()
                            .where(
                                semantic_embeddings.c.domain_code.in_(accessible_codes),
                                semantic_embeddings.c.model_name == model_name,
                            )
                        )
                    )
                    .scalars()
                    .all()
                }
            if synced_codes == set(accessible_codes):
                vec_hits, ok, vec_warn = await self._vector_search_domains(
                    accessible_codes,
                    model_name,
                    query_vec,
                    limit=max(self._config.candidate_pool_size * 2, 60),
                    exclude_domain_rows=False,
                )
                if ok:
                    used_vector = True
                    for dcode, dkey, sim in vec_hits:
                        entry = scoped_by_code.get(dcode)
                        if entry is not None and dkey in entry[1].allowed_doc_keys:
                            vec_sim_by_item[(dcode, dkey[0], dkey[1])] = sim
                elif vec_warn:
                    warnings.append(vec_warn)
            else:
                warnings.append(
                    f"部分模块尚未同步模型 {model_name} 的向量，模块裁决已降级为纯 BM25"
                )

        all_hit_items = set(bm25_raw_by_item) | set(vec_sim_by_item)
        per_domain_items: dict[str, list[tuple[float, AssetType, str]]] = defaultdict(list)
        for dcode, atype, akey in all_hit_items:
            bm25_norm = (
                bm25_raw_by_item.get((dcode, atype, akey), 0.0) / max_bm25 if max_bm25 > 0 else 0.0
            )
            vec_sim = vec_sim_by_item.get((dcode, atype, akey), 0.0)
            combined = bm25_norm + vec_sim
            if combined > 0.0:
                per_domain_items[dcode].append((combined, atype, akey))

        scored_domains: list[
            tuple[float, _ActiveReleaseRecord, _ScopedDomainAssets, list[str]]
        ] = []
        for rel, scoped in accessible:
            ranked_items = sorted(
                per_domain_items.get(rel.domain_code, ()),
                key=lambda item: (-item[0], item[1].value, item[2]),
            )[:3]
            if ranked_items:
                top_score = ranked_items[0][0]
                secondary = sum(item[0] for item in ranked_items[1:3]) * 0.15
                base_score = top_score + secondary
            else:
                base_score = 0.0
            total = base_score + anchor_bonus.get(rel.domain_code, 0.0)
            highlights: list[str] = []
            for _sc, atype, akey in ranked_items:
                label = scoped.asset_display_names.get((atype, akey), akey)
                if label not in highlights:
                    highlights.append(label)
            for ah in anchor_highlights.get(rel.domain_code, ()):
                if ah not in highlights:
                    highlights.append(ah)
            scored_domains.append((total, rel, scoped, highlights[:3]))

        scored_domains.sort(key=lambda item: (-item[0], item[1].domain_code))
        top1_score, top1_rel, top1_scoped, _ = scored_domains[0]
        top2_score = scored_domains[1][0]

        if top1_score > 0.0 and (
            top2_score <= 0.0 or top1_score >= self._config.domain_clear_lead_ratio * top2_score
        ):
            return top1_rel, top1_scoped, None

        positive = [item for item in scored_domains if item[0] > 0.0]
        candidate_pool = positive[:5] if positive else scored_domains[:5]
        candidates = tuple(
            DomainCandidate(
                domain_code=rel.domain_code,
                name=rel.package.domain.name,
                description=rel.package.domain.description,
                score=round(score, 6),
                matched_highlights=tuple(highlights),
            )
            for score, rel, _scoped, highlights in candidate_pool
        )
        return (
            None,
            None,
            RetrievalResult(
                status="needs_clarification",
                retrieval_mode="hybrid" if used_vector else "bm25_only",
                warnings=tuple(warnings),
                clarification_candidates=candidates,
            ),
        )

    async def retrieve_context(
        self,
        query: str,
        *,
        domain_code: str | None = None,
        access_scope: AccessScope | None = None,
    ) -> RetrievalResult:
        """Lock a single module and return hybrid-retrieved context, joins, catalog, & whitelist."""
        cleaned_query = query.strip()
        if not cleaned_query:
            raise ValueError("query must not be empty")
        scope = access_scope if access_scope is not None else AccessScope()
        warnings: list[str] = []

        query_vec, model_name, embed_warn = await self._embed_query_once(cleaned_query)
        if embed_warn:
            warnings.append(embed_warn)

        release, scoped, early_result = await self._resolve_target_domain(
            cleaned_query,
            domain_code=domain_code,
            scope=scope,
            query_vec=query_vec,
            model_name=model_name,
            warnings=warnings,
        )
        if early_result is not None:
            return early_result
        assert release is not None and scoped is not None

        cfg = self._config
        # Restrict within-domain ranking to non-domain assets.
        searchable_keys = frozenset(
            dk for dk in scoped.allowed_doc_keys if dk[0] is not AssetType.DOMAIN
        )

        # Arm B: in-process BM25.
        bm25 = self._get_or_build_bm25(release)
        bm25_hits = bm25.search(
            cleaned_query,
            top_k=cfg.candidate_pool_size,
            allowed_keys=searchable_keys,
        )
        bm25_keys = [key for key, _ in bm25_hits]
        bm25_hit_set = set(bm25_keys)

        # Arm A: pgvector halfvec cosine distance (fail-open to bm25_only).
        vec_keys: list[_DocKey] = []
        vec_sim_map: dict[_DocKey, float] = {}
        retrieval_mode: RetrievalMode = "bm25_only"
        if query_vec is not None and model_name is not None:
            fetch_limit = (
                max(cfg.candidate_pool_size * 2, 60)
                if scope.allowed_table_refs is not None
                else cfg.candidate_pool_size
            )
            vec_hits, ok, vec_warn = await self._vector_search_domains(
                [release.domain_code],
                model_name,
                query_vec,
                limit=fetch_limit,
                exclude_domain_rows=True,
            )
            if ok:
                retrieval_mode = "hybrid"
                for _dcode, dkey, sim in vec_hits:
                    if dkey in searchable_keys:
                        vec_keys.append(dkey)
                        vec_sim_map[dkey] = sim
                        if len(vec_keys) >= cfg.candidate_pool_size:
                            break
            elif vec_warn and vec_warn not in warnings:
                warnings.append(vec_warn)

        # Arm C: static ValueAnchor dictionary match (<1ms).
        matched_anchors = match_value_anchors(cleaned_query, scoped.value_anchors)

        # RRF fusion of Arm A + Arm B.
        fused = (
            rrf_fuse(vec_keys, bm25_keys, k=cfg.rrf_k)
            if retrieval_mode == "hybrid"
            else rrf_fuse(bm25_keys, k=cfg.rrf_k)
        )

        # Stage 2: per-type Top-K funnel.
        selected_metric_codes: list[str] = []
        selected_table_refs: list[str] = []
        selected_rule_codes: list[str] = []
        selected_vq_codes: list[str] = []
        matched_cols_by_table: dict[str, list[str]] = defaultdict(list)

        for (atype, akey), _score in fused:
            if atype is AssetType.METRIC:
                code = akey.split("|", 1)[-1]
                if (
                    code in scoped.metrics_by_code
                    and code not in selected_metric_codes
                    and len(selected_metric_codes) < cfg.top_k_metrics
                ):
                    selected_metric_codes.append(code)
            elif atype is AssetType.TABLE:
                if (
                    akey in scoped.tables
                    and akey not in scoped.blocked_table_refs
                    and akey not in selected_table_refs
                    and len(selected_table_refs) < cfg.top_k_tables
                ):
                    selected_table_refs.append(akey)
            elif atype is AssetType.COLUMN:
                table_ref, col_name = akey.split("|", 1)
                if table_ref in scoped.tables and table_ref not in scoped.blocked_table_refs:
                    if col_name not in matched_cols_by_table[table_ref]:
                        matched_cols_by_table[table_ref].append(col_name)
                    if (
                        table_ref not in selected_table_refs
                        and len(selected_table_refs) < cfg.top_k_tables
                    ):
                        selected_table_refs.append(table_ref)
            elif atype is AssetType.RULE:
                code = akey.split("|", 1)[-1]
                if (
                    code in scoped.rules_by_code
                    and code not in selected_rule_codes
                    and len(selected_rule_codes) < cfg.top_k_rules
                ):
                    selected_rule_codes.append(code)
            elif atype is AssetType.VERIFIED_QUERY:
                code = akey.split("|", 1)[-1]
                if (
                    code not in scoped.verified_queries_by_code
                    or code in selected_vq_codes
                    or len(selected_vq_codes) >= cfg.top_k_verified_queries
                ):
                    continue
                # Avoid forcing irrelevant SQL examples when BM25 missed & cosine is weak.
                dkey = (atype, akey)
                if (
                    dkey not in bm25_hit_set
                    and vec_sim_map.get(dkey, 0.0) < cfg.verified_query_min_cosine_sim
                ):
                    continue
                selected_vq_codes.append(code)

        # Deterministic closure 1: tables from matched ValueAnchors.
        for anc in matched_anchors:
            if (
                anc.table_ref in scoped.tables
                and anc.table_ref not in scoped.blocked_table_refs
                and anc.table_ref not in selected_table_refs
            ):
                selected_table_refs.append(anc.table_ref)

        # Deterministic closure 2: recursive composite metric dependencies + all route tables.
        metric_queue = list(selected_metric_codes)
        seen_metrics = set(selected_metric_codes)
        while metric_queue:
            mcode = metric_queue.pop(0)
            metric = scoped.metrics_by_code.get(mcode)
            if metric is None:
                continue
            if isinstance(metric, SingleMetricAsset):
                for route in metric.routes:
                    if (
                        route.table_ref in scoped.tables
                        and route.table_ref not in selected_table_refs
                    ):
                        selected_table_refs.append(route.table_ref)
            else:
                for ref in metric.depends_on_tables:
                    if ref in scoped.tables and ref not in selected_table_refs:
                        selected_table_refs.append(ref)
                for dep_code in metric.depends_on_metrics:
                    if dep_code in scoped.metrics_by_code and dep_code not in seen_metrics:
                        seen_metrics.add(dep_code)
                        selected_metric_codes.append(dep_code)
                        metric_queue.append(dep_code)

        # Deterministic closure 3: local join graph (2-hop + <=5-hop fallback).
        graph = LocalJoinGraph(list(scoped.joins.values()))
        subgraph = graph.collect_local_subgraph(
            selected_table_refs,
            default_hops=cfg.default_join_hops,
            fallback_max_hops=cfg.fallback_join_max_hops,
            fallback_max_paths=cfg.fallback_join_max_paths,
        )
        # Ensure bridge tables along fallback paths are included in detailed table views.
        for path_res in subgraph.fallback_paths:
            for path in path_res.paths:
                for ref in path.tables:
                    if ref in scoped.tables and ref not in selected_table_refs:
                        selected_table_refs.append(ref)

        # Deterministic closure 4: rules bound to selected tables or selected metrics.
        selected_table_set = set(selected_table_refs)
        selected_metric_set = set(selected_metric_codes)
        for rule in sorted(scoped.rules_by_code.values(), key=lambda r: r.code):
            if rule.code in selected_rule_codes:
                continue
            if (set(rule.bound_table_refs) & selected_table_set) or (
                set(rule.bound_metric_codes) & selected_metric_set
            ):
                selected_rule_codes.append(rule.code)

        # Load watermarks for selected tables.
        watermarks = await self._load_watermarks(selected_table_refs)
        table_views = tuple(
            TableDetailView(
                table=scoped.tables[ref],
                columns=scoped.columns_by_table.get(ref, ()),
                watermark_date=watermarks.get(ref),
                matched_columns=tuple(matched_cols_by_table.get(ref, ())),
                rls_columns=scoped.rls_columns_by_table.get(ref, ()),
            )
            for ref in selected_table_refs
            if ref in scoped.tables
        )

        # Adaptive two-level disclosure: small module attaches full 1-line catalog.
        healthy_tables = [
            tbl
            for ref, tbl in sorted(scoped.tables.items())
            if ref not in scoped.blocked_table_refs
        ]
        catalog: SmallModuleCatalog | None = None
        if len(healthy_tables) <= cfg.small_module_table_limit:
            catalog = SmallModuleCatalog(
                tables=tuple(
                    TableCatalogItem(
                        table_ref=tbl.table_ref,
                        name=tbl.name,
                        grain=tbl.grain,
                    )
                    for tbl in healthy_tables
                ),
                metrics=tuple(
                    MetricCatalogItem(
                        code=m.code,
                        name=m.name,
                        unit=m.unit,
                    )
                    for _, m in sorted(scoped.metrics_by_code.items())
                ),
            )

        return RetrievalResult(
            status="ok",
            retrieval_mode=retrieval_mode,
            warnings=tuple(warnings),
            domain=scoped.domain,
            release_id=release.release_id,
            release_version=release.version,
            metrics=tuple(scoped.metrics_by_code[c] for c in selected_metric_codes),
            tables=table_views,
            joins=subgraph.edges,
            fallback_join_paths=subgraph.fallback_paths,
            value_anchors=tuple(matched_anchors),
            rules=tuple(scoped.rules_by_code[c] for c in selected_rule_codes),
            verified_queries=tuple(scoped.verified_queries_by_code[c] for c in selected_vq_codes),
            blocked_assets=scoped.blocked_assets,
            catalog=catalog,
            visibility_whitelist=_build_visibility_whitelist(table_views),
        )

    async def expand_table(
        self,
        domain_code: str,
        table_ref: str,
        *,
        access_scope: AccessScope | None = None,
    ) -> TableExpandResult:
        """Book-flipping tool: expand one authorized table's full details and 1-hop joins."""
        scope = access_scope if access_scope is not None else AccessScope()
        releases = await self._load_active_releases(domain_code)
        if not releases:
            raise NotFoundError(f"active release not found: {domain_code}")
        release = releases[0]
        drifts = await self._load_incompatible_drifts(domain_code)
        scoped = _scope_package_assets(release.package, scope, drifts)

        table = scoped.tables.get(table_ref)
        if table is None:
            raise NotFoundError(f"table not available in module {domain_code}: {table_ref}")

        watermarks = await self._load_watermarks([table_ref])
        table_view = TableDetailView(
            table=table,
            columns=scoped.columns_by_table.get(table_ref, ()),
            watermark_date=watermarks.get(table_ref),
            rls_columns=scoped.rls_columns_by_table.get(table_ref, ()),
        )
        anchors = tuple(anc for anc in scoped.value_anchors if anc.table_ref == table_ref)
        rules = tuple(
            rule
            for rule in sorted(scoped.rules_by_code.values(), key=lambda r: r.code)
            if table_ref in rule.bound_table_refs
        )
        graph = LocalJoinGraph(list(scoped.joins.values()))
        direct_joins = graph.direct_edges(table_ref)
        related_blocked = tuple(
            notice for notice in scoped.blocked_assets if notice.table_ref == table_ref
        )
        return TableExpandResult(
            domain_code=domain_code,
            release_version=release.version,
            table_view=table_view,
            value_anchors=anchors,
            rules=rules,
            direct_joins=direct_joins,
            blocked_assets=related_blocked,
            visibility_whitelist=_build_visibility_whitelist([table_view]),
        )

    async def find_join_paths(
        self,
        domain_code: str,
        from_table: str,
        to_table: str,
        *,
        max_hops: int = 5,
        max_paths: int = 5,
        offset: int = 0,
        access_scope: AccessScope | None = None,
    ) -> JoinPathsResult:
        """Book-flipping tool: enumerate paginated legal join paths between two tables."""
        scope = access_scope if access_scope is not None else AccessScope()
        releases = await self._load_active_releases(domain_code)
        if not releases:
            raise NotFoundError(f"active release not found: {domain_code}")
        release = releases[0]
        drifts = await self._load_incompatible_drifts(domain_code)
        scoped = _scope_package_assets(release.package, scope, drifts)

        if from_table not in scoped.tables:
            raise NotFoundError(f"table not available in module {domain_code}: {from_table}")
        if to_table not in scoped.tables:
            raise NotFoundError(f"table not available in module {domain_code}: {to_table}")

        graph = LocalJoinGraph(list(scoped.joins.values()))
        return graph.find_paths(
            from_table,
            to_table,
            max_hops=max_hops,
            max_paths=max_paths,
            offset=offset,
        )
