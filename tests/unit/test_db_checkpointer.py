"""Offline L1 unit tests for db/checkpointer.py and agent/state.py contracts."""

from __future__ import annotations

import asyncio
import json
import sys
import traceback
from datetime import UTC, datetime, timedelta
from typing import Any

import ormsgpack
import pytest
from langgraph.checkpoint.memory import InMemorySaver
from psycopg.rows import dict_row
from pydantic import ValidationError
from sqlalchemy.exc import ArgumentError

from datapilot.agent.state import (
    AgentEvent,
    AgentEventType,
    AgentGraphState,
    AgentTurnRequest,
    AgentTurnResult,
    AnalysisOutline,
    AskUserDecision,
    AskUserPayload,
    AuditStoreProtocol,
    ChartBlockPayload,
    DataExecutorProtocol,
    LineageManagerProtocol,
    LlmRouterProtocol,
    OutlineDecision,
    PreferenceManagerProtocol,
    ProtectedWorkingMemory,
    SemanticRetrieverProtocol,
    SemanticStoreProtocol,
    SkillRegistryProtocol,
    SqlExecutionEventPayload,
    ToolRuntimeDeps,
)
from datapilot.core.contracts import (
    Additivity,
    ChartEncodings,
    ChartSpec,
    ChartType,
    ColumnMeta,
    DataObjectMeta,
    LogicalDataType,
)
from datapilot.core.errors import FailClosedError
from datapilot.core.security import RowFilter, TableGrant, UserContext
from datapilot.data.executor import DataExecutor
from datapilot.data.guardrails.models import TableGuardrailSpec
from datapilot.db import (
    DatabaseSettings,
    PostgresCheckpointerManager,
    create_postgres_checkpointer,
    normalize_psycopg_conninfo,
)
from datapilot.llm.router import LlmRouter
from datapilot.memory.lineage import LineageManager
from datapilot.memory.models import (
    LineageRecord,
    LineageStatus,
    PreferenceSourceLevel,
    ResolvedPreference,
)
from datapilot.memory.preferences import PreferenceManager
from datapilot.observability.audit import AuditStore
from datapilot.semantic.models import (
    BusinessEvent,
    BusinessRule,
    CertifiedFewShot,
    ColumnCatalogEntry,
    MetricRoute,
    RetrievedContext,
    SemanticMetric,
    SemanticTerm,
    TableCatalogEntry,
    ValueAnchor,
)
from datapilot.semantic.retriever import SemanticRetriever
from datapilot.semantic.skills import SkillRegistry
from datapilot.semantic.store import SemanticStore


class _StubAsyncPool:
    def __init__(
        self,
        conninfo: str,
        *,
        min_size: int,
        max_size: int,
        timeout: float,
        kwargs: dict[str, Any],
        events: list[str],
    ) -> None:
        self.conninfo = conninfo
        self.min_size = min_size
        self.max_size = max_size
        self.timeout = timeout
        self.kwargs = kwargs
        self._events = events
        self.open_calls: list[tuple[bool, float]] = []
        self.close_calls = 0

    async def open(self, wait: bool = False, timeout: float = 30.0) -> None:
        self.open_calls.append((wait, timeout))
        self._events.append("pool.open")

    async def close(self) -> None:
        self.close_calls += 1
        self._events.append("pool.close")


class _StubSaver(InMemorySaver):
    def __init__(self, pool: Any, events: list[str], *, fail_setup: bool = False) -> None:
        super().__init__()
        self.pool = pool
        self._events = events
        self._fail_setup = fail_setup
        self.setup_calls = 0

    async def setup(self) -> None:
        self.setup_calls += 1
        self._events.append("saver.setup")
        if self._fail_setup:
            raise RuntimeError("simulated setup failure")


