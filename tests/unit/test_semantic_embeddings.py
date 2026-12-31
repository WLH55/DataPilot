"""Offline unit and PostgreSQL 17 pgvector tests for semantic embeddings sync."""

from __future__ import annotations

import asyncio
import hashlib
import math
from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any

import pytest
from openai import OpenAIError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine

from datapilot.core.errors import ConfigurationError, NotFoundError
from datapilot.db.tables import EMBEDDING_DIMENSIONS, semantic_embeddings
from datapilot.llm import (
    EMBED_API_KEY_ENV,
    EMBED_BASE_URL_ENV,
    EMBED_BATCH_SIZE_ENV,
    EMBED_DIMENSIONS_ENV,
    EMBED_MODEL_ENV,
    EMBED_TIMEOUT_ENV,
    EmbeddingConfig,
    EmbeddingError,
    OpenAIEmbeddingClient,
    validate_embedding_vector,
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
    SingleMetricAsset,
    TableAsset,
    ValueAnchorAsset,
    VerifiedQueryAsset,
)
from datapilot.semantic.embeddings import (
    build_asset_search_text,
    compute_content_hash,
    extract_release_embedding_documents,
    sync_domain_embeddings,
)
from datapilot.semantic.release import AssetRecord, build_release_package
from datapilot.semantic.store import SemanticAssetStore


def _deterministic_vector(text: str, *, salt: str = "v1") -> list[float]:
    """Generate a deterministic unit-like 1024-dim vector from text + salt."""
    digest = hashlib.sha256(f"{salt}:{text}".encode()).digest()
    bucket = int.from_bytes(digest[:2], "big") % EMBEDDING_DIMENSIONS
    vec = [0.001] * EMBEDDING_DIMENSIONS
    vec[bucket] = 1.0
    vec[(bucket + 1) % EMBEDDING_DIMENSIONS] = 0.5
    return vec


class FakeEmbedder:
    """In-memory deterministic 1024-dim EmbeddingClient for offline tests."""

    def __init__(
        self,
        *,
        model_name: str = "fake-embed-v1",
        dimensions: int = EMBEDDING_DIMENSIONS,
        fail_with: EmbeddingError | None = None,
    ) -> None:
        self._model_name = model_name
        self._dimensions = dimensions
        self.fail_with = fail_with
        self.calls: list[list[str]] = []
        self.closed = False

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def dimensions(self) -> int:
        return self._dimensions

    async def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        if self.fail_with is not None:
            raise self.fail_with
        return [_deterministic_vector(text, salt=self._model_name) for text in texts]

    async def aclose(self) -> None:
        self.closed = True


class _StubOpenAIEmbeddingsAPI:
    def __init__(
        self,
        *,
        dim: int = EMBEDDING_DIMENSIONS,
        reverse_order: bool = False,
        fail_exc: Exception | None = None,
        override_vector: list[Any] | None = None,
        drop_last: bool = False,
        bad_index: bool = False,
    ) -> None:
        self.dim = dim
        self.reverse_order = reverse_order
        self.fail_exc = fail_exc
        self.override_vector = override_vector
        self.drop_last = drop_last
        self.bad_index = bad_index
        self.requests: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> Any:
        self.requests.append(dict(kwargs))
        if self.fail_exc is not None:
            raise self.fail_exc
        inputs: list[str] = list(kwargs["input"])
        items = []
        for idx, text in enumerate(inputs):
            vec: list[Any] = (
                list(self.override_vector)
                if self.override_vector is not None
                else _deterministic_vector(text, salt=kwargs["model"])[: self.dim]
            )
            item_index = idx + 1 if self.bad_index else idx
            items.append(SimpleNamespace(index=item_index, embedding=vec))
        if self.drop_last and items:
            items.pop()
        if self.reverse_order:
            items.reverse()
        return SimpleNamespace(data=items)


class _StubAsyncOpenAI:
    def __init__(self, api: _StubOpenAIEmbeddingsAPI) -> None:
        self.embeddings = api
        self.closed = False

    async def close(self) -> None:
        self.closed = True


