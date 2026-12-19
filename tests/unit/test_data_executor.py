"""Offline end-to-end tests for DataExecutor (real guardrails, Parquet, DuckDB, post-gates)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from datapilot.core.contracts import Additivity, LogicalDataType
from datapilot.core.errors import FailClosedError, RecoverableToolError
from datapilot.core.security import RowFilter, TableGrant, UserContext
from datapilot.data import (
    CostCheckResult,
    DataExecutor,
    GuardrailContext,
    ParquetStore,
    RawQueryResult,
    SqlCacheEntry,
    TableGuardrailSpec,
    build_sql_cache_key,
)


class FakeWarehouseAdapter:
    """In-memory WarehouseAdapter stub recording call order and SQL payloads."""

    def __init__(
        self,
        dialect: str,
        handler: Callable[[str, int], RawQueryResult],
        *,
        cost_result: CostCheckResult | None = None,
    ) -> None:
        self._dialect = dialect
        self._handler = handler
        self._cost_result = cost_result or CostCheckResult(
            allowed=True, dialect=dialect, summary="ok"
        )
        self.events: list[tuple[str, str]] = []
        self.execute_max_rows: list[int] = []

    @property
    def dialect(self) -> str:
        return self._dialect

    async def ping(self) -> bool:
        self.events.append(("ping", ""))
        return True

    async def check_cost(self, sql: str) -> CostCheckResult:
        self.events.append(("check_cost", sql))
        return self._cost_result

    async def execute_query(self, sql: str, *, max_rows: int = 10_000) -> RawQueryResult:
        self.events.append(("execute_query", sql))
        self.execute_max_rows.append(max_rows)
        return self._handler(sql, max_rows)

    async def show_create_table(self, table_fqn: str) -> str:
        self.events.append(("show_create_table", table_fqn))
        return f"CREATE TABLE `{table_fqn}` (`id` BIGINT)"


def _ads_context(
    *,
    dialect: str = "mysql",
    project_ids: tuple[int, ...] = (9,),
    semantic_version: str = "v1",
    required_filters: tuple[RowFilter, ...] = (),
) -> GuardrailContext:
    user = UserContext(
        user_id="u_analyst",
        dept_id="growth",
        roles=frozenset({"analyst"}),
        table_grants={
            "google_ads_daily": TableGrant(
                allowed_columns=frozenset(
                    {
                        "stat_date",
                        "project_id",
                        "country_code",
                        "campaign_name",
                        "cost_micros",
                        "clicks",
                        "ctr",
                        "is_deleted",
                    }
                ),
                pii_columns=frozenset({"secret_token"}),
                row_filters=(RowFilter(column="project_id", op="in", values=project_ids),),
            ),
        },
    )
    spec = TableGuardrailSpec(
        table_fqn="google_ads_daily",
        table_role="fact",
        primary_key=("stat_date", "project_id", "country_code"),
        partition_column="stat_date",
        partition_format="date",
        max_partition_span_days=31,
        column_additivity={
            "cost_micros": Additivity.ADDITIVE,
            "clicks": Additivity.ADDITIVE,
            "ctr": Additivity.NON_ADDITIVE,
        },
        time_columns=frozenset({"stat_date"}),
        required_filters=required_filters,
    )
    return GuardrailContext(
        dialect=dialect,
        user_context=user,
        visible_tables=frozenset({"google_ads_daily"}),
        table_specs={"google_ads_daily": spec},
        semantic_version=semantic_version,
    )


async def test_executor_single_source_pipeline_rls_parquet_and_preview_truncation(
    tmp_path: Path,
) -> None:
    store = ParquetStore(tmp_path / "parquet")
    executor = DataExecutor(store)
    ctx = _ads_context()
    long_name = "C" * 260
    rows = [
        {
            "stat_date": date(2026, 8, 1),
            "project_id": 9,
            "country_code": f"C{idx:02d}",
            "campaign_name": long_name if idx == 0 else f"camp_{idx}",
            "cost_micros": 1_000_000 * (idx + 1),
            "ctr": 0.015,
        }
        for idx in range(55)
    ]
    adapter = FakeWarehouseAdapter(
        "mysql",
        lambda _sql, _max: RawQueryResult(
            columns=(
                "stat_date",
                "project_id",
                "country_code",
                "campaign_name",
                "cost_micros",
                "ctr",
            ),
            rows=rows,
            elapsed_ms=12.5,
        ),
    )
    sql = (
        "SELECT stat_date, project_id, country_code, campaign_name, cost_micros, ctr "
        "FROM google_ads_daily "
        "WHERE stat_date BETWEEN '2026-08-01' AND '2026-08-03' "
        "AND (project_id = 5 OR project_id = 9)"
    )
    result = await executor.run_warehouse_sql(
        sql,
        adapter,
        ctx,
        obj_id="wh_ads_55",
        column_additivity={"ctr": Additivity.NON_ADDITIVE},
    )
    assert [ev[0] for ev in adapter.events] == ["check_cost", "execute_query"]
    assert "project_id IN (9)" in adapter.events[0][1]
    assert adapter.events[0][1] == result.guardrail.safe_sql
    assert adapter.events[1][1] == result.guardrail.safe_sql
    assert result.guardrail.rewritten_rls is True
    assert result.meta.obj_id == "wh_ads_55"
    assert result.meta.source_kind == "warehouse"
    assert result.meta.row_count == 55
    col_map = result.meta.column_map()
    assert col_map["cost_micros"].data_type is LogicalDataType.NUMERIC
    assert col_map["cost_micros"].additivity is Additivity.ADDITIVE
    assert col_map["ctr"].additivity is Additivity.NON_ADDITIVE
    stored_rows = store.read_rows(result.meta)
    assert len(stored_rows) == 55
    assert stored_rows[0]["campaign_name"] == long_name
    assert result.preview.total_rows == 55
    assert result.preview.shown_rows == 40
    assert result.preview.truncated_rows is True
    assert result.preview.truncated_chars is True
    assert len(result.preview.rows[0]["campaign_name"]) == 200
    assert len(result.preview.rendered_text) <= 8000
    assert result.zero_row_probes == ()
    assert result.elapsed_ms == 12.5


async def test_executor_blocks_dialect_mismatch_cost_rejection_and_select_null(
    tmp_path: Path,
) -> None:
    executor = DataExecutor(ParquetStore(tmp_path / "parquet"))
    ctx = _ads_context(dialect="mysql")
    doris_adapter = FakeWarehouseAdapter(
        "doris", lambda _sql, _max: RawQueryResult(columns=("a",), rows=[{"a": 1}])
    )
    with pytest.raises(FailClosedError) as exc_dialect:
        await executor.run_warehouse_sql(
            "SELECT project_id FROM google_ads_daily WHERE stat_date = '2026-08-01'",
            doris_adapter,
            ctx,
        )
    assert exc_dialect.value.code == "DIALECT_MISMATCH"
    assert doris_adapter.events == []

    rejected_adapter = FakeWarehouseAdapter(
        "mysql",
        lambda _sql, _max: RawQueryResult(columns=("project_id",), rows=[{"project_id": 9}]),
        cost_result=CostCheckResult(allowed=False, dialect="mysql", summary="Full table scan"),
    )
    with pytest.raises(RecoverableToolError) as exc_cost:
        await executor.run_warehouse_sql(
            "SELECT project_id FROM google_ads_daily WHERE stat_date = '2026-08-01'",
            rejected_adapter,
            ctx,
        )
    assert exc_cost.value.code == "COST_CHECK_REJECTED"
    assert [ev[0] for ev in rejected_adapter.events] == ["check_cost"]

    null_adapter = FakeWarehouseAdapter(
        "mysql",
        lambda _sql, _max: RawQueryResult(columns=("cost",), rows=[{"cost": None}]),
    )
    with pytest.raises(RecoverableToolError) as exc_null:
        await executor.run_warehouse_sql("SELECT NULL AS cost", null_adapter, ctx)
    assert exc_null.value.code == "SELECT_NULL_CHEAT"
    assert list((tmp_path / "parquet").glob("*.parquet")) == []


async def test_executor_cached_sql_mandatory_revalidation_and_policy_fail_closed(
    tmp_path: Path,
) -> None:
    executor = DataExecutor(ParquetStore(tmp_path / "parquet"))
    ctx_v1 = _ads_context(project_ids=(9,), semantic_version="v1")
    sql = (
        "SELECT project_id, clicks FROM google_ads_daily "
        "WHERE stat_date BETWEEN '2026-08-01' AND '2026-08-03'"
    )
    adapter = FakeWarehouseAdapter(
        "mysql",
        lambda _sql, _max: RawQueryResult(
            columns=("project_id", "clicks"), rows=[{"project_id": 9, "clicks": 120}]
        ),
    )
    first = await executor.run_warehouse_sql(sql, adapter, ctx_v1, obj_id="wh_first")
    entry = SqlCacheEntry(
        cache_key=first.guardrail.cache_key,
        sql=sql,
        dialect="mysql",
        rls_policy_hash=ctx_v1.user_context.rls_policy_hash,
        semantic_version="v1",
    )
    second = await executor.run_warehouse_sql(
        "", adapter, ctx_v1, obj_id="wh_cached_hit", cached_entry=entry
    )
    assert second.guardrail.safe_sql == first.guardrail.safe_sql
    assert second.meta.row_count == 1

    # Policy change invalidates cached entry fail-closed before touching adapter.
    ctx_other_policy = _ads_context(project_ids=(5,), semantic_version="v1")
    events_before = len(adapter.events)
    with pytest.raises(FailClosedError) as exc_policy:
        await executor.run_warehouse_sql(
            sql, adapter, ctx_other_policy, obj_id="wh_bad_policy", cached_entry=entry
        )
    assert exc_policy.value.code == "SQL_CACHE_POLICY_MISMATCH"
    assert len(adapter.events) == events_before

    # Tampered cache key or mismatched SQL payload fails closed.
    bad_entry = entry.model_copy(
        update={"cache_key": build_sql_cache_key("SELECT 1", "other", "v1")}
    )
    with pytest.raises(FailClosedError) as exc_key:
        await executor.run_warehouse_sql(
            sql, adapter, ctx_v1, obj_id="wh_bad_key", cached_entry=bad_entry
        )
    assert exc_key.value.code == "SQL_CACHE_KEY_MISMATCH"
    with pytest.raises(FailClosedError) as exc_payload:
        await executor.run_warehouse_sql(
            "SELECT clicks FROM google_ads_daily WHERE stat_date = '2026-08-01'",
            adapter,
            ctx_v1,
            obj_id="wh_bad_payload",
            cached_entry=entry,
        )
    assert exc_payload.value.code == "SQL_CACHE_PAYLOAD_MISMATCH"


async def test_executor_zero_row_probes_preserve_partition_required_filters_and_rls(
    tmp_path: Path,
) -> None:
    executor = DataExecutor(ParquetStore(tmp_path / "parquet"))
    ctx = _ads_context(
        project_ids=(9,),
        required_filters=(RowFilter(column="is_deleted", op="eq", values=(0,)),),
    )
    probe_sqls: list[str] = []

    def handler(executed_sql: str, max_rows: int) -> RawQueryResult:
        if max_rows == 1:
            probe_sqls.append(executed_sql)
            assert "project_id IN (9)" in executed_sql
            assert "stat_date" in executed_sql
            assert "is_deleted = 0" in executed_sql
            if "indonesia" in executed_sql.lower():
                return RawQueryResult(columns=("1",), rows=[])
            return RawQueryResult(columns=("1",), rows=[{"1": 1}])
        return RawQueryResult(columns=("project_id", "country_code", "clicks"), rows=[])

    adapter = FakeWarehouseAdapter("mysql", handler)
    sql = (
        "SELECT project_id, country_code, clicks FROM google_ads_daily "
        "WHERE stat_date BETWEEN '2026-08-01' AND '2026-08-03' "
        "AND is_deleted = 0 AND country_code = 'indonesia'"
    )
    result = await executor.run_warehouse_sql(sql, adapter, ctx, obj_id="wh_empty_probe")
    assert result.meta.row_count == 0
    assert len(result.zero_row_probes) == 3
    probe_map = {p.predicate_sql: p.matched for p in result.zero_row_probes}
    assert any("indonesia" in pred.lower() and not matched for pred, matched in probe_map.items())
    assert any("stat_date" in pred.lower() and matched for pred, matched in probe_map.items())
    assert any("is_deleted" in pred.lower() and matched for pred, matched in probe_map.items())
    assert len(probe_sqls) == 3
    assert adapter.execute_max_rows == [10_000, 1, 1, 1]

    # Disabled probes skip extra queries.
    adapter_no_probe = FakeWarehouseAdapter("mysql", handler)
    no_probe = await executor.run_warehouse_sql(
        sql, adapter_no_probe, ctx, obj_id="wh_no_probe", enable_zero_row_probes=False
    )
    assert no_probe.zero_row_probes == ()
    assert [ev[0] for ev in adapter_no_probe.events] == ["check_cost", "execute_query"]


async def test_executor_zero_row_probes_skip_recoverable_but_propagate_fail_closed(
    tmp_path: Path,
) -> None:
    executor = DataExecutor(ParquetStore(tmp_path / "parquet"))
    ctx = _ads_context(project_ids=(9,))

    def flaky_probe_handler(executed_sql: str, max_rows: int) -> RawQueryResult:
        if max_rows == 1:
            if "indonesia" in executed_sql.lower():
                raise RecoverableToolError("WAREHOUSE_QUERY_TIMEOUT", "probe timed out")
            return RawQueryResult(columns=("1",), rows=[{"1": 1}])
        return RawQueryResult(columns=("project_id",), rows=[])

    sql = (
        "SELECT project_id FROM google_ads_daily "
        "WHERE stat_date BETWEEN '2026-08-01' AND '2026-08-03' AND country_code = 'indonesia'"
    )
    res = await executor.run_warehouse_sql(
        sql, FakeWarehouseAdapter("mysql", flaky_probe_handler), ctx, obj_id="wh_probe_skip"
    )
    assert len(res.zero_row_probes) == 1
    assert res.zero_row_probes[0].matched is True

    def fail_closed_probe_handler(_executed_sql: str, max_rows: int) -> RawQueryResult:
        if max_rows == 1:
            raise FailClosedError("WAREHOUSE_ACCESS_DENIED", "permission revoked mid-flight")
        return RawQueryResult(columns=("project_id",), rows=[])

    with pytest.raises(FailClosedError) as exc_fc:
        await executor.run_warehouse_sql(
            sql,
            FakeWarehouseAdapter("mysql", fail_closed_probe_handler),
            ctx,
            obj_id="wh_probe_fail_closed",
        )
    assert exc_fc.value.code == "WAREHOUSE_ACCESS_DENIED"


async def test_executor_cross_source_duckdb_join_and_zero_token_grounding(tmp_path: Path) -> None:
    store = ParquetStore(tmp_path / "parquet")
    executor = DataExecutor(store)

    doris_user = UserContext(
        user_id="u_cross",
        dept_id="growth",
        table_grants={
            "ads_realtime_daily": TableGrant(
                allowed_columns=frozenset({"stat_date", "project_id", "cost_micros", "clicks"}),
                row_filters=(RowFilter(column="project_id", op="eq", values=(5,)),),
            )
        },
    )
    doris_ctx = GuardrailContext(
        dialect="doris",
        user_context=doris_user,
        visible_tables=frozenset({"ads_realtime_daily"}),
        table_specs={
            "ads_realtime_daily": TableGuardrailSpec(
                table_fqn="ads_realtime_daily",
                table_role="fact",
                partition_column="stat_date",
                column_additivity={
                    "cost_micros": Additivity.ADDITIVE,
                    "clicks": Additivity.ADDITIVE,
                },
            )
        },
    )
    doris_adapter = FakeWarehouseAdapter(
        "doris",
        lambda _sql, _max: RawQueryResult(
            columns=("project_id", "cost_yuan", "clicks"),
            rows=[
                {"project_id": 5, "cost_yuan": Decimal("1200.50"), "clicks": 400},
                {"project_id": 5, "cost_yuan": Decimal("1500.625"), "clicks": 500},
            ],
        ),
    )

    mysql_user = UserContext(
        user_id="u_cross",
        dept_id="growth",
        table_grants={
            "projects": TableGrant(
                allowed_columns=frozenset({"id", "property_name"}),
                pii_columns=frozenset({"ga_secret_file_name"}),
            )
        },
    )
    mysql_ctx = GuardrailContext(
        dialect="mysql",
        user_context=mysql_user,
        visible_tables=frozenset({"projects"}),
    )
    mysql_adapter = FakeWarehouseAdapter(
        "mysql",
        lambda _sql, _max: RawQueryResult(
            columns=("id", "property_name"),
            rows=[{"id": 5, "property_name": "WhatsRecovery"}],
        ),
    )

    doris_res = await executor.run_warehouse_sql(
        (
            "SELECT project_id, cost_micros / 1000000.0 AS cost_yuan, clicks "
            "FROM ads_realtime_daily WHERE stat_date BETWEEN '2026-12-10' AND '2026-12-11'"
        ),
        doris_adapter,
        doris_ctx,
        obj_id="obj_doris_cost",
    )
    mysql_res = await executor.run_warehouse_sql(
        "SELECT id, property_name FROM projects",
        mysql_adapter,
        mysql_ctx,
        obj_id="obj_mysql_projects",
    )

    joined = executor.run_duckdb_sql(
        (
            "SELECT p.property_name, SUM(d.cost_yuan) AS total_cost, SUM(d.clicks) AS total_clicks "
            "FROM obj_doris_cost d "
            "JOIN obj_mysql_projects p ON d.project_id = p.id "
            "GROUP BY p.property_name"
        ),
        [doris_res.meta, mysql_res.meta],
        output_obj_id="obj_cross_joined",
        column_additivity={"total_cost": Additivity.ADDITIVE, "total_clicks": Additivity.ADDITIVE},
    )
    assert joined.meta.source_kind == "duckdb"
    assert joined.meta.upstream_ids == ("obj_doris_cost", "obj_mysql_projects")
    assert joined.meta.row_count == 1
    assert joined.preview.rows[0]["property_name"] == "WhatsRecovery"
    assert float(joined.preview.rows[0]["total_cost"]) == pytest.approx(2701.125)
    assert joined.preview.rows[0]["total_clicks"] == 900

    # Grounding passes real joined + derived percentage (+25% between 1200.50 and 1500.625).
    good_report = executor.verify_answer_numbers(
        "项目 WhatsRecovery 总消耗 2,701.13 元，总点击 900 次，日环比增长 +25.0%。",
        [doris_res.meta, joined.meta],
    )
    assert good_report.passed is True
    assert good_report.ungrounded_numbers == ()

    # Fabricated number is caught deterministically.
    bad_report = executor.verify_answer_numbers(
        "项目 WhatsRecovery 总消耗 9,888.00 元，总点击 900 次。",
        [joined.meta],
    )
    assert bad_report.passed is False
    assert bad_report.ungrounded_numbers == (9888.0,)

    # Deterministic fallback summary is itself grounded.
    fallback = executor.format_grounded_fallback_summary([joined.meta])
    assert "WhatsRecovery" in fallback
    assert executor.verify_answer_numbers(fallback, [joined.meta]).passed is True

    # DuckDB security, PII masking, & anti-SELECT-NULL checks remain enforced through DataExecutor.
    masked = executor.run_duckdb_sql(
        "SELECT property_name, total_cost FROM obj_cross_joined",
        [joined.meta],
        output_obj_id="obj_masked_view",
        pii_columns=frozenset({"property_name"}),
    )
    assert masked.preview.rows[0]["property_name"] == "***"
    with pytest.raises(FailClosedError):
        executor.run_duckdb_sql("SELECT * FROM read_parquet('/etc/passwd')", [joined.meta])
    with pytest.raises(RecoverableToolError) as exc_duck_null:
        executor.run_duckdb_sql(
            "SELECT NULL AS fake_cost",
            [joined.meta],
            output_obj_id="obj_duck_null",
            preview_max_rows=0,
        )
    assert exc_duck_null.value.code == "SELECT_NULL_CHEAT"