def test_normalize_psycopg_conninfo_converts_valid_urls() -> None:
    basic = "postgresql+psycopg://dp_user:TopSecret!1@127.0.0.1:15432/datapilot"
    assert (
        normalize_psycopg_conninfo(basic)
        == "postgresql://dp_user:TopSecret!1@127.0.0.1:15432/datapilot"
    )

    with_params = (
        "  postgresql+psycopg://dp_user:p%40ss%3A1@127.0.0.1:15432/datapilot"
        "?sslmode=disable&application_name=datapilot  "
    )
    assert (
        normalize_psycopg_conninfo(with_params)
        == "postgresql://dp_user:p%40ss%3A1@127.0.0.1:15432/datapilot"
        "?sslmode=disable&application_name=datapilot"
    )


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "postgresql+asyncpg://dp_user:SecretPass123@127.0.0.1:15432/datapilot",
        "postgresql://dp_user:SecretPass123@127.0.0.1:15432/datapilot",
        "sqlite:///tmp/local.db",
        "mysql+pymysql://root:SecretPass123@127.0.0.1:13306/db",
        "postgresql+psycopg://",
        "postgresql+psycopg://u:SecretPass123@127.0.0.1:badport/datapilot",
        "postgresql+psycopg://u:SecretPass123@[::1/datapilot",
        "postgresql+psycopg://u:SecretPass123@:15432/datapilot",
        "postgresql+psycopg://u:SecretPass123@127.0.0.1:15432/",
        "postgresql+psycopg://u:SecretPass123@127.0.0.1:0/datapilot",
        "postgresql+psycopg://u:SecretPass123@127.0.0.1:65536/datapilot",
        "postgresql+psycopg://u:SecretPass123@127.0.0.1:99999/datapilot",
        "postgresql+psycopg://u:SecretPass123@127.0.0.1:15432/datapilot\nfoo",
        "postgresql+psycopg://u:SecretPass123@127.0.0.1:15432/datapilot\rbar",
        "postgresql+psycopg://u:SecretPass123@127.0.0.1:15432/datapilot\x00baz",
        "secret pass://u:SecretPass123@127.0.0.1:15432/datapilot",
        "user:SecretPass123@127.0.0.1:15432/datapilot",
        f"{'x' * 40}://u:SecretPass123@127.0.0.1:15432/datapilot",
    ],
)
def test_normalize_psycopg_conninfo_rejects_invalid_urls_without_password_leak(
    bad_url: str,
) -> None:
    with pytest.raises(FailClosedError) as exc_info:
        normalize_psycopg_conninfo(bad_url)
    assert exc_info.value.code == "INVALID_DATABASE_URL"
    assert exc_info.value.__cause__ is None
    assert "SecretPass123" not in str(exc_info.value)
    assert "secret pass" not in str(exc_info.value)
    assert "SecretPass123" not in "".join(traceback.format_exception(exc_info.value))


def test_normalize_psycopg_conninfo_redacts_password_on_make_url_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "HiddenCheckpointSecret#77"
    raw_url = f"postgresql+psycopg://dp_user:{secret}@127.0.0.1:15432/datapilot"

    def _boom(value: str) -> Any:
        raise ArgumentError(f"Cannot parse URL: {value}")

    monkeypatch.setattr("datapilot.db.checkpointer.make_url", _boom)
    with pytest.raises(FailClosedError) as exc_info:
        normalize_psycopg_conninfo(raw_url)
    assert exc_info.value.code == "INVALID_DATABASE_URL"
    assert exc_info.value.__cause__ is None
    assert secret not in str(exc_info.value)
    assert secret not in "".join(traceback.format_exception(exc_info.value))