def _sample_records() -> list[AssetRecord]:
    ads_ref = "doris_main:tianji_bi.ads_daily"
    proj_ref = "doris_main:tianji_bi.projects"
    return [
        AssetRecord(
            DomainAsset(
                code="realtime",
                name="实时看板",
                description="当日投放实时消耗与转化",
                synonyms=["实时报表", "实时报表"],
                table_refs=[ads_ref, proj_ref],
            )
        ),
        AssetRecord(
            TableAsset(
                datasource="doris_main",
                table_fqn="tianji_bi.ads_daily",
                name="Google 实时日表",
                description="按天按国家汇总广告消耗",
                synonyms=["投放日表"],
                category="business",
                grain="每个国家每个项目每天一行",
                default_filter="is_deleted = 0",
                partition_column="stat_date",
            )
        ),
        AssetRecord(
            TableAsset(
                datasource="doris_main",
                table_fqn="tianji_bi.projects",
                name="项目字典表",
                description="产品项目维表",
                category="dictionary",
            )
        ),
        AssetRecord(
            ColumnAsset(
                table_ref=ads_ref,
                column_name="stat_date",
                name="统计日期",
            )
        ),
        AssetRecord(
            ColumnAsset(
                table_ref=ads_ref,
                column_name="project_id",
                name="项目ID",
            )
        ),
        AssetRecord(
            ColumnAsset(
                table_ref=ads_ref,
                column_name="cost_micros",
                name="广告原始花费",
                synonyms=["微美元花费"],
                conversion_hint="cost_micros / 1000000.0",
                unit="USD",
            )
        ),
        AssetRecord(
            ColumnAsset(
                table_ref=ads_ref,
                column_name="revenue_usd",
                name="订阅收入",
                unit="USD",
            )
        ),
        AssetRecord(
            ColumnAsset(
                table_ref=ads_ref,
                column_name="user_phone",
                name="用户手机号",
                privacy="pii",
            )
        ),
        AssetRecord(
            ColumnAsset(
                table_ref=proj_ref,
                column_name="id",
                name="项目主键",
            )
        ),
        AssetRecord(
            ValueAnchorAsset(
                table_ref=ads_ref,
                column_name="project_id",
                raw_value="1",
                label="主产品",
                synonyms=["旗舰"],
            )
        ),
        AssetRecord(
            JoinAsset(
                left_table_ref=ads_ref,
                right_table_ref=proj_ref,
                on=[JoinCondition(left_column="project_id", right_column="id")],
                cardinality="many_to_one",
                note="关联项目信息",
            )
        ),
        AssetRecord(
            SingleMetricAsset(
                domain_code="realtime",
                code="ad_spend",
                name="广告消耗",
                description="Google 广告当日美元消耗",
                synonyms=["买量花费", "投放消耗"],
                unit="USD",
                additivity="additive",
                routes=[
                    MetricRoute(
                        table_ref=ads_ref,
                        expression="SUM(cost_micros) / 10000.0",
                        dimensions=["stat_date", "project_id"],
                    )
                ],
            )
        ),
        AssetRecord(
            CompositeMetricAsset(
                domain_code="realtime",
                code="roas",
                name="广告回本率",
                description="订阅收入占广告消耗比率",
                synonyms=["ROAS"],
                unit="ratio_0_1",
                additivity="non_additive",
                depends_on_tables=[ads_ref],
                depends_on_metrics=["ad_spend"],
                algorithm="订阅总收入除以广告消耗",
                reference_sql="SELECT SUM(revenue_usd) / NULLIF(SUM(cost_micros)/1e6, 0) FROM ads",
            )
        ),
        AssetRecord(
            RuleAsset(
                domain_code="realtime",
                code="organic",
                name="自然量",
                synonyms=["免费流量"],
                description="无投放广告系列归因的自然新增流量",
                sql_condition="project_id = 1",
                bound_table_refs=[ads_ref],
            )
        ),
        AssetRecord(
            VerifiedQueryAsset(
                domain_code="realtime",
                code="daily_spend",
                question="昨天各个项目的广告消耗是多少",
                sql="SELECT project_id, SUM(cost_micros)/1e6 FROM tianji_bi.ads_daily GROUP BY 1",
                note="按项目汇总当日消耗标准写法",
            )
        ),
    ]


async def _seed_realtime_domain(store: SemanticAssetStore) -> None:
    for rec in _sample_records():
        asset = rec.asset
        if isinstance(asset, DomainAsset):
            atype = AssetType.DOMAIN
        elif isinstance(asset, TableAsset):
            atype = AssetType.TABLE
        elif isinstance(asset, ColumnAsset):
            atype = AssetType.COLUMN
        elif isinstance(asset, ValueAnchorAsset):
            atype = AssetType.VALUE_ANCHOR
        elif isinstance(asset, JoinAsset):
            atype = AssetType.JOIN
        elif isinstance(asset, (SingleMetricAsset, CompositeMetricAsset)):
            atype = AssetType.METRIC
        elif isinstance(asset, RuleAsset):
            atype = AssetType.RULE
        else:
            atype = AssetType.VERIFIED_QUERY
        await store.upsert_asset(atype, asset, actor="alice")


# ---------------------------------------------------------------------------
# 1. Pure offline EmbeddingConfig, vector validation, and OpenAIEmbeddingClient
# ---------------------------------------------------------------------------


def test_embedding_config_from_env_states() -> None:
    assert EmbeddingConfig.from_env(required=False, env={}) is None

    with pytest.raises(ConfigurationError, match=EMBED_BASE_URL_ENV):
        EmbeddingConfig.from_env(required=True, env={})

    with pytest.raises(ConfigurationError, match=EMBED_MODEL_ENV):
        EmbeddingConfig.from_env(
            required=False,
            env={
                EMBED_BASE_URL_ENV: "https://api.example.com/v1",
                EMBED_API_KEY_ENV: "sk-secret-value",
            },
        )

    cfg = EmbeddingConfig.from_env(
        required=True,
        env={
            EMBED_BASE_URL_ENV: " https://api.example.com/v1 ",
            EMBED_API_KEY_ENV: "sk-super-secret-12345",
            EMBED_MODEL_ENV: "text-embedding-v4",
            EMBED_DIMENSIONS_ENV: "1024",
            EMBED_BATCH_SIZE_ENV: "8",
            EMBED_TIMEOUT_ENV: "15.5",
        },
    )
    assert cfg is not None
    assert cfg.base_url == "https://api.example.com/v1"
    assert cfg.model == "text-embedding-v4"
    assert cfg.dimensions == 1024
    assert cfg.batch_size == 8
    assert cfg.timeout_sec == 15.5
    assert "sk-super-secret-12345" not in repr(cfg)


