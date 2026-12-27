"""Offline unit and PostgreSQL 17 tests for Spec 3-B hybrid retrieval and local join routing."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Sequence

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from datapilot.core.errors import NotFoundError
from datapilot.db.tables import (
    EMBEDDING_DIMENSIONS,
    semantic_drift_issues,
    warehouse_table_states,
)
from datapilot.llm import (
    EMBED_API_KEY_ENV,
    EMBED_BASE_URL_ENV,
    EMBED_MODEL_ENV,
    EmbeddingError,
)
from datapilot.semantic import cli as semantic_cli
from datapilot.semantic.assets import (
    AssetType,
    ColumnAsset,
    CompositeMetricAsset,
    DomainAsset,
    JoinAsset,
    JoinCondition,
    MetricRoute,
    RuleAsset,
    SemanticAsset,
    SingleMetricAsset,
    TableAsset,
    ValueAnchorAsset,
    VerifiedQueryAsset,
    asset_type_of,
    compute_asset_key,
)
from datapilot.semantic.bm25 import (
    BM25Index,
    match_value_anchors,
    rrf_fuse,
    suggest_value_anchors,
    tokenize_mixed,
)
from datapilot.semantic.join_graph import LocalJoinGraph
from datapilot.semantic.retriever import AccessScope, RetrievalConfig, SemanticRetriever
from datapilot.semantic.store import SemanticAssetStore


def _basis_vector(bucket: int) -> list[float]:
    vec = [0.001] * EMBEDDING_DIMENSIONS
    vec[bucket % EMBEDDING_DIMENSIONS] = 1.0
    return vec


class _SemanticFakeEmbedder:
    """Deterministic 1024-dim embedder with optional semantic topic buckets for hybrid tests."""

    def __init__(
        self,
        *,
        model_name: str = "hybrid-test-v1",
        topic_buckets: dict[str, int] | None = None,
        fail_with: EmbeddingError | None = None,
    ) -> None:
        self._model_name = model_name
        self._topic_buckets = topic_buckets or {}
        self.fail_with = fail_with
        self.calls: list[list[str]] = []
        self.closed = False

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def dimensions(self) -> int:
        return EMBEDDING_DIMENSIONS

    async def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        if self.fail_with is not None:
            raise self.fail_with
        vectors: list[list[float]] = []
        for text in texts:
            matched_bucket: int | None = None
            for keyword, bucket in self._topic_buckets.items():
                if keyword in text:
                    matched_bucket = bucket
                    break
            if matched_bucket is not None:
                vectors.append(_basis_vector(matched_bucket))
            else:
                digest = hashlib.sha256(f"{self._model_name}:{text}".encode()).digest()
                bucket = 100 + (int.from_bytes(digest[:2], "big") % (EMBEDDING_DIMENSIONS - 100))
                vectors.append(_basis_vector(bucket))
        return vectors

    async def aclose(self) -> None:
        self.closed = True


# ---------------------------------------------------------------------------
# 1. Pure offline BM25, Tokenizer, RRF, and ValueAnchor tests
# ---------------------------------------------------------------------------


def test_tokenize_mixed_bm25_and_rrf() -> None:
    en_tokens = tokenize_mixed("cost_micros adSpendUSD")
    assert "cost_micros" in en_tokens
    assert "cost" in en_tokens
    assert "micros" in en_tokens
    assert "adspendusd" in en_tokens
    assert "spend" in en_tokens
    assert "usd" in en_tokens

    zh_tokens = tokenize_mixed("买量自然量")
    assert "买量" in zh_tokens
    assert "自然" in zh_tokens
    assert "然量" in zh_tokens

    index = BM25Index(
        [
            ("col_cost", "广告原始花费 | cost_micros | 微美元花费"),
            ("rule_organic", "自然量 | organic | 免费流量 | 无投放广告归因"),
            ("tbl_date", "日期维表 | dim_date | 统计日期说明"),
        ]
    )
    assert index.size == 3
    cost_hits = index.search("cost_micros 怎么换算", top_k=5)
    assert cost_hits[0][0] == "col_cost"

    organic_hits = index.search("昨天的买量自然量", top_k=5)
    assert organic_hits[0][0] == "rule_organic"

    restricted = index.search("cost_micros", allowed_keys={"rule_organic", "tbl_date"})
    assert restricted == []

    # RRF: item A ranked #1 + #2 beats BM25-only #1 (B), which beats vector-only #2 (C).
    fused = rrf_fuse(["A", "C", "A"], ["B", "A"], k=60)
    assert [key for key, _ in fused] == ["A", "B", "C"]
    with pytest.raises(ValueError, match="positive"):
        rrf_fuse(["A"], k=0)


def test_value_anchor_exact_match_boundaries_and_difflib_suggestions() -> None:
    anchors = [
        ValueAnchorAsset(
            table_ref="doris_main:tianji_bi.ads_daily",
            column_name="country_code",
            raw_value="US",
            label="美国",
            synonyms=["美区", "US"],
        ),
        ValueAnchorAsset(
            table_ref="doris_main:tianji_bi.ads_daily",
            column_name="asset_type",
            raw_value="2",
            label="视频",
            synonyms=["短视频"],
        ),
    ]

    hits = match_value_anchors("昨天 美区 视频 花费", anchors)
    assert [(h.column_name, h.raw_value, h.matched_term) for h in hits] == [
        ("asset_type", "2", "视频"),
        ("country_code", "US", "美区"),
    ]

    # ASCII word boundary prevents 'US' from matching inside 'focus', while 'US花费' matches.
    assert match_value_anchors("focus on cost", anchors) == []
    us_hits = match_value_anchors("昨天US花费", anchors)
    assert len(us_hits) == 1 and us_hits[0].raw_value == "US"

    # difflib spelling suggestions for close colloquial typo.
    suggestions = suggest_value_anchors("美国区", anchors, limit=2, cutoff=0.6)
    assert len(suggestions) == 1
    assert suggestions[0].raw_value == "US"
    assert suggestions[0].candidate_term in ("美国", "美区")


# ---------------------------------------------------------------------------
# 2. Pure offline LocalJoinGraph tests (2-hop, <=5-hop fallback, pagination)
# ---------------------------------------------------------------------------


def _mk_join(left: str, right: str, *, col: str = "id", note: str = "") -> JoinAsset:
    return JoinAsset(
        left_table_ref=f"doris_main:db.{left}",
        right_table_ref=f"doris_main:db.{right}",
        on=[JoinCondition(left_column=col, right_column=col)],
        cardinality="many_to_one",
        note=note,
    )


def test_local_join_graph_bidirectional_2_hop_meets_in_middle() -> None:
    # 5-table chain A -> B -> C -> D -> E; matched seeds A & E each expand 2 hops and meet at C.
    edges = [
        _mk_join("t_a", "t_b", note="A连B"),
        _mk_join("t_b", "t_c", note="B连C"),
        _mk_join("t_c", "t_d", note="C连D"),
        _mk_join("t_d", "t_e", note="D连E"),
    ]
    graph = LocalJoinGraph(edges)
    sub = graph.collect_local_subgraph(["doris_main:db.t_a", "doris_main:db.t_e"])
    assert len(sub.edges) == 4
    assert sub.fallback_paths == ()
    # Original directed orientation is preserved even when traversed backwards from E.
    d_to_e = next(e for e in sub.edges if e.note == "D连E")
    assert d_to_e.left_table_ref == "doris_main:db.t_d"
    assert d_to_e.right_table_ref == "doris_main:db.t_e"
    assert d_to_e.cardinality == "many_to_one"


def test_local_join_graph_5_hop_fallback_and_pagination() -> None:
    # Build 7 distinct simple paths of length <= 5 between t_a and t_f (using parallel branches
    # and multi-edges with distinct columns/notes).
    edges = [
        # Path 1 (5 hops): a -> b1 -> c1 -> d1 -> e1 -> f
        _mk_join("t_a", "t_b1", col="k1", note="主链1"),
        _mk_join("t_b1", "t_c1", col="k1"),
        _mk_join("t_c1", "t_d1", col="k1"),
        _mk_join("t_d1", "t_e1", col="k1"),
        _mk_join("t_e1", "t_f", col="k1"),
        # 2 parallel edges on e1->f create Path 2 (5 hops)
        _mk_join("t_e1", "t_f", col="k2", note="按结算日关联"),
        # Branch 2 (5 hops, 2x2=4 more paths): a -> b2 -> c2 -> d2 -> e2 -> f
        _mk_join("t_a", "t_b2", col="k1"),
        _mk_join("t_b2", "t_c2", col="k1"),
        _mk_join("t_c2", "t_d2", col="k1"),
        _mk_join("t_d2", "t_e2", col="k1"),
        _mk_join("t_d2", "t_e2", col="k2", note="按创建日关联"),
        _mk_join("t_e2", "t_f", col="k1"),
        _mk_join("t_e2", "t_f", col="k2"),
        # Branch 3 (5 hops, 1 more path -> total 7 paths of length 5):
        _mk_join("t_a", "t_b3", col="k1"),
        _mk_join("t_b3", "t_c3", col="k1"),
        _mk_join("t_c3", "t_d3", col="k1"),
        _mk_join("t_d3", "t_e3", col="k1"),
        _mk_join("t_e3", "t_f", col="k1"),
    ]
    graph = LocalJoinGraph(edges)
    sub = graph.collect_local_subgraph(
        ["doris_main:db.t_a", "doris_main:db.t_f"],
        default_hops=2,
        fallback_max_hops=5,
        fallback_max_paths=5,
    )
    assert len(sub.fallback_paths) == 1
    page1 = sub.fallback_paths[0]
    assert len(page1.paths) == 5
    assert page1.has_more is True
    assert all(p.hops == 5 for p in page1.paths)

    page2 = graph.find_paths(
        "doris_main:db.t_a",
        "doris_main:db.t_f",
        max_hops=5,
        max_paths=5,
        offset=5,
    )
    assert len(page2.paths) == 2
    assert page2.has_more is False


# ---------------------------------------------------------------------------
# 3. PostgreSQL 17 end-to-end hybrid retrieval, locking, drift & AccessScope
# ---------------------------------------------------------------------------


async def _upsert_many(store: SemanticAssetStore, assets: Sequence[SemanticAsset]) -> None:
    for asset in assets:
        await store.upsert_asset(asset_type_of(asset), asset, actor="alice")


async def _seed_two_modules(store: SemanticAssetStore, pg_engine: AsyncEngine) -> None:
    ads_ref = "doris_main:tianji_bi.ads_daily"
    proj_ref = "doris_main:tianji_bi.projects"
    country_ref = "doris_main:tianji_bi.country_info"
    mat_ref = "doris_main:tianji_bi.mv_material"

    await _upsert_many(
        store,
        [
            TableAsset(
                datasource="doris_main",
                table_fqn="tianji_bi.ads_daily",
                name="Google 实时日表",
                description="按天按国家统计广告花费与激活",
                category="business",
                grain="每个国家每个项目每天一行",
                default_filter="is_deleted = 0",
                partition_column="stat_date",
                lookback_days=7,
            ),
            TableAsset(
                datasource="doris_main",
                table_fqn="tianji_bi.projects",
                name="项目字典表",
                description="产品项目维表",
                category="dictionary",
                grain="每个项目一行",
            ),
            TableAsset(
                datasource="doris_main",
                table_fqn="tianji_bi.country_info",
                name="国家信息字典表",
                description="国家二字码与大区维表",
                category="dictionary",
                grain="每个国家一行",
            ),
            TableAsset(
                datasource="doris_main",
                table_fqn="tianji_bi.mv_material",
                name="素材表现汇总表",
                description="视频图片素材曝光点击与花费表现",
                category="business",
                grain="每个素材每天一行",
                partition_column="stat_date",
            ),
            # ads_daily columns (covering all 4 privacy levels)
            ColumnAsset(table_ref=ads_ref, column_name="stat_date", name="统计日期"),
            ColumnAsset(table_ref=ads_ref, column_name="country_code", name="国家二字码"),
            ColumnAsset(table_ref=ads_ref, column_name="project_id", name="项目ID"),
            ColumnAsset(
                table_ref=ads_ref,
                column_name="cost_micros",
                name="广告原始花费",
                conversion_hint="cost_micros / 1000000.0",
                unit="USD",
            ),
            ColumnAsset(table_ref=ads_ref, column_name="revenue_usd", name="订阅收入", unit="USD"),
            ColumnAsset(table_ref=ads_ref, column_name="new_users", name="新增用户数", unit="人"),
            ColumnAsset(
                table_ref=ads_ref,
                column_name="buyer_id",
                name="投手账号",
                privacy="masked",
            ),
            ColumnAsset(
                table_ref=ads_ref,
                column_name="margin_secret",
                name="内部净利底价",
                privacy="confidential",
            ),
            ColumnAsset(
                table_ref=ads_ref,
                column_name="user_phone",
                name="用户手机号",
                privacy="pii",
            ),
            ColumnAsset(table_ref=proj_ref, column_name="id", name="项目主键"),
            ColumnAsset(table_ref=proj_ref, column_name="project_name", name="项目名称"),
            ColumnAsset(table_ref=country_ref, column_name="country_code", name="国家二字码"),
            ColumnAsset(table_ref=country_ref, column_name="region", name="大区"),
            ColumnAsset(table_ref=mat_ref, column_name="stat_date", name="统计日期"),
            ColumnAsset(table_ref=mat_ref, column_name="project_id", name="项目ID"),
            ColumnAsset(table_ref=mat_ref, column_name="asset_type", name="素材类型"),
            ColumnAsset(table_ref=mat_ref, column_name="clicks", name="视频素材点击量"),
            ColumnAsset(table_ref=mat_ref, column_name="impressions", name="视频素材曝光量"),
            ColumnAsset(table_ref=mat_ref, column_name="cost_usd", name="素材广告消耗"),
            # Static Value Anchors
            ValueAnchorAsset(
                table_ref=ads_ref,
                column_name="country_code",
                raw_value="US",
                label="美国",
                synonyms=["美区"],
            ),
            ValueAnchorAsset(
                table_ref=mat_ref,
                column_name="asset_type",
                raw_value="2",
                label="视频",
                synonyms=["短视频"],
            ),
            # Joins
            JoinAsset(
                left_table_ref=ads_ref,
                right_table_ref=proj_ref,
                on=[JoinCondition(left_column="project_id", right_column="id")],
                cardinality="many_to_one",
                note="关联项目信息",
            ),
            JoinAsset(
                left_table_ref=ads_ref,
                right_table_ref=country_ref,
                on=[JoinCondition(left_column="country_code", right_column="country_code")],
                cardinality="many_to_one",
                note="关联国家大区",
            ),
            JoinAsset(
                left_table_ref=mat_ref,
                right_table_ref=proj_ref,
                on=[JoinCondition(left_column="project_id", right_column="id")],
                cardinality="many_to_one",
                note="素材关联项目",
            ),
            # Module 1: realtime
            DomainAsset(
                code="realtime",
                name="实时看板",
                description="当日投放实时消耗、收入与激活监控",
                synonyms=["实时报表"],
                table_refs=[ads_ref, proj_ref, country_ref],
            ),
            SingleMetricAsset(
                domain_code="realtime",
                code="ad_spend",
                name="广告消耗",
                description="Google 广告当日美元消耗",
                synonyms=["买量花费"],
                unit="USD",
                additivity="additive",
                routes=[
                    MetricRoute(
                        table_ref=ads_ref,
                        expression="SUM(cost_micros) / 1000000.0",
                        dimensions=["stat_date", "country_code", "project_id"],
                        note="日汇总快表",
                    )
                ],
            ),
            SingleMetricAsset(
                domain_code="realtime",
                code="new_users",
                name="新增用户数",
                description="当日激活新用户总数",
                unit="人",
                additivity="additive",
                routes=[
                    MetricRoute(
                        table_ref=ads_ref,
                        expression="SUM(new_users)",
                        dimensions=["stat_date", "country_code"],
                    )
                ],
            ),
            CompositeMetricAsset(
                domain_code="realtime",
                code="roas",
                name="广告回本率",
                description="订阅收入除以广告消耗",
                synonyms=["ROAS"],
                unit="ratio_0_1",
                additivity="non_additive",
                depends_on_tables=[ads_ref],
                depends_on_metrics=["ad_spend"],
                algorithm="总订阅收入除以广告消耗",
                reference_sql="SELECT SUM(revenue_usd) / NULLIF(SUM(cost_micros)/1e6, 0) FROM ads",
            ),
            RuleAsset(
                domain_code="realtime",
                code="attribution_lag",
                name="归因未成熟提醒",
                description="近7天消耗与转化归因可能持续微调",
                bound_table_refs=[ads_ref],
            ),
            VerifiedQueryAsset(
                domain_code="realtime",
                code="daily_project_spend",
                question="按项目统计昨天美区广告消耗",
                sql=(
                    "SELECT p.project_name, SUM(a.cost_micros)/1e6 "
                    "FROM tianji_bi.ads_daily a JOIN tianji_bi.projects p "
                    "ON a.project_id = p.id WHERE a.country_code = 'US' GROUP BY 1"
                ),
                note="连项目字典表查消耗",
            ),
            # Module 2: asset
            DomainAsset(
                code="asset",
                name="素材分析",
                description="视频图片创意素材点击率与花费表现分析",
                synonyms=["素材模块"],
                table_refs=[mat_ref, proj_ref],
            ),
            SingleMetricAsset(
                domain_code="asset",
                code="ad_spend",
                name="广告消耗",
                description="素材维度广告消耗美元",
                synonyms=["买量花费"],
                unit="USD",
                additivity="additive",
                routes=[
                    MetricRoute(
                        table_ref=mat_ref,
                        expression="SUM(cost_usd)",
                        dimensions=["stat_date", "asset_type"],
                    )
                ],
            ),
            SingleMetricAsset(
                domain_code="asset",
                code="video_ctr",
                name="视频素材点击率",
                description="视频创意素材点击量除以曝光量",
                synonyms=["素材CTR"],
                unit="ratio_0_1",
                additivity="non_additive",
                routes=[
                    MetricRoute(
                        table_ref=mat_ref,
                        expression="SUM(clicks) / NULLIF(SUM(impressions), 0)",
                        dimensions=["stat_date", "asset_type"],
                    )
                ],
            ),
        ],
    )

    # Seed watermarks in warehouse_table_states (uninitialized sentinel = watermark-only row).
    async with pg_engine.begin() as conn:
        await conn.execute(
            warehouse_table_states.insert().values(
                table_ref=ads_ref,
                schema_fingerprint="uninitialized",
                columns_snapshot=[],
                watermark_date="2026-12-26",
            )
        )


async def test_hybrid_retrieval_degradation_and_domain_locking(pg_engine: AsyncEngine) -> None:
    # Topic bucket 7 aligns colloquial "烧了多少银子" with "广告消耗" (0 BM25 overlap!).
    embedder = _SemanticFakeEmbedder(
        model_name="hybrid-v1",
        topic_buckets={
            "广告消耗": 7,
            "烧了多少银子": 7,
        },
    )
    store = SemanticAssetStore(pg_engine, embedder=embedder)
    await _seed_two_modules(store, pg_engine)
    await store.publish("realtime", actor="alice")
    await store.publish("asset", actor="alice")

    retriever = SemanticRetriever(pg_engine, embedder=embedder)

    # 1) Hybrid retrieval hits ad_spend semantically even with zero keyword overlap!
    hyb = await retriever.retrieve_context("昨天美区烧了多少银子", domain_code="realtime")
    assert hyb.status == "ok"
    assert hyb.retrieval_mode == "hybrid"
    assert hyb.domain is not None and hyb.domain.code == "realtime"
    assert any(m.code == "ad_spend" for m in hyb.metrics)
    assert any(anc.raw_value == "US" and anc.matched_term == "美区" for anc in hyb.value_anchors)
    ads_view = next(tv for tv in hyb.tables if tv.table.table_fqn == "tianji_bi.ads_daily")
    assert ads_view.watermark_date == "2026-12-26"
    # Bound rule attribution_lag is deterministically pulled along with ads_daily.
    assert any(r.code == "attribution_lag" for r in hyb.rules)
    # Small module (3 tables <= 25) attaches full 1-line catalog without columns/SQL.
    assert hyb.catalog is not None
    assert len(hyb.catalog.tables) == 3
    assert len(hyb.catalog.metrics) == 3

    # 2) Composite metric roas deterministically pulls child metric ad_spend + ads_daily.
    roas_res = await retriever.retrieve_context("昨天广告回本率", domain_code="realtime")
    metric_codes = {m.code for m in roas_res.metrics}
    assert {"roas", "ad_spend"} <= metric_codes

    # 3) Module locking: exact mention -> lock; dual mention -> clarify; clear lead -> lock;
    #    ambiguous "广告消耗" -> clarify; permission-first -> lock!
    exact_rt = await retriever.retrieve_context("看实时看板昨天消耗")
    assert exact_rt.status == "ok"
    assert exact_rt.domain is not None and exact_rt.domain.code == "realtime"

    dual_mention = await retriever.retrieve_context("对比实时看板和素材分析昨天的消耗")
    assert dual_mention.status == "needs_clarification"
    assert {c.domain_code for c in dual_mention.clarification_candidates} == {"realtime", "asset"}

    clear_asset = await retriever.retrieve_context("昨天视频素材点击率是多少")
    assert clear_asset.status == "ok"
    assert clear_asset.domain is not None and clear_asset.domain.code == "asset"

    ambiguous = await retriever.retrieve_context("昨天广告消耗是多少")
    assert ambiguous.status == "needs_clarification"
    assert {c.domain_code for c in ambiguous.clarification_candidates} == {"realtime", "asset"}

    scoped_lock = await retriever.retrieve_context(
        "昨天广告消耗是多少",
        access_scope=AccessScope(allowed_table_refs=frozenset({"doris_main:tianji_bi.ads_daily"})),
    )
    assert scoped_lock.status == "ok"
    assert scoped_lock.domain is not None and scoped_lock.domain.code == "realtime"

    no_access = await retriever.retrieve_context(
        "昨天广告消耗",
        access_scope=AccessScope(allowed_table_refs=frozenset()),
    )
    assert no_access.status == "no_access"

    # 4) Automatic fail-open degradation to bm25_only (no embedder / API error / unsynced model).
    bm25_retriever = SemanticRetriever(pg_engine, embedder=None)
    deg1 = await bm25_retriever.retrieve_context("昨天广告消耗", domain_code="realtime")
    assert deg1.status == "ok"
    assert deg1.retrieval_mode == "bm25_only"
    assert deg1.warnings

    failing_embedder = _SemanticFakeEmbedder(
        model_name="hybrid-v1", fail_with=EmbeddingError("upstream 504")
    )
    deg2 = await SemanticRetriever(pg_engine, embedder=failing_embedder).retrieve_context(
        "昨天广告消耗", domain_code="realtime"
    )
    assert deg2.status == "ok"
    assert deg2.retrieval_mode == "bm25_only"
    assert any("upstream 504" in w for w in deg2.warnings)

    unsynced_embedder = _SemanticFakeEmbedder(model_name="unsynced-model-v9")
    deg3 = await SemanticRetriever(pg_engine, embedder=unsynced_embedder).retrieve_context(
        "昨天广告消耗", domain_code="realtime"
    )
    assert deg3.status == "ok"
    assert deg3.retrieval_mode == "bm25_only"
    assert any("unsynced-model-v9" in w for w in deg3.warnings)


async def test_drift_isolation_access_scope_whitelist_and_book_flipping(
    pg_engine: AsyncEngine,
) -> None:
    store = SemanticAssetStore(pg_engine)
    await _seed_two_modules(store, pg_engine)
    await store.publish("realtime", actor="alice")

    # Mark ad_spend, roas, and ads_daily->country_info join as incompatible due to schema drift.
    ads_ref = "doris_main:tianji_bi.ads_daily"
    proj_ref = "doris_main:tianji_bi.projects"
    country_ref = "doris_main:tianji_bi.country_info"
    bad_join_key = compute_asset_key(
        JoinAsset(
            left_table_ref=ads_ref,
            right_table_ref=country_ref,
            on=[JoinCondition(left_column="country_code", right_column="country_code")],
            cardinality="many_to_one",
        )
    )
    async with pg_engine.begin() as conn:
        await conn.execute(
            semantic_drift_issues.insert(),
            [
                {
                    "domain_code": "realtime",
                    "asset_type": "metric",
                    "asset_key": "realtime|ad_spend",
                    "table_ref": ads_ref,
                    "column_name": "cost_micros",
                    "drift_kind": "column_dropped",
                    "status": "incompatible",
                    "detail": "列 cost_micros 已被删除",
                },
                {
                    "domain_code": "realtime",
                    "asset_type": "metric",
                    "asset_key": "realtime|roas",
                    "table_ref": ads_ref,
                    "column_name": "cost_micros",
                    "drift_kind": "column_dropped",
                    "status": "incompatible",
                    "detail": "上游指标 ad_spend 受列 cost_micros 删除影响",
                },
                {
                    "domain_code": None,
                    "asset_type": "join",
                    "asset_key": bad_join_key,
                    "table_ref": country_ref,
                    "column_name": "country_code",
                    "drift_kind": "column_dropped",
                    "status": "incompatible",
                    "detail": "关联列 country_code 已删除",
                },
            ],
        )

    retriever = SemanticRetriever(pg_engine)

    # 1) Drift isolates ad_spend/roas/bad_join into blocked_assets, while new_users stays usable!
    res = await retriever.retrieve_context("昨天广告消耗和新增用户数", domain_code="realtime")
    assert res.status == "ok"
    usable_metrics = {m.code for m in res.metrics}
    assert "new_users" in usable_metrics
    assert "ad_spend" not in usable_metrics
    assert "roas" not in usable_metrics
    assert res.catalog is not None
    assert [m.code for m in res.catalog.metrics] == ["new_users"]
    blocked_keys = {(b.asset_type, b.asset_key) for b in res.blocked_assets}
    assert (AssetType.METRIC, "realtime|ad_spend") in blocked_keys
    assert (AssetType.JOIN, bad_join_key) in blocked_keys
    # Drifted join is excluded from usable join graph, while healthy ads_daily->projects stays.
    assert all(compute_asset_key(j) != bad_join_key for j in res.joins)
    assert any(j.right_table_ref == proj_ref for j in res.joins)

    # 2) Gate-1 AccessScope: PII always stripped, confidential hidden by default, masked tracked,
    #    and golden SQL referencing unauthorized table (projects) is pruned!
    restricted_scope = AccessScope(allowed_table_refs=frozenset({ads_ref}))
    scoped = await retriever.retrieve_context(
        "按项目统计昨天美区新增用户数",
        domain_code="realtime",
        access_scope=restricted_scope,
    )
    assert scoped.visibility_whitelist.allowed_tables == (ads_ref,)
    allowed_cols = scoped.visibility_whitelist.allowed_columns_by_table[ads_ref]
    assert "user_phone" not in allowed_cols
    assert "margin_secret" not in allowed_cols
    assert "buyer_id" in allowed_cols
    assert scoped.visibility_whitelist.masked_columns_by_table[ads_ref] == ("buyer_id",)
    assert scoped.joins == ()
    assert scoped.verified_queries == ()  # references hidden projects table

    # Confidential allowed when explicitly granted, PII STILL stripped!
    conf_scope = AccessScope(
        allowed_table_refs=frozenset({ads_ref}),
        can_view_confidential=True,
    )
    expanded = await retriever.expand_table("realtime", ads_ref, access_scope=conf_scope)
    exp_col_names = {c.column_name for c in expanded.table_view.columns}
    assert "margin_secret" in exp_col_names
    assert "user_phone" not in exp_col_names
    assert expanded.table_view.watermark_date == "2026-12-26"
    assert len(expanded.rules) == 1
    assert len(expanded.value_anchors) == 1

    # Unauthorized table rejected in expand_table and find_join_paths.
    with pytest.raises(NotFoundError):
        await retriever.expand_table("realtime", proj_ref, access_scope=restricted_scope)
    with pytest.raises(NotFoundError):
        await retriever.find_join_paths(
            "realtime", ads_ref, proj_ref, access_scope=restricted_scope
        )

    # Book-flipping find_join_paths returns healthy path (ads_daily -> projects) and excludes
    # drifted join (ads_daily -> country_info).
    jp_ok = await retriever.find_join_paths("realtime", ads_ref, proj_ref)
    assert len(jp_ok.paths) == 1 and jp_ok.has_more is False
    jp_blocked = await retriever.find_join_paths("realtime", ads_ref, country_ref)
    assert jp_blocked.paths == ()


async def test_large_module_catalog_disabled_and_per_type_quota(pg_engine: AsyncEngine) -> None:
    store = SemanticAssetStore(pg_engine)
    table_refs: list[str] = []
    assets: list[SemanticAsset] = []
    # Create 26 tables (> 25 threshold) plus 30 similarly named columns on table 0.
    for idx in range(26):
        ref = f"doris_main:big.tbl_{idx:02d}"
        table_refs.append(ref)
        assets.append(
            TableAsset(
                datasource="doris_main",
                table_fqn=f"big.tbl_{idx:02d}",
                name=f"业务大表_{idx:02d}",
                category="business",
            )
        )
        assets.append(ColumnAsset(table_ref=ref, column_name="id", name="主键"))
    for cidx in range(30):
        assets.append(
            ColumnAsset(
                table_ref=table_refs[0],
                column_name=f"spend_col_{cidx:02d}",
                name=f"花费辅助列_{cidx:02d}",
            )
        )
    assets.append(
        DomainAsset(
            code="big_mod",
            name="超大模块",
            table_refs=table_refs,
        )
    )
    assets.append(
        SingleMetricAsset(
            domain_code="big_mod",
            code="total_spend",
            name="总花费",
            unit="USD",
            additivity="additive",
            routes=[MetricRoute(table_ref=table_refs[0], expression="SUM(spend_col_00)")],
        )
    )
    assets.append(
        RuleAsset(
            domain_code="big_mod",
            code="spend_rule",
            name="花费口径规则",
            description="总花费统计需排除测试账号",
        )
    )
    await _upsert_many(store, assets)
    await store.publish("big_mod", actor="alice")

    retriever = SemanticRetriever(
        pg_engine,
        config=RetrievalConfig(small_module_table_limit=25),
    )
    res = await retriever.retrieve_context("总花费统计", domain_code="big_mod")
    assert res.status == "ok"
    assert res.catalog is None  # 26 tables > 25 disables full catalog
    # 30 spend columns do NOT crowd out the official metric or rule!
    assert any(m.code == "total_spend" for m in res.metrics)
    assert any(r.code == "spend_rule" for r in res.rules)


async def test_cli_retrieve_expand_table_and_join_paths(
    pg_engine: AsyncEngine,
    migrated_pg_url: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    store = SemanticAssetStore(pg_engine)
    await _seed_two_modules(store, pg_engine)
    await store.publish("realtime", actor="alice")
    await store.publish("asset", actor="alice")

    monkeypatch.setenv("DATAPILOT_DATABASE_URL", migrated_pg_url)
    for key in (EMBED_BASE_URL_ENV, EMBED_API_KEY_ENV, EMBED_MODEL_ENV):
        monkeypatch.delenv(key, raising=False)

    # 1) Ambiguous retrieve prints clarification candidates.
    rc1 = await asyncio.to_thread(semantic_cli.main, ["retrieve", "--query", "昨天广告消耗是多少"])
    assert rc1 == 0
    out1 = capsys.readouterr().out
    assert "needs_clarification" in out1
    assert "realtime" in out1 and "asset" in out1

    # 2) Explicit domain retrieve prints metric, table, watermark, value anchor, and catalog.
    rc2 = await asyncio.to_thread(
        semantic_cli.main,
        ["retrieve", "--domain", "realtime", "--query", "昨天美区广告消耗"],
    )
    assert rc2 == 0
    out2 = capsys.readouterr().out
    assert "锁定模块: realtime" in out2
    assert "ad_spend" in out2
    assert "美区" in out2
    assert "小模块精简目录" in out2

    # 3) expand-table & join-paths commands succeed with exit code 0.
    rc3 = await asyncio.to_thread(
        semantic_cli.main,
        [
            "expand-table",
            "--domain",
            "realtime",
            "--table",
            "doris_main:tianji_bi.ads_daily",
        ],
    )
    assert rc3 == 0
    out3 = capsys.readouterr().out
    assert "展开表 doris_main:tianji_bi.ads_daily" in out3
    assert "user_phone" not in out3

    rc4 = await asyncio.to_thread(
        semantic_cli.main,
        [
            "join-paths",
            "--domain",
            "realtime",
            "--from",
            "doris_main:tianji_bi.ads_daily",
            "--to",
            "doris_main:tianji_bi.projects",
        ],
    )
    assert rc4 == 0
    out4 = capsys.readouterr().out
    assert "候选连表路径" in out4
    assert "关联项目信息" in out4