async def test_postgres_checkpointer_manager_lifecycle_and_options() -> None:
    secret = "PoolSecret#99"
    settings = DatabaseSettings(
        database_url=f"postgresql+psycopg://dp_user:{secret}@127.0.0.1:15432/datapilot",
        pool_size=6,
        pool_timeout=12.5,
    )
    events: list[str] = []
    created_pools: list[_StubAsyncPool] = []
    created_savers: list[_StubSaver] = []

    def _pool_factory(
        conninfo: str,
        *,
        min_size: int,
        max_size: int,
        timeout: float,
        kwargs: dict[str, Any],
    ) -> _StubAsyncPool:
        pool = _StubAsyncPool(
            conninfo,
            min_size=min_size,
            max_size=max_size,
            timeout=timeout,
            kwargs=kwargs,
            events=events,
        )
        created_pools.append(pool)
        return pool

    def _saver_factory(pool: Any) -> _StubSaver:
        events.append("saver.init")
        saver = _StubSaver(pool, events)
        created_savers.append(saver)
        return saver

    manager = create_postgres_checkpointer(
        settings,
        min_size=2,
        pool_factory=_pool_factory,
        saver_factory=_saver_factory,
    )
    assert isinstance(manager, PostgresCheckpointerManager)
    assert secret not in repr(manager)
    assert secret not in str(manager)
    assert manager.is_open is False
    with pytest.raises(RuntimeError):
        _ = manager.saver

    async with manager as active:
        assert active is manager
        assert manager.is_open is True
        if sys.platform == "win32":
            assert isinstance(
                asyncio.get_event_loop_policy(), asyncio.WindowsSelectorEventLoopPolicy
            )
        # Idempotent second open() must not recreate pool or re-run setup().
        same_saver = await manager.open()
        assert same_saver is manager.saver
        assert same_saver is created_savers[0]

    assert manager.is_open is False
    assert events == ["pool.open", "saver.init", "saver.setup", "pool.close"]
    assert len(created_pools) == 1
    pool = created_pools[0]
    assert pool.conninfo == f"postgresql://dp_user:{secret}@127.0.0.1:15432/datapilot"
    assert pool.min_size == 2
    assert pool.max_size == 6
    assert pool.timeout == 12.5
    assert pool.kwargs == {
        "autocommit": True,
        "prepare_threshold": 0,
        "row_factory": dict_row,
    }
    assert pool.open_calls == [(True, 12.5)]
    assert pool.close_calls == 1
    assert created_savers[0].setup_calls == 1
    with pytest.raises(RuntimeError):
        _ = manager.saver


async def test_postgres_checkpointer_manager_closes_pool_when_setup_fails() -> None:
    events: list[str] = []
    pools: list[_StubAsyncPool] = []

    def _pool_factory(conninfo: str, **kwargs: Any) -> _StubAsyncPool:
        pool = _StubAsyncPool(conninfo, events=events, **kwargs)
        pools.append(pool)
        return pool

    def _failing_saver_factory(pool: Any) -> _StubSaver:
        return _StubSaver(pool, events, fail_setup=True)

    manager = create_postgres_checkpointer(
        database_url="postgresql+psycopg://dp_user:Pass123@127.0.0.1:15432/datapilot",
        pool_factory=_pool_factory,
        saver_factory=_failing_saver_factory,
    )
    with pytest.raises(RuntimeError, match="simulated setup failure"):
        await manager.open()
    assert manager.is_open is False
    assert events == ["pool.open", "saver.setup", "pool.close"]
    assert pools[0].close_calls == 1


async def test_postgres_checkpointer_manager_scrubs_credentials_on_open_and_setup_errors() -> None:
    """Medium #6 regression: open()/setup() errors echoing conninfo or password must be redacted."""
    secret = "TopLeakySecret#42"
    raw_url = f"postgresql+psycopg://dp_user:{secret}@127.0.0.1:15432/datapilot"
    events: list[str] = []

    class _LeakyPool(_StubAsyncPool):
        async def open(self, wait: bool = False, timeout: float = 30.0) -> None:
            self._events.append("pool.open")
            raise RuntimeError(f"failed to connect to {self.conninfo}")

    manager_open = create_postgres_checkpointer(
        database_url=raw_url,
        pool_factory=lambda conninfo, **kw: _LeakyPool(conninfo, events=events, **kw),
        saver_factory=lambda pool: _StubSaver(pool, events),
    )
    with pytest.raises(FailClosedError) as open_exc:
        await manager_open.open()
    assert open_exc.value.code == "CHECKPOINTER_OPEN_FAILED"
    assert open_exc.value.__cause__ is None
    assert secret not in str(open_exc.value)
    assert secret not in "".join(traceback.format_exception(open_exc.value))
    assert events == ["pool.open", "pool.close"]

    events2: list[str] = []

    class _LeakySaver(_StubSaver):
        async def setup(self) -> None:
            self._events.append("saver.setup")
            try:
                raise ValueError(f"libpq auth failed for password={secret}")
            except ValueError as inner:
                raise RuntimeError("setup aborted") from inner

    manager_setup = create_postgres_checkpointer(
        database_url=raw_url,
        pool_factory=lambda conninfo, **kw: _StubAsyncPool(conninfo, events=events2, **kw),
        saver_factory=lambda pool: _LeakySaver(pool, events2),
    )
    with pytest.raises(FailClosedError) as setup_exc:
        await manager_setup.open()
    assert setup_exc.value.code == "CHECKPOINTER_OPEN_FAILED"
    assert setup_exc.value.__cause__ is None
    assert secret not in str(setup_exc.value)
    assert secret not in "".join(traceback.format_exception(setup_exc.value))
    assert events2 == ["pool.open", "saver.setup", "pool.close"]

    def _leaky_pool_factory(conninfo: str, **kw: Any) -> Any:
        del kw
        raise RuntimeError(f"pool factory rejected conninfo={conninfo}")

    manager_factory = create_postgres_checkpointer(
        database_url=raw_url,
        pool_factory=_leaky_pool_factory,
        saver_factory=lambda pool: _StubSaver(pool, []),
    )
    with pytest.raises(FailClosedError) as factory_exc:
        await manager_factory.open()
    assert factory_exc.value.code == "CHECKPOINTER_OPEN_FAILED"
    assert factory_exc.value.__cause__ is None
    assert secret not in str(factory_exc.value)
    assert secret not in "".join(traceback.format_exception(factory_exc.value))