@pytest.mark.parametrize(
    ("overrides", "expected_match"),
    [
        ({EMBED_BASE_URL_ENV: "ftp://bad.host"}, EMBED_BASE_URL_ENV),
        ({EMBED_DIMENSIONS_ENV: "1536"}, EMBED_DIMENSIONS_ENV),
        ({EMBED_DIMENSIONS_ENV: "not_int"}, EMBED_DIMENSIONS_ENV),
        ({EMBED_BATCH_SIZE_ENV: "0"}, EMBED_BATCH_SIZE_ENV),
        ({EMBED_BATCH_SIZE_ENV: "500"}, EMBED_BATCH_SIZE_ENV),
        ({EMBED_TIMEOUT_ENV: "0"}, EMBED_TIMEOUT_ENV),
        ({EMBED_TIMEOUT_ENV: "nan"}, EMBED_TIMEOUT_ENV),
        ({EMBED_TIMEOUT_ENV: "bad"}, EMBED_TIMEOUT_ENV),
    ],
)
def test_embedding_config_rejects_invalid_values(
    overrides: dict[str, str],
    expected_match: str,
) -> None:
    base = {
        EMBED_BASE_URL_ENV: "https://api.example.com/v1",
        EMBED_API_KEY_ENV: "sk-test",
        EMBED_MODEL_ENV: "text-embedding-v4",
    }
    base.update(overrides)
    with pytest.raises(ConfigurationError, match=expected_match):
        EmbeddingConfig.from_env(required=True, env=base)


def test_validate_embedding_vector_boundaries() -> None:
    valid = _deterministic_vector("ok")
    assert len(validate_embedding_vector(valid)) == EMBEDDING_DIMENSIONS

    with pytest.raises(EmbeddingError, match="维度不匹配"):
        validate_embedding_vector([0.1] * 512)
    with pytest.raises(EmbeddingError, match="NaN"):
        validate_embedding_vector([math.nan] + [0.1] * (EMBEDDING_DIMENSIONS - 1))
    with pytest.raises(EmbeddingError, match="NaN"):
        validate_embedding_vector([math.inf] + [0.1] * (EMBEDDING_DIMENSIONS - 1))
    with pytest.raises(EmbeddingError, match="float16"):
        validate_embedding_vector([70000.0] + [0.1] * (EMBEDDING_DIMENSIONS - 1))
    with pytest.raises(EmbeddingError, match="类型非法"):
        validate_embedding_vector([True] + [0.1] * (EMBEDDING_DIMENSIONS - 1))
    with pytest.raises(EmbeddingError, match="全零向量"):
        validate_embedding_vector([0.0] * EMBEDDING_DIMENSIONS)
    # Values <= 2^-25 underflow to exact 0.0 in IEEE-754 float16 (halfvec).
    with pytest.raises(EmbeddingError, match="float16"):
        validate_embedding_vector([1e-9] * EMBEDDING_DIMENSIONS)
    with pytest.raises(EmbeddingError, match="float16"):
        validate_embedding_vector([2.0**-25] * EMBEDDING_DIMENSIONS)