async def test_postgres_checkpointer_manager_validation_and_skip_setup() -> None:
    events: list[str] = []
    manager = create_postgres_checkpointer(
        setup_on_open=False,
        pool_factory=lambda conninfo, **kw: _StubAsyncPool(conninfo, events=events, **kw),
        saver_factory=lambda pool: _StubSaver(pool, events),
    )
    async with manager:
        assert manager.is_open is True
    assert events == ["pool.open", "pool.close"]

    with pytest.raises(ValueError):
        create_postgres_checkpointer(
            settings=DatabaseSettings(),
            database_url="postgresql+psycopg://dp:pw@127.0.0.1:15432/datapilot",
        )
    with pytest.raises(ValueError):
        PostgresCheckpointerManager(min_size=0)
    with pytest.raises(ValueError):
        PostgresCheckpointerManager(min_size=4, max_size=2)


def _sample_working_memory() -> ProtectedWorkingMemory:
    now = datetime(2026, 6, 15, 8, 30, tzinfo=UTC)
    col_dt = ColumnCatalogEntry(
        id="col-1",
        table_id="tbl-1",
        column_name="dt",
        data_type="date",
        logical_type=LogicalDataType.TEMPORAL,
        is_partition_key=True,
        is_time_column=True,
        status="certified",
    )
    col_spend = ColumnCatalogEntry(
        id="col-2",
        table_id="tbl-1",
        column_name="spend",
        data_type="decimal(18,2)",
        logical_type=LogicalDataType.NUMERIC,
        additivity=Additivity.ADDITIVE,
        status="certified",
    )
    table_entry = TableCatalogEntry(
        id="tbl-1",
        datasource_id="ds-doris",
        dialect="doris",
        table_fqn="analytics.fact_ads",
        display_name="Ad Spend Fact",
        table_role="fact",
        primary_key=("dt",),
        partition_column="dt",
        time_columns=("dt",),
        columns=(col_dt, col_spend),
        status="certified",
    )
    spec = table_entry.to_guardrail_spec()
    metric = SemanticMetric(
        id="m-1",
        name="roas",
        display_name="ROAS",
        synonyms=("return_on_ad_spend",),
        expression="SUM(revenue) / NULLIF(SUM(spend), 0)",
        additivity=Additivity.NON_ADDITIVE,
        routes=(
            MetricRoute(
                table_fqn="analytics.fact_ads",
                priority=1,
                expression="SUM(revenue) / NULLIF(SUM(spend), 0)",
                grain=("dt",),
                filters=(RowFilter(column="is_deleted", op="eq", values=(0,)),),
            ),
        ),
        status="certified",
    )
    rule = BusinessRule(
        id="r-1",
        rule_key="attribution_window",
        name="7d Attribution Maturity",
        rule_body="Last 3 days revenue is immature and must carry a caveat.",
        applies_to_metrics=("roas",),
    )
    event = BusinessEvent(
        id="e-1",
        event_key="ios_tracking_shift",
        title="Tracking Change",
        start_time=now - timedelta(days=5),
        end_time=now - timedelta(days=1),
        affected_metrics=("roas",),
    )
    anchor = ValueAnchor(
        id="va-1",
        table_id="tbl-1",
        table_fqn="analytics.fact_ads",
        column_name="country",
        raw_value="US",
        display_label="United States",
        frequency=100,
    )
    fewshot = CertifiedFewShot(
        id="fs-1",
        question="Daily spend last 7 days",
        sql="SELECT dt, SUM(spend) AS spend FROM analytics.fact_ads GROUP BY dt",
        dialect="doris",
        referenced_tables=("analytics.fact_ads",),
    )
    pref = ResolvedPreference(
        preference_key="display.currency",
        preference_value="USD",
        source_level=PreferenceSourceLevel.USER,
        preference_id="pref-1",
        description="Prefer USD",
    )
    obj_active = DataObjectMeta(
        obj_id="obj_1",
        source_kind="warehouse",
        upstream_ids=(),
        filter_signature="dt>=2026-06-08",
        parquet_uri="/tmp/obj_1.parquet",
        columns=(
            ColumnMeta(name="dt", data_type=LogicalDataType.TEMPORAL),
            ColumnMeta(
                name="spend",
                data_type=LogicalDataType.NUMERIC,
                additivity=Additivity.ADDITIVE,
            ),
        ),
        row_count=7,
        created_at=now,
    )
    obj_stale = DataObjectMeta(
        obj_id="obj_old",
        source_kind="warehouse",
        upstream_ids=(),
        parquet_uri="/tmp/obj_old.parquet",
        columns=(ColumnMeta(name="dt", data_type=LogicalDataType.TEMPORAL),),
        row_count=1,
        created_at=now - timedelta(days=2),
    )
    return ProtectedWorkingMemory(
        tables=(table_entry,),
        visible_tables=("analytics.fact_ads",),
        table_specs={"analytics.fact_ads": spec},
        terms=(SemanticTerm(id="t-1", name="spend", display_name="Ad Spend"),),
        metrics=(metric,),
        rules=(rule,),
        events=(event,),
        value_anchors=(anchor,),
        fewshots=(fewshot,),
        catalog_directory=("analytics.fact_ads: Ad Spend Fact",),
        active_preferences=(pref,),
        data_objects=(obj_active, obj_stale),
        lineage_statuses={"obj_1": LineageStatus.ACTIVE, "obj_old": LineageStatus.STALE},
        lineage_stale_reasons={"obj_old": "cross_day"},
        missing_entities=("offline_store_sales",),
        semantic_version="v2",
    )


def test_protected_working_memory_json_and_msgpack_roundtrip_and_helpers() -> None:
    memory = _sample_working_memory()
    state_dict = memory.to_state_dict()

    json_roundtrip = json.loads(json.dumps(state_dict, ensure_ascii=False))
    restored_from_json = ProtectedWorkingMemory.from_state_dict(json_roundtrip)
    assert restored_from_json == memory
    assert isinstance(restored_from_json.table_specs["analytics.fact_ads"], TableGuardrailSpec)

    packed = ormsgpack.packb(state_dict)
    restored_from_msgpack = ProtectedWorkingMemory.from_state_dict(ormsgpack.unpackb(packed))
    assert restored_from_msgpack == memory
    assert ProtectedWorkingMemory.from_state_dict(None) == ProtectedWorkingMemory()

    active_objs = memory.active_data_objects()
    assert [obj.obj_id for obj in active_objs] == ["obj_1"]

    # Verify with_lineage_records syncs status & stale reason cleanly.
    now = datetime(2026, 6, 15, 10, 0, tzinfo=UTC)
    synced = memory.with_lineage_records(
        [
            LineageRecord(
                meta=memory.data_objects[0],
                session_id="sess-1",
                status=LineageStatus.ACTIVE,
                expires_at=now + timedelta(hours=24),
            ),
            LineageRecord(
                meta=memory.data_objects[1],
                session_id="sess-1",
                status=LineageStatus.EXPIRED,
                stale_reason="ttl_expired",
                expires_at=now - timedelta(hours=1),
            ),
        ]
    )
    assert synced.lineage_statuses == {
        "obj_1": LineageStatus.ACTIVE,
        "obj_old": LineageStatus.EXPIRED,
    }
    assert synced.lineage_stale_reasons == {"obj_old": "ttl_expired"}
    assert [obj.obj_id for obj in synced.active_data_objects()] == ["obj_1"]

    # Verify merge_retrieved_context adds new entries and deduplicates existing ones.
    extra_ctx = RetrievedContext(
        tables=memory.tables,
        table_specs=memory.table_specs,
        metrics=memory.metrics,
        rules=(
            BusinessRule(
                id="r-2",
                rule_key="currency_rule",
                name="Currency Rule",
                rule_body="All spend is stored in USD.",
            ),
        ),
        catalog_directory=("analytics.fact_ads: Ad Spend Fact", "analytics.dim_geo: Geo"),
    )
    merged = memory.merge_retrieved_context(extra_ctx)
    assert len(merged.tables) == 1
    assert len(merged.metrics) == 1
    assert [r.rule_key for r in merged.rules] == ["attribution_window", "currency_rule"]
    assert merged.catalog_directory == (
        "analytics.fact_ads: Ad Spend Fact",
        "analytics.dim_geo: Geo",
    )