async def test_openai_embedding_client_batching_ordering_and_validation() -> None:
    api = _StubOpenAIEmbeddingsAPI(reverse_order=True)
    stub = _StubAsyncOpenAI(api)
    cfg = EmbeddingConfig(
        base_url="https://api.example.com/v1",
        api_key="sk-secret-key",
        model="bge-m3",
        dimensions=None,
        batch_size=10,
    )
    client = OpenAIEmbeddingClient(cfg, client=stub)
    assert client.model_name == "bge-m3"
    assert client.dimensions == EMBEDDING_DIMENSIONS
    assert await client.embed_texts([]) == []

    texts = [f"语义文本-{i}" for i in range(25)]
    vectors = await client.embed_texts(texts)
    assert len(vectors) == 25
    assert [len(req["input"]) for req in api.requests] == [10, 10, 5]
    assert all("dimensions" not in req for req in api.requests)
    assert vectors[0] == _deterministic_vector("语义文本-0", salt="bge-m3")
    assert vectors[24] == _deterministic_vector("语义文本-24", salt="bge-m3")

    with pytest.raises(ValueError, match="为空"):
        await client.embed_texts(["  "])

    # Explicit dimensions=1024 passes through.
    api_dim = _StubOpenAIEmbeddingsAPI()
    cfg_dim = EmbeddingConfig(
        base_url="https://api.example.com/v1",
        api_key="sk-secret-key",
        model="text-embedding-3-small",
        dimensions=1024,
        batch_size=5,
    )
    client_dim = OpenAIEmbeddingClient(cfg_dim, client=_StubAsyncOpenAI(api_dim))
    await client_dim.embed_texts(["广告消耗"])
    assert api_dim.requests[0]["dimensions"] == 1024

    # Error scrubbing & response contract failures.
    api_err = _StubOpenAIEmbeddingsAPI(
        fail_exc=OpenAIError("connection failed with key sk-secret-key")
    )
    client_err = OpenAIEmbeddingClient(cfg, client=_StubAsyncOpenAI(api_err))
    with pytest.raises(EmbeddingError) as exc_info:
        await client_err.embed_texts(["广告消耗"])
    assert "sk-secret-key" not in str(exc_info.value)
    assert "***" in str(exc_info.value)

    bad_dim_client = OpenAIEmbeddingClient(
        cfg, client=_StubAsyncOpenAI(_StubOpenAIEmbeddingsAPI(override_vector=[0.1] * 16))
    )
    with pytest.raises(EmbeddingError, match="维度不匹配"):
        await bad_dim_client.embed_texts(["广告消耗"])

    short_resp_client = OpenAIEmbeddingClient(
        cfg, client=_StubAsyncOpenAI(_StubOpenAIEmbeddingsAPI(drop_last=True))
    )
    with pytest.raises(EmbeddingError, match="条数不匹配"):
        await short_resp_client.embed_texts(["a", "b"])

    bad_idx_client = OpenAIEmbeddingClient(
        cfg, client=_StubAsyncOpenAI(_StubOpenAIEmbeddingsAPI(bad_index=True))
    )
    with pytest.raises(EmbeddingError, match="索引异常"):
        await bad_idx_client.embed_texts(["a"])

    # Non-OpenAIError SDK failure (e.g. HTML proxy AttributeError) + URL-encoded key scrubbing.
    encoded_cfg = EmbeddingConfig(
        base_url="https://api.example.com/v1",
        api_key="sk+secret/key",
        model="bge-m3",
    )
    html_err_client = OpenAIEmbeddingClient(
        encoded_cfg,
        client=_StubAsyncOpenAI(
            _StubOpenAIEmbeddingsAPI(
                fail_exc=AttributeError("bad proxy response sk%2Bsecret%2Fkey and sk+secret/key")
            )
        ),
    )
    with pytest.raises(EmbeddingError) as html_exc:
        await html_err_client.embed_texts(["广告消耗"])
    assert "sk+secret/key" not in str(html_exc.value)
    assert "sk%2Bsecret%2Fkey" not in str(html_exc.value)

    # Reject string data and bool index without raising TypeError.
    class _MalformedResponseAPI:
        def __init__(self, payload: Any) -> None:
            self._payload = payload

        async def create(self, **_kwargs: Any) -> Any:
            return self._payload

    for bad_payload in (
        SimpleNamespace(data="<html>200</html>"),
        SimpleNamespace(
            data=[
                SimpleNamespace(index=False, embedding=_deterministic_vector("a")),
                SimpleNamespace(index=True, embedding=_deterministic_vector("b")),
            ]
        ),
    ):
        malformed_client = OpenAIEmbeddingClient(
            cfg,
            client=_StubAsyncOpenAI(_MalformedResponseAPI(bad_payload)),  # type: ignore[arg-type]
        )
        with pytest.raises(EmbeddingError):
            await malformed_client.embed_texts(["a", "b"])


async def test_openai_embedding_client_accepts_omitted_zero_index_proto3() -> None:
    cfg = EmbeddingConfig(
        base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
        api_key="sk-test-key",
        model="gemini-embedding-001",
        dimensions=1024,
    )

    class _PayloadAPI:
        def __init__(self, payload: Any) -> None:
            self._payload = payload

        async def create(self, **_kwargs: Any) -> Any:
            return self._payload

    vec_a = _deterministic_vector("a", salt="gemini")
    vec_b = _deterministic_vector("b", salt="gemini")

    single = OpenAIEmbeddingClient(
        cfg,
        client=SimpleNamespace(
            embeddings=_PayloadAPI(
                SimpleNamespace(data=[SimpleNamespace(index=None, embedding=vec_a)])
            )
        ),
    )
    assert await single.embed_texts(["a"]) == [vec_a]

    multi = OpenAIEmbeddingClient(
        cfg,
        client=SimpleNamespace(
            embeddings=_PayloadAPI(
                SimpleNamespace(
                    data=[
                        SimpleNamespace(index=None, embedding=vec_a),
                        SimpleNamespace(index=1, embedding=vec_b),
                    ]
                )
            )
        ),
    )
    assert await multi.embed_texts(["a", "b"]) == [vec_a, vec_b]

    for dup_payload in (
        SimpleNamespace(
            data=[
                SimpleNamespace(index=0, embedding=vec_a),
                SimpleNamespace(index=None, embedding=vec_b),
            ]
        ),
        SimpleNamespace(
            data=[
                SimpleNamespace(index=None, embedding=vec_a),
                SimpleNamespace(index=None, embedding=vec_b),
            ]
        ),
    ):
        dup_client = OpenAIEmbeddingClient(
            cfg,
            client=SimpleNamespace(embeddings=_PayloadAPI(dup_payload)),
        )
        with pytest.raises(EmbeddingError, match="索引异常"):
            await dup_client.embed_texts(["a", "b"])


# ---------------------------------------------------------------------------
# 2. Pure offline 6-asset search text & SHA-256 content_hash stability
# ---------------------------------------------------------------------------