def test_agent_graph_state_and_contracts_json_msgpack_roundtrip() -> None:
    user_ctx = UserContext(
        user_id="u-1",
        dept_id="growth",
        roles=frozenset({"analyst"}),
        table_grants={
            "analytics.fact_ads": TableGrant(
                allowed_columns=frozenset({"dt", "spend", "country"}),
                row_filters=(RowFilter(column="country", op="eq", values=("US",)),),
            )
        },
    )
    req = AgentTurnRequest(
        session_id="sess-100",
        question="Why did US spend change last week?",
        user_context=user_ctx,
        mode="deep",
        current_instructions={"display.currency": "USD"},
        reference_time=datetime(2026, 6, 15, 9, 0),
    )
    assert req.reference_time is not None and req.reference_time.tzinfo is UTC

    outline = AnalysisOutline(
        objective="Break down US spend changes over last 7 days",
        planned_steps=("Fetch daily spend", "Compare by campaign"),
        target_tables=("analytics.fact_ads",),
        target_metrics=("roas",),
        planned_charts=("line",),
        caveats=("Last 3 days attribution immature",),
    )
    decision = OutlineDecision(action="revise", feedback="  Add channel breakdown  ")
    assert decision.feedback == "Add channel breakdown"

    ask = AskUserPayload(question="Which region?", options=("US", "EU", "US"), reason=" Ambiguous ")
    assert ask.options == ("US", "EU")
    assert ask.reason == "Ambiguous"
    assert AskUserDecision(answer="US").cancelled is False
    assert AskUserDecision(answer="", cancelled=True).cancelled is True
    with pytest.raises(ValidationError):
        AskUserDecision(answer="   ", cancelled=False)

    sql_payload = SqlExecutionEventPayload(
        tool_name="run_warehouse_sql",
        datasource_id="ds-doris",
        engine="doris",
        raw_sql="SELECT dt, SUM(spend) FROM analytics.fact_ads GROUP BY dt",
        executed_sql="SELECT dt, SUM(spend) FROM (SELECT * FROM analytics.fact_ads) AS _rls",
        rls_applied=True,
        obj_id="obj_1",
        row_count=7,
        elapsed_ms=42.5,
        decision="allowed",
    )
    chart_payload = ChartBlockPayload(
        spec=ChartSpec(
            chart_type=ChartType.LINE,
            obj_id="obj_1",
            title="Daily Spend",
            encodings=ChartEncodings(x="dt", y=("spend",)),
        ),
        eligible_chart_types=(ChartType.LINE, ChartType.BAR, ChartType.TABLE),
        template_config={"legend_position": "top"},
        caption="Daily US ad spend",
    )
    with pytest.raises(ValidationError):
        ChartBlockPayload(
            spec=chart_payload.spec,
            eligible_chart_types=(ChartType.LINE,),
            caption="<script>alert(1)</script>",
        )

    event = AgentEvent(
        event_type=AgentEventType.SQL_EXECUTED,
        trace_id="trace-1",
        session_id="sess-100",
        step=1,
        payload=sql_payload.model_dump(mode="json"),
    )
    result = AgentTurnResult(
        trace_id="trace-1",
        session_id="sess-100",
        status="ok",
        mode="deep",
        answer_text="Daily spend totaled 100 USD.",
        charts=(chart_payload,),
        sql_logs=(sql_payload,),
        outline=outline,
        grounding_passed=True,
        judge_status="passed",
        active_obj_ids=("obj_1",),
    )
    assert AgentTurnResult.model_validate(result.model_dump(mode="json")) == result

    graph_state: AgentGraphState = {
        "trace_id": "trace-1",
        "session_id": req.session_id,
        "question": req.question,
        "requested_mode": req.mode,
        "resolved_mode": "deep",
        "user_context": req.user_context.model_dump(mode="json"),
        "current_instructions": dict(req.current_instructions),
        "auto_approve_outline": req.auto_approve_outline,
        "max_context_tokens": req.max_context_tokens,
        "reference_time": req.reference_time.isoformat(),
        "messages": [{"role": "user", "content": req.question}],
        "rolling_summary": "",
        "compaction_count": 0,
        "last_compaction_tier": None,
        "working_memory": _sample_working_memory().to_state_dict(),
        "loaded_skills": {},
        "answerable": True,
        "answerable_coverage": 1.0,
        "answerable_reason": "covered",
        "outline": outline.model_dump(mode="json"),
        "outline_approved": True,
        "outline_revision_count": 0,
        "outline_feedback": "",
        "pending_interrupt": None,
        "step_count": 1,
        "sql_retry_count": 0,
        "consecutive_invalid_args": 0,
        "tool_error_count": 0,
        "call_signature_counts": {"run_warehouse_sql:abc": 1},
        "last_call_signature": "run_warehouse_sql:abc",
        "consecutive_repeat_count": 1,
        "brake_reason": None,
        "charts": [chart_payload.model_dump(mode="json")],
        "sql_logs": [sql_payload.model_dump(mode="json")],
        "proposed_preferences": [],
        "events": [event.model_dump(mode="json")],
        "prompt_tokens": 200,
        "completion_tokens": 50,
        "total_tokens": 250,
        "draft_answer": result.answer_text,
        "answer_text": result.answer_text,
        "grounding_passed": True,
        "grounding_rewrite_count": 0,
        "judge_status": "passed",
        "judge_findings": [],
        "judge_revision_count": 0,
        "risk_banner": None,
        "status": "ok",
        "error_code": None,
        "error_message": None,
    }

    assert json.loads(json.dumps(graph_state, ensure_ascii=False)) == graph_state
    assert ormsgpack.unpackb(ormsgpack.packb(graph_state)) == graph_state
    assert UserContext.model_validate(graph_state["user_context"]) == user_ctx


def test_tool_runtime_deps_validation_and_protocol_conformance() -> None:
    def _static_protocol_check(
        llm: LlmRouter,
        retriever: SemanticRetriever,
        store: SemanticStore,
        skills: SkillRegistry,
        executor: DataExecutor,
        lineage: LineageManager,
        prefs: PreferenceManager,
        audit: AuditStore,
    ) -> ToolRuntimeDeps:
        p_llm: LlmRouterProtocol = llm
        p_ret: SemanticRetrieverProtocol = retriever
        p_store: SemanticStoreProtocol = store
        p_skills: SkillRegistryProtocol = skills
        p_exec: DataExecutorProtocol = executor
        p_lin: LineageManagerProtocol = lineage
        p_pref: PreferenceManagerProtocol = prefs
        p_audit: AuditStoreProtocol = audit
        return ToolRuntimeDeps(
            llm_router=p_llm,
            retriever=p_ret,
            data_executor=p_exec,
            semantic_store=p_store,
            skill_registry=p_skills,
            lineage_manager=p_lin,
            preference_manager=p_pref,
            audit_store=p_audit,
        )

    assert callable(_static_protocol_check)

    stub: Any = object()
    deps = ToolRuntimeDeps(llm_router=stub, retriever=stub, data_executor=stub)
    assert deps.default_datasource_id == "default"
    assert deps.max_context_tokens == 128_000
    assert deps.token_counter.count_text("hello") > 0

    with pytest.raises(ValueError):
        ToolRuntimeDeps(
            llm_router=stub, retriever=stub, data_executor=stub, default_datasource_id="   "
        )
    with pytest.raises(ValueError):
        ToolRuntimeDeps(llm_router=stub, retriever=stub, data_executor=stub, max_context_tokens=0)