def test_canonical_search_text_excludes_sql_pii_joins_and_value_anchors() -> None:
    package = build_release_package("realtime", _sample_records())
    docs = extract_release_embedding_documents(package)

    by_key = {(doc.asset_type, doc.asset_key): doc for doc in docs}
    assert all(doc.asset_type not in (AssetType.VALUE_ANCHOR, AssetType.JOIN) for doc in docs)
    assert (AssetType.COLUMN, "doris_main:tianji_bi.ads_daily|user_phone") not in by_key

    # Domain dedupes synonyms and omits table_refs.
    dom_doc = by_key[(AssetType.DOMAIN, "realtime")]
    assert dom_doc.search_text == "实时看板 | realtime | 实时报表 | 当日投放实时消耗与转化"
    assert dom_doc.content_hash == compute_content_hash(dom_doc.search_text)

    # Table includes grain, excludes default_filter.
    tbl_doc = by_key[(AssetType.TABLE, "doris_main:tianji_bi.ads_daily")]
    assert "每个国家每个项目每天一行" in tbl_doc.search_text
    assert "is_deleted" not in tbl_doc.search_text

    # Column excludes conversion_hint and unit.
    col_doc = by_key[(AssetType.COLUMN, "doris_main:tianji_bi.ads_daily|cost_micros")]
    assert "cost_micros" in col_doc.search_text
    assert "1000000" not in col_doc.search_text

    # Single metric excludes SQL expression; composite adds algorithm, skips SQL.
    spend_doc = by_key[(AssetType.METRIC, "realtime|ad_spend")]
    assert "SUM(cost_micros)" not in spend_doc.search_text
    roas_doc = by_key[(AssetType.METRIC, "realtime|roas")]
    assert "订阅总收入除以广告消耗" in roas_doc.search_text
    assert "NULLIF" not in roas_doc.search_text

    # Rule excludes sql_condition; verified_query excludes sql.
    rule_doc = by_key[(AssetType.RULE, "realtime|organic")]
    assert "project_id = 1" not in rule_doc.search_text
    vq_doc = by_key[(AssetType.VERIFIED_QUERY, "realtime|daily_spend")]
    assert "SELECT" not in vq_doc.search_text
    assert "昨天各个项目的广告消耗是多少" in vq_doc.search_text

    # Mutating SQL formula and unit produces the exact same content_hash.
    updated_metric = SingleMetricAsset(
        domain_code="realtime",
        code="ad_spend",
        name="  广告消耗  ",
        description="Google   广告当日美元消耗",
        synonyms=["买量花费", "投放消耗"],
        unit="CNY",
        additivity="additive",
        routes=[
            MetricRoute(
                table_ref="doris_main:tianji_bi.ads_daily",
                expression="SUM(cost_micros) / 1000000.0",
                filter="country_code = 'US'",
                dimensions=["stat_date"],
            )
        ],
    )
    updated_text = build_asset_search_text(updated_metric)
    assert updated_text == spend_doc.search_text
    assert compute_content_hash(updated_text) == spend_doc.content_hash


# ---------------------------------------------------------------------------
# 3. PostgreSQL 17 storage, incremental sync, cross-domain reuse, fail-open, rebuild
# ---------------------------------------------------------------------------


async def test_pg_schema_constraints_and_hnsw_cosine_query(pg_engine: AsyncEngine) -> None:
    store = SemanticAssetStore(pg_engine, embedder=FakeEmbedder())
    await _seed_realtime_domain(store)
    v1 = await store.publish("realtime", actor="alice")
    assert v1.embedding_sync is not None
    assert v1.embedding_sync.status == "synced"

    # Reject disallowed asset_type via DB CHECK constraint.
    with pytest.raises(IntegrityError):
        async with pg_engine.begin() as conn:
            await conn.execute(
                semantic_embeddings.insert().values(
                    domain_code="realtime",
                    asset_type="join",
                    asset_key="bad-join",
                    search_text="bad",
                    content_hash="abc",
                    model_name="fake-embed-v1",
                    embedding=_deterministic_vector("bad"),
                )
            )

    # Verify cosine distance search via pgvector HALFVEC comparator returns exact match first.
    async with pg_engine.connect() as conn:
        target_row = (
            (
                await conn.execute(
                    select(
                        semantic_embeddings.c.asset_key,
                        semantic_embeddings.c.search_text,
                    ).where(
                        semantic_embeddings.c.domain_code == "realtime",
                        semantic_embeddings.c.asset_type == "metric",
                        semantic_embeddings.c.asset_key == "realtime|ad_spend",
                    )
                )
            )
            .mappings()
            .one()
        )
        query_vec = _deterministic_vector(str(target_row["search_text"]), salt="fake-embed-v1")
        nearest = (
            (
                await conn.execute(
                    select(semantic_embeddings.c.asset_key)
                    .where(semantic_embeddings.c.domain_code == "realtime")
                    .order_by(semantic_embeddings.c.embedding.cosine_distance(query_vec))
                    .limit(1)
                )
            )
            .scalars()
            .one()
        )
        assert nearest == "realtime|ad_spend"


async def test_publish_sql_only_skip_cross_domain_reuse_pii_and_rollback(
    pg_engine: AsyncEngine,
) -> None:
    # Without embedder: publish/rollback skip cleanly; explicit sync/rebuild raise.
    plain_store = SemanticAssetStore(pg_engine)
    await _seed_realtime_domain(plain_store)
    v1_plain = await plain_store.publish("realtime", actor="alice")
    assert v1_plain.embedding_sync is not None
    assert v1_plain.embedding_sync.status == "skipped"
    with pytest.raises(ConfigurationError):
        await plain_store.sync_embeddings("realtime")
    with pytest.raises(ConfigurationError):
        await plain_store.rebuild_embeddings()

    # Sync with FakeEmbedder for v1 (12 embeddable docs: 1 domain, 2 tables, 5 non-PII cols,
    # 2 metrics, 1 rule, 1 verified_query).
    embedder = FakeEmbedder(model_name="embed-v1")
    store = SemanticAssetStore(pg_engine, embedder=embedder)
    first_sync = await store.sync_embeddings("realtime")
    assert first_sync.status == "synced"
    assert first_sync.embedded_count == 12
    assert first_sync.reused_count == 0
    assert first_sync.unchanged_count == 0
    assert len(embedder.calls) == 1

    # Edit ONLY SQL expression -> publish v2 -> 0 API calls!
    embedder.calls.clear()
    await store.upsert_asset(
        AssetType.METRIC,
        SingleMetricAsset(
            domain_code="realtime",
            code="ad_spend",
            name="广告消耗",
            description="Google 广告当日美元消耗",
            synonyms=["买量花费", "投放消耗"],
            unit="USD",
            additivity="additive",
            routes=[
                MetricRoute(
                    table_ref="doris_main:tianji_bi.ads_daily",
                    expression="SUM(cost_micros) / 1000000.0",
                    dimensions=["stat_date", "project_id"],
                )
            ],
        ),
        actor="alice",
    )
    v2 = await store.publish("realtime", actor="alice")
    assert v2.version == 2
    assert v2.embedding_sync is not None
    assert v2.embedding_sync.status == "synced"
    assert v2.embedding_sync.embedded_count == 0
    assert v2.embedding_sync.unchanged_count == 12
    assert embedder.calls == []

    # Publish second module monthly_report sharing projects table + id column -> reused 0-cost!
    await store.upsert_asset(
        AssetType.DOMAIN,
        DomainAsset(
            code="monthly_report",
            name="经营月报",
            description="月度财务核算报表",
            table_refs=["doris_main:tianji_bi.projects"],
        ),
        actor="bob",
    )
    mr_v1 = await store.publish("monthly_report", actor="bob")
    assert mr_v1.embedding_sync is not None
    assert mr_v1.embedding_sync.status == "synced"
    assert mr_v1.embedding_sync.reused_count == 2  # projects table + id column
    assert mr_v1.embedding_sync.embedded_count == 1  # monthly_report domain only
    assert mr_v1.embedding_sync.api_text_count == 1

    # Change realtime column revenue_usd to pii, disable rule organic, rename ad_spend -> v3.
    embedder.calls.clear()
    await store.upsert_asset(
        AssetType.COLUMN,
        ColumnAsset(
            table_ref="doris_main:tianji_bi.ads_daily",
            column_name="revenue_usd",
            name="订阅收入",
            unit="USD",
            privacy="pii",
        ),
        actor="alice",
    )
    await store.disable_asset(AssetType.RULE, "realtime|organic", actor="alice")
    await store.upsert_asset(
        AssetType.METRIC,
        SingleMetricAsset(
            domain_code="realtime",
            code="ad_spend",
            name="实时广告消耗",
            description="Google 广告当日美元消耗",
            synonyms=["买量花费", "投放消耗"],
            unit="USD",
            additivity="additive",
            routes=[
                MetricRoute(
                    table_ref="doris_main:tianji_bi.ads_daily",
                    expression="SUM(cost_micros) / 1000000.0",
                    dimensions=["stat_date", "project_id"],
                )
            ],
        ),
        actor="alice",
    )
    v3 = await store.publish("realtime", actor="alice")
    assert v3.version == 3
    assert v3.embedding_sync is not None
    assert v3.embedding_sync.deleted_count == 2  # revenue_usd (now pii) + disabled organic rule
    assert v3.embedding_sync.embedded_count == 1  # renamed ad_spend only
    assert v3.embedding_sync.unchanged_count == 9

    # Rollback realtime to v1 restores v1 assets without disturbing monthly_report.
    embedder.calls.clear()
    rb = await store.rollback("realtime", 1, actor="alice")
    assert rb.version == 1
    assert rb.embedding_sync is not None
    assert rb.embedding_sync.status == "synced"
    assert rb.embedding_sync.embedded_count == 3  # revenue_usd + organic + original ad_spend name
    assert rb.embedding_sync.unchanged_count == 9

    async with pg_engine.connect() as conn:
        mr_count = await conn.scalar(
            select(func.count())
            .select_from(semantic_embeddings)
            .where(semantic_embeddings.c.domain_code == "monthly_report")
        )
        rt_count = await conn.scalar(
            select(func.count())
            .select_from(semantic_embeddings)
            .where(semantic_embeddings.c.domain_code == "realtime")
        )
    assert mr_count == 3
    assert rt_count == 12


async def test_fail_open_publish_stale_guard_and_full_rebuild(pg_engine: AsyncEngine) -> None:
    embedder = FakeEmbedder(
        model_name="model-a",
        fail_with=EmbeddingError("upstream timeout"),
    )
    store = SemanticAssetStore(pg_engine, embedder=embedder)
    await _seed_realtime_domain(store)

    # Publish succeeds even when embedding fails; status='failed' reported explicitly.
    v1 = await store.publish("realtime", actor="alice")
    assert v1.version == 1
    assert v1.embedding_sync is not None
    assert v1.embedding_sync.status == "failed"
    assert v1.embedding_sync.error == "upstream timeout"

    active = await store.get_active_release("realtime")
    assert active is not None
    assert active.release_id == v1.release_id

    # Recover network and sync idempotently.
    embedder.fail_with = None
    recovered = await store.sync_embeddings("realtime")
    assert recovered.status == "synced"
    assert recovered.embedded_count == 12

    # Rollback fail-open test: publish v2, break embedder, rollback to v1.
    v2 = await store.publish("realtime", actor="alice")
    embedder.fail_with = EmbeddingError("503 unavailable")
    # Update v1 vs v2? Force sync attempt by changing model_name so rollback must call embedder.
    embedder._model_name = "model-a-retry"
    rb = await store.rollback("realtime", 1, actor="alice")
    assert rb.version == 1
    assert rb.embedding_sync is not None
    assert rb.embedding_sync.status == "failed"
    assert "503 unavailable" in (rb.embedding_sync.error or "")

    # Stale release guard: passing v2.release_id while active release is v1 skips overwrite.
    embedder.fail_with = None
    embedder._model_name = "model-a-stale"
    stale_res = await sync_domain_embeddings(
        pg_engine,
        "realtime",
        v2.package,
        embedder,
        expected_release_id=v2.release_id,
    )
    assert stale_res.status == "skipped"
    assert stale_res.stale_skipped is True

    # Full rebuild across all domains after switching to model-b cleans up orphan domains too.
    async with pg_engine.begin() as conn:
        await conn.execute(
            semantic_embeddings.insert().values(
                domain_code="ghost_domain",
                asset_type="domain",
                asset_key="ghost_domain",
                search_text="ghost",
                content_hash="ghosthash",
                model_name="model-a",
                embedding=_deterministic_vector("ghost"),
            )
        )

    new_embedder = FakeEmbedder(model_name="model-b")
    results, orphan_deleted = await store.rebuild_embeddings(embedder=new_embedder)
    assert orphan_deleted == 1
    assert len(results) == 1
    assert results[0].domain_code == "realtime"
    assert results[0].embedded_count == 12

    async with pg_engine.connect() as conn:
        models = (
            (await conn.execute(select(semantic_embeddings.c.model_name).distinct()))
            .scalars()
            .all()
        )
    assert models == ["model-b"]

    # Unpublished domain raises NotFoundError.
    with pytest.raises(NotFoundError):
        await store.sync_embeddings("missing_domain", embedder=new_embedder)
    with pytest.raises(NotFoundError):
        await store.rebuild_embeddings("missing_domain", embedder=new_embedder)


# ---------------------------------------------------------------------------
# 4. CLI integration tests (publish, rollback, sync-embeddings, rebuild-embeddings)
# ---------------------------------------------------------------------------


async def test_cli_embedding_commands_and_publish_hook(
    pg_engine: AsyncEngine,
    migrated_pg_url: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    store = SemanticAssetStore(pg_engine)
    await _seed_realtime_domain(store)

    monkeypatch.setenv("DATAPILOT_ENV_FILE", "none")
    monkeypatch.setenv("DATAPILOT_DATABASE_URL", migrated_pg_url)
    monkeypatch.setenv("DATAPILOT_ACTOR", "cli-user")
    for env_key in (
        EMBED_BASE_URL_ENV,
        EMBED_API_KEY_ENV,
        EMBED_MODEL_ENV,
        EMBED_DIMENSIONS_ENV,
        EMBED_BATCH_SIZE_ENV,
        EMBED_TIMEOUT_ENV,
    ):
        monkeypatch.delenv(env_key, raising=False)

    # 1) publish without Embedding env -> succeeds with skipped message.
    rc = await asyncio.to_thread(semantic_cli.main, ["publish", "--domain", "realtime"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "发布成功" in out
    assert "未配置 Embedding 服务" in out

    # 2) sync-embeddings without Embedding env -> non-zero exit code.
    rc_missing = await asyncio.to_thread(
        semantic_cli.main, ["sync-embeddings", "--domain", "realtime"]
    )
    assert rc_missing == 1
    err = capsys.readouterr().err
    assert EMBED_BASE_URL_ENV in err

    # 3) sync-embeddings & rebuild-embeddings with injected fake embedder -> exit 0 + closed.
    created_embedders: list[FakeEmbedder] = []

    def _fake_factory(*, required: bool, env: Any = None) -> FakeEmbedder:
        del required, env
        emb = FakeEmbedder(model_name="cli-model-v1")
        created_embedders.append(emb)
        return emb

    monkeypatch.setattr(semantic_cli, "_build_optional_embedder", _fake_factory)

    rc_sync = await asyncio.to_thread(
        semantic_cli.main, ["sync-embeddings", "--domain", "realtime"]
    )
    assert rc_sync == 0
    sync_out = capsys.readouterr().out
    assert "向量同步成功 (cli-model-v1)" in sync_out
    assert created_embedders[-1].closed is True

    rc_rebuild = await asyncio.to_thread(semantic_cli.main, ["rebuild-embeddings"])
    assert rc_rebuild == 0
    rebuild_out = capsys.readouterr().out
    assert "全量向量重建完成 (全部已发布模块)" in rebuild_out
    assert created_embedders[-1].closed is True

    # 4) publish when embedder fails -> exit 0 with explicit warning & recovery hint.
    def _failing_factory(*, required: bool, env: Any = None) -> FakeEmbedder:
        del required, env
        emb = FakeEmbedder(
            model_name="cli-model-v2",
            fail_with=EmbeddingError("rate limit exceeded"),
        )
        created_embedders.append(emb)
        return emb

    monkeypatch.setattr(semantic_cli, "_build_optional_embedder", _failing_factory)
    rc_fail_open = await asyncio.to_thread(semantic_cli.main, ["publish", "--domain", "realtime"])
    assert rc_fail_open == 0
    warn_out = capsys.readouterr().out
    assert warn_out and "[警告] 向量同步失败" in warn_out
    assert "sync-embeddings --domain realtime" in warn_out
    assert created_embedders[-1].closed is True


async def test_red_tier_regressions_aba_delete_db_fail_open_and_rebuild_dedup(
    pg_engine: AsyncEngine,
    migrated_pg_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1) ABA stale-delete: row inserted between Phase 1 read and Phase 3 write is still pruned.
    store = SemanticAssetStore(pg_engine)
    await _seed_realtime_domain(store)
    v1 = await store.publish("realtime", actor="alice")

    class _RaceInjectingEmbedder(FakeEmbedder):
        async def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
            async with pg_engine.begin() as conn:
                await conn.execute(
                    semantic_embeddings.insert().values(
                        domain_code="realtime",
                        asset_type="column",
                        asset_key="doris_main:tianji_bi.ads_daily|user_phone",
                        search_text="用户手机号",
                        content_hash="stale-pii-hash",
                        model_name=self.model_name,
                        embedding=_deterministic_vector("pii"),
                    )
                )
            return await super().embed_texts(texts)

    race_emb = _RaceInjectingEmbedder(model_name="race-model")
    race_res = await sync_domain_embeddings(
        pg_engine,
        "realtime",
        v1.package,
        race_emb,
        expected_release_id=v1.release_id,
    )
    assert race_res.status == "synced"
    assert race_res.deleted_count == 1
    async with pg_engine.connect() as conn:
        pii_left = await conn.scalar(
            select(func.count())
            .select_from(semantic_embeddings)
            .where(semantic_embeddings.c.asset_key == "doris_main:tianji_bi.ads_daily|user_phone")
        )
    assert pii_left == 0

    # 2) Post-commit SQLAlchemyError keeps publish fail-open.
    async def _raise_db_err(*_args: Any, **_kwargs: Any) -> Any:
        raise SQLAlchemyError("post-commit connection lost")

    from datapilot.semantic import store as store_mod

    monkeypatch.setattr(store_mod, "sync_domain_embeddings", _raise_db_err)
    fail_store = SemanticAssetStore(pg_engine, embedder=FakeEmbedder(model_name="m-db"))
    v2 = await fail_store.publish("realtime", actor="alice")
    assert v2.version == 2
    assert v2.embedding_sync is not None
    assert v2.embedding_sync.status == "failed"
    assert "post-commit connection lost" in (v2.embedding_sync.error or "")
    monkeypatch.undo()

    # 3) rebuild_all_embeddings deduplicates shared tables across domains within one run.
    await store.upsert_asset(
        AssetType.DOMAIN,
        DomainAsset(
            code="monthly_report",
            name="经营月报",
            description="月度财务核算报表",
            table_refs=["doris_main:tianji_bi.projects"],
        ),
        actor="bob",
    )
    await store.publish("monthly_report", actor="bob")

    rebuild_emb = FakeEmbedder(model_name="model-dedup")
    results, orphan_deleted = await store.rebuild_embeddings(embedder=rebuild_emb)
    assert orphan_deleted == 0
    by_domain = {item.domain_code: item for item in results}
    # monthly_report runs before realtime alphabetically -> realtime reuses projects + id.
    assert by_domain["monthly_report"].api_text_count == 3
    assert by_domain["realtime"].reused_count == 2
    assert by_domain["realtime"].api_text_count == 10

    # 4) CLI exits non-zero when sync-embeddings gets stale_skipped.
    from datapilot.semantic.embeddings import EmbeddingSyncResult

    monkeypatch.setenv("DATAPILOT_ENV_FILE", "none")
    monkeypatch.setenv("DATAPILOT_DATABASE_URL", migrated_pg_url)
    monkeypatch.setattr(
        semantic_cli,
        "_build_optional_embedder",
        lambda *, required, env=None: FakeEmbedder(model_name="cli-stale"),
    )

    async def _stale_sync(self: Any, domain_code: str, **_kw: Any) -> EmbeddingSyncResult:
        del self, _kw
        return EmbeddingSyncResult(
            domain_code=domain_code,
            status="skipped",
            model_name="cli-stale",
            stale_skipped=True,
        )

    monkeypatch.setattr(SemanticAssetStore, "sync_embeddings", _stale_sync)
    rc_stale = await asyncio.to_thread(
        semantic_cli.main, ["sync-embeddings", "--domain", "realtime"]
    )
    assert rc_stale == 1
