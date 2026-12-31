"""Offline unit tests for DuckDbExecutor physical sandbox, 4 guardrails, and 3-layer lineage."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from datapilot.core.contracts import ColumnDisplayMeta, DataObjectMeta
from datapilot.data.duckdb_executor import DuckDbExecutor
from datapilot.data.guardrails.models import GuardrailContext
from datapilot.data.parquet_store import LocalParquetStore
from datapilot.semantic.assets import (
    ColumnAsset,
    DomainAsset,
    MetricRoute,
    SingleMetricAsset,
    TableAsset,
    ValueAnchorAsset,
)
from datapilot.semantic.release import AssetRecord, build_release_package
from datapilot.semantic.retriever import AccessScope

T_ADS = "mysql_main:tianji_bi.ads_daily"
T_REV = "mysql_main:tianji_bi.rev_daily"
SCOPE_HASH = "sha256_scope_valid"


def _make_ctx() -> GuardrailContext:
    dom = DomainAsset(code="inv", name="投放", table_refs=[T_ADS, T_REV])
    t1 = TableAsset(
        datasource="mysql_main", table_fqn="tianji_bi.ads_daily", name="消耗表", category="business"
    )
    t2 = TableAsset(
        datasource="mysql_main", table_fqn="tianji_bi.rev_daily", name="收入表", category="business"
    )
    c_country = ColumnAsset(table_ref=T_ADS, column_name="country_code", name="国家")
    a_us = ValueAnchorAsset(
        table_ref=T_ADS, column_name="country_code", raw_value="US", label="美国"
    )
    a_jp = ValueAnchorAsset(
        table_ref=T_ADS, column_name="country_code", raw_value="JP", label="日本"
    )
    m_roi = SingleMetricAsset(
        domain_code="inv",
        code="roi_6",
        name="6日ROI",
        unit="ratio_0_1",
        additivity="non_additive",
        routes=[MetricRoute(table_ref=T_ADS, expression="SUM(rev)/NULLIF(SUM(cost),0)")],
    )
    pkg = build_release_package(
        "inv",
        [
            AssetRecord(dom),
            AssetRecord(t1),
            AssetRecord(t2),
            AssetRecord(c_country),
            AssetRecord(a_us),
            AssetRecord(a_jp),
            AssetRecord(m_roi),
        ],
    )
    return GuardrailContext.from_release_package(pkg, access_scope=AccessScope(rls_bypass=True))


def _seed_objects(
    store: LocalParquetStore,
    session_id: str,
    *,
    now: datetime,
) -> dict[str, DataObjectMeta]:
    cols_1 = (
        ColumnDisplayMeta(
            key="country_code",
            display_name="国家",
            source_kind="column",
            lane="green",
            table_ref=T_ADS,
            column_name="country_code",
            has_value_anchors=True,
        ),
        ColumnDisplayMeta(
            key="cost",
            display_name="花费 (USD)",
            source_kind="metric",
            lane="green",
            unit="USD",
            metric_code="cost",
            additivity="additive",
        ),
        ColumnDisplayMeta(
            key="roi_6",
            display_name="6日ROI",
            source_kind="metric",
            lane="green",
            unit="ratio_0_1",
            metric_code="roi_6",
            additivity="non_additive",
        ),
        ColumnDisplayMeta(
            key="dau",
            display_name="日活用户",
            source_kind="column",
            lane="green",
            unit="count",
            additivity="semi_additive",
        ),
        ColumnDisplayMeta(
            key="tel",
            display_name="联系手机",
            source_kind="column",
            lane="green",
            is_masked=True,
        ),
    )
    rows_1 = [
        {
            "country_code": "US",
            "cost": Decimal("200.00"),
            "roi_6": Decimal("0.50"),
            "dau": 1000,
            "tel": "138****5678",
        },
        {
            "country_code": "JP",
            "cost": Decimal("300.00"),
            "roi_6": Decimal("0.70"),
            "dau": 1200,
            "tel": "139****1234",
        },
    ]
    uri_1 = store.write_rows(session_id, "obj_1", rows_1, cols_1)

    cols_2 = (
        ColumnDisplayMeta(
            key="country_code",
            display_name="国家",
            source_kind="column",
            lane="green",
            table_ref=T_ADS,
            column_name="country_code",
            has_value_anchors=True,
        ),
        ColumnDisplayMeta(
            key="rev",
            display_name="收入 (USD)",
            source_kind="metric",
            lane="green",
            unit="USD",
            additivity="additive",
        ),
    )
    rows_2 = [
        {"country_code": "US", "rev": Decimal("300.00")},
        {"country_code": "JP", "rev": Decimal("450.00")},
    ]
    uri_2 = store.write_rows(session_id, "obj_2", rows_2, cols_2)

    meta_1 = DataObjectMeta(
        obj_id="obj_1",
        sql="SELECT ... ads",
        columns=cols_1,
        row_count=2,
        lane="green",
        parquet_uri=uri_1,
        referenced_tables=(T_ADS,),
        watermark_snapshot={T_ADS: "2026-06-15"},
        access_scope_hash=SCOPE_HASH,
        created_at=now,
        expires_at=now + timedelta(hours=24),
    )
    meta_2 = DataObjectMeta(
        obj_id="obj_2",
        sql="SELECT ... rev",
        columns=cols_2,
        row_count=2,
        lane="green",
        parquet_uri=uri_2,
        referenced_tables=(T_REV,),
        watermark_snapshot={T_REV: "2026-06-15"},
        access_scope_hash=SCOPE_HASH,
        created_at=now,
        expires_at=now + timedelta(hours=24),
    )
    return {"obj_1": meta_1, "obj_2": meta_2}


@pytest.mark.parametrize(
    "bad_sql",
    [
        "SELECT * FROM read_parquet('/etc/passwd')",
        "SELECT * FROM 'secret.parquet'",
        "COPY (SELECT 1) TO '/tmp/out.csv'",
        "ATTACH '/tmp/x.db' AS x",
        "INSTALL httpfs",
        "SET enable_external_access = true",
        "PRAGMA database_list",
        "SELECT * FROM obj_1; DROP TABLE obj_1",
        "SELECT * FROM duckdb_settings()",
        "WITH RECURSIVE r AS (SELECT 1 AS n UNION ALL SELECT n+1 FROM r) SELECT n FROM r",
    ],
)
async def test_duckdb_guardrail_1_blocks_sandbox_escapes(tmp_path: Path, bad_sql: str) -> None:
    store = LocalParquetStore(tmp_path / "pq")
    now = datetime(2026, 6, 15, 10, 0, tzinfo=UTC)
    objs = _seed_objects(store, "s1", now=now)
    executor = DuckDbExecutor()

    res = await executor.execute(
        bad_sql,
        session_id="s1",
        available_objects=objs,
        parquet_store=store,
        current_access_scope_hash=SCOPE_HASH,
        current_watermarks={T_ADS: "2026-06-15", T_REV: "2026-06-15"},
        guardrail_context=_make_ctx(),
        now_utc=now,
    )
    assert res.status == "blocked", f"Expected blocked for: {bad_sql}, got {res}"


async def test_duckdb_guardrail_2_whitelist_truncation_invalidation_and_scope(
    tmp_path: Path,
) -> None:
    store = LocalParquetStore(tmp_path / "pq")
    now = datetime(2026, 6, 15, 10, 0, tzinfo=UTC)
    objs = _seed_objects(store, "s1", now=now)
    executor = DuckDbExecutor()
    ctx = _make_ctx()
    wms = {T_ADS: "2026-06-15", T_REV: "2026-06-15"}

    # 1. Unknown / cross-session obj_id blocked.
    r_unknown = await executor.execute(
        "SELECT cost FROM obj_99",
        session_id="s1",
        available_objects=objs,
        parquet_store=store,
        current_access_scope_hash=SCOPE_HASH,
        current_watermarks=wms,
        guardrail_context=ctx,
        now_utc=now,
    )
    assert r_unknown.status == "blocked"
    assert r_unknown.violations[0].code == "duckdb_object_not_in_whitelist"

    # 2. Truncated upstream object hard-blocked.
    trunc_obj = DataObjectMeta(
        **{
            **{f: getattr(objs["obj_1"], f) for f in objs["obj_1"].__slots__},
            "is_truncated": True,
        }
    )
    r_trunc = await executor.execute(
        "SELECT SUM(cost) AS total_cost FROM obj_1",
        session_id="s1",
        available_objects={"obj_1": trunc_obj},
        parquet_store=store,
        current_access_scope_hash=SCOPE_HASH,
        current_watermarks=wms,
        guardrail_context=ctx,
        now_utc=now,
    )
    assert r_trunc.status == "blocked"
    assert r_trunc.violations[0].code == "duckdb_truncated_upstream_forbidden"

    # 3. Privilege drift (access_scope_hash mismatch or missing hash) blocked.
    r_scope = await executor.execute(
        "SELECT cost FROM obj_1",
        session_id="s1",
        available_objects=objs,
        parquet_store=store,
        current_access_scope_hash="different_scope_hash",
        current_watermarks=wms,
        guardrail_context=ctx,
        now_utc=now,
    )
    assert r_scope.status == "blocked"
    assert r_scope.violations[0].code == "duckdb_access_scope_mismatch"

    null_hash_objs = {
        "obj_1": DataObjectMeta(
            obj_id=objs["obj_1"].obj_id,
            sql=objs["obj_1"].sql,
            columns=objs["obj_1"].columns,
            row_count=objs["obj_1"].row_count,
            lane=objs["obj_1"].lane,
            yellow_reasons=objs["obj_1"].yellow_reasons,
            parquet_uri=objs["obj_1"].parquet_uri,
            referenced_tables=objs["obj_1"].referenced_tables,
            watermark_snapshot=objs["obj_1"].watermark_snapshot,
            access_scope_hash=None,
            created_at=objs["obj_1"].created_at,
            expires_at=objs["obj_1"].expires_at,
        )
    }
    r_null_scope = await executor.execute(
        "SELECT cost FROM obj_1",
        session_id="s1",
        available_objects=null_hash_objs,
        parquet_store=store,
        current_access_scope_hash=SCOPE_HASH,
        current_watermarks=wms,
        guardrail_context=ctx,
        now_utc=now,
    )
    assert r_null_scope.status == "blocked"
    assert r_null_scope.violations[0].code == "duckdb_access_scope_mismatch"

    # 4. Watermark change invalidates object and blocks DuckDB reuse.
    r_wm = await executor.execute(
        "SELECT cost FROM obj_1",
        session_id="s1",
        available_objects=objs,
        parquet_store=store,
        current_access_scope_hash=SCOPE_HASH,
        current_watermarks={T_ADS: "2026-06-16", T_REV: "2026-06-15"},
        guardrail_context=ctx,
        now_utc=now,
    )
    assert r_wm.status == "blocked"
    assert r_wm.violations[0].code == "duckdb_object_invalidated"


async def test_duckdb_guardrail_4_additivity_and_3_layer_lineage_anti_laundering(
    tmp_path: Path,
) -> None:
    store = LocalParquetStore(tmp_path / "pq")
    now = datetime(2026, 6, 15, 10, 0, tzinfo=UTC)
    objs = _seed_objects(store, "s1", now=now)
    executor = DuckDbExecutor()
    ctx = _make_ctx()
    wms = {T_ADS: "2026-06-15", T_REV: "2026-06-15"}

    # Guardrail 4: Block SUM/AVG on non_additive and SUM on semi_additive.
    for bad_agg, expected_code in (
        ("SELECT SUM(roi_6) AS s FROM obj_1", "duckdb_non_additive_aggregation_forbidden"),
        ("SELECT AVG(roi_6) AS a FROM obj_1", "duckdb_non_additive_aggregation_forbidden"),
        ("SELECT SUM(dau) AS d FROM obj_1", "duckdb_semi_additive_sum_forbidden"),
    ):
        r_bad = await executor.execute(
            bad_agg,
            session_id="s1",
            available_objects=objs,
            parquet_store=store,
            current_access_scope_hash=SCOPE_HASH,
            current_watermarks=wms,
            guardrail_context=ctx,
            now_utc=now,
        )
        assert r_bad.status == "blocked", bad_agg
        assert r_bad.violations[0].code == expected_code

    # 3-layer lineage join across obj_1 & obj_2:
    # - country_code, cost, tel -> Layer 1 pass-through (US->美国, $200, tel not double-masked)
    # - roi_6 -> Layer 2 official metric metadata
    # - custom_ratio -> Layer 3 derived forced source_kind="derived", lane="yellow", non_additive
    sql_join = (
        "SELECT a.country_code, a.cost, a.tel, "
        "b.rev / NULLIF(a.cost, 0) AS roi_6, "
        "(b.rev - a.cost) / NULLIF(a.cost, 0) AS custom_ratio "
        "FROM obj_1 a INNER JOIN obj_2 b ON a.country_code = b.country_code "
        "ORDER BY a.cost DESC"
    )
    res = await executor.execute(
        sql_join,
        session_id="s1",
        available_objects=objs,
        parquet_store=store,
        current_access_scope_hash=SCOPE_HASH,
        current_watermarks=wms,
        guardrail_context=ctx,
        column_labels={"custom_ratio": "自定义净收益率"},
        now_utc=now,
    )
    assert res.status == "ok", res.error_message
    assert res.row_count == 2
    assert res.lane == "yellow"
    assert res.parent_obj_ids == ("obj_1", "obj_2")
    assert set(res.referenced_tables) == {T_ADS, T_REV}
    assert res.watermark_snapshot == {T_ADS: "2026-06-15", T_REV: "2026-06-15"}

    col_map = {c.key: c for c in res.columns}
    assert col_map["cost"].display_name == "花费 (USD)"
    assert col_map["cost"].additivity == "additive"
    assert col_map["cost"].lane == "green"
    assert col_map["tel"].is_masked is True
    assert col_map["roi_6"].source_kind == "derived"
    assert col_map["roi_6"].lane == "yellow"
    assert col_map["roi_6"].metric_code == "roi_6"
    assert col_map["roi_6"].display_name == "6日ROI"
    assert col_map["roi_6"].additivity == "non_additive"
    assert col_map["roi_6"].unit == "ratio_0_1"
    assert col_map["custom_ratio"].source_kind == "derived"
    assert col_map["custom_ratio"].lane == "yellow"
    assert col_map["custom_ratio"].additivity == "non_additive"
    assert col_map["custom_ratio"].display_name == "自定义净收益率"

    # Verify value-anchor display & zero double-masking on tel.
    assert res.display_rows[0]["country_code"] == "日本"
    assert res.display_rows[0]["cost"] == "$300.00"
    assert res.display_rows[0]["tel"] == "139****1234"
    assert res.display_rows[1]["tel"] == "138****5678"

    # Regression: arbitrary formula aliased to official metric code cannot spoof green lane.
    r_spoof = await executor.execute(
        "SELECT country_code, cost / 999.0 AS roi_6 FROM obj_1",
        session_id="s1",
        available_objects=objs,
        parquet_store=store,
        current_access_scope_hash=SCOPE_HASH,
        current_watermarks=wms,
        guardrail_context=ctx,
        now_utc=now,
    )
    assert r_spoof.status == "ok", r_spoof.error_message
    assert r_spoof.lane == "yellow"
    spoof_cols = {c.key: c for c in r_spoof.columns}
    assert spoof_cols["roi_6"].source_kind == "derived"
    assert spoof_cols["roi_6"].lane == "yellow"
    assert spoof_cols["roi_6"].additivity == "non_additive"


async def test_duckdb_watchdog_interrupts_runaway_query_and_truncates_output(
    tmp_path: Path,
) -> None:
    store = LocalParquetStore(tmp_path / "pq")
    now = datetime(2026, 6, 15, 10, 0, tzinfo=UTC)
    cols = (ColumnDisplayMeta(key="n", display_name="序号", source_kind="column", lane="green"),)
    rows = [{"n": i} for i in range(400)]
    uri = store.write_rows("s_run", "obj_1", rows, cols)
    meta = DataObjectMeta(
        obj_id="obj_1",
        sql="SELECT n",
        columns=cols,
        row_count=400,
        parquet_uri=uri,
        access_scope_hash=SCOPE_HASH,
        created_at=now,
        expires_at=now + timedelta(hours=24),
    )

    # 1. Truncation probe on DuckDB output (max_rows=50 over 400 rows).
    exec_fast = DuckDbExecutor(timeout_seconds=5.0)
    r_trunc = await exec_fast.execute(
        "SELECT n FROM obj_1 ORDER BY n",
        session_id="s_run",
        available_objects={"obj_1": meta},
        parquet_store=store,
        current_access_scope_hash=SCOPE_HASH,
        current_watermarks={},
        guardrail_context=_make_ctx(),
        max_rows=50,
        now_utc=now,
    )
    assert r_trunc.status == "ok"
    assert r_trunc.row_count == 50
    assert r_trunc.is_truncated is True

    # 2. Watchdog interrupts heavy 3-way cartesian self-join (64,000,000 combinations) within ~0.2s.
    exec_short = DuckDbExecutor(timeout_seconds=0.2)
    r_timeout = await exec_short.execute(
        "SELECT SUM(a.n + b.n + c.n) AS s FROM obj_1 a CROSS JOIN obj_1 b CROSS JOIN obj_1 c",
        session_id="s_run",
        available_objects={"obj_1": meta},
        parquet_store=store,
        current_access_scope_hash=SCOPE_HASH,
        current_watermarks={},
        guardrail_context=_make_ctx(),
        now_utc=now,
    )
    assert r_timeout.status == "execution_error"
    assert (
        r_timeout.error_message is not None
        and "超时" in r_timeout.error_message
        or (r_timeout.error_message is not None and "中断" in r_timeout.error_message)
    )


async def test_duckdb_column_value_type_and_semantic_role_3_layers(tmp_path: Path) -> None:
    store = LocalParquetStore(tmp_path / "pq")
    now = datetime(2026, 6, 15, 10, 0, tzinfo=UTC)
    cols_1 = (
        ColumnDisplayMeta(
            key="stat_date",
            display_name="统计日期",
            source_kind="column",
            lane="green",
            value_type="temporal",
            semantic_role="temporal",
        ),
        ColumnDisplayMeta(
            key="slot",
            display_name="广告位",
            source_kind="column",
            lane="green",
            has_value_anchors=True,
            value_type="numeric",
            semantic_role="dimension",
        ),
        ColumnDisplayMeta(
            key="cost",
            display_name="花费 (USD)",
            source_kind="metric",
            lane="green",
            unit="USD",
            additivity="additive",
            value_type="numeric",
            semantic_role="measure",
        ),
        ColumnDisplayMeta(
            key="rev",
            display_name="收入 (USD)",
            source_kind="metric",
            lane="green",
            unit="USD",
            additivity="additive",
            value_type="numeric",
            semantic_role="measure",
        ),
    )
    rows_1 = [
        {"stat_date": "2026-06-15", "slot": 2, "cost": Decimal("100.00"), "rev": Decimal("150.00")}
    ]
    uri = store.write_rows("s_roles", "obj_1", rows_1, cols_1)
    meta = DataObjectMeta(
        obj_id="obj_1",
        sql="SELECT ...",
        columns=cols_1,
        row_count=1,
        parquet_uri=uri,
        referenced_tables=(T_ADS,),
        watermark_snapshot={T_ADS: "2026-06-15"},
        access_scope_hash=SCOPE_HASH,
        created_at=now,
        expires_at=now + timedelta(hours=24),
    )

    executor = DuckDbExecutor()
    # 0-row filtered result still preserves Layer 1, Layer 2, and Layer 3 types & roles!
    res = await executor.execute(
        (
            "SELECT stat_date, slot, cost, "
            "rev / NULLIF(cost, 0) AS roi_6, "
            "rev / NULLIF(cost, 0) AS custom_roi "
            "FROM obj_1 WHERE cost > 999999"
        ),
        session_id="s_roles",
        available_objects={"obj_1": meta},
        parquet_store=store,
        current_access_scope_hash=SCOPE_HASH,
        current_watermarks={T_ADS: "2026-06-15"},
        guardrail_context=_make_ctx(),
        now_utc=now,
    )
    assert res.status == "ok", res.error_message
    assert res.row_count == 0
    by_key = {c.key: c for c in res.columns}
    # Layer 1 inherits upstream value_type & semantic_role (encoded slot stays dimension)
    assert (by_key["stat_date"].value_type, by_key["stat_date"].semantic_role) == (
        "temporal",
        "temporal",
    )
    assert (by_key["slot"].value_type, by_key["slot"].semantic_role) == ("numeric", "dimension")
    assert (by_key["cost"].value_type, by_key["cost"].semantic_role) == ("numeric", "measure")
    # Layer 2 official metric alias -> ("numeric", "measure")
    assert (by_key["roi_6"].value_type, by_key["roi_6"].semantic_role) == ("numeric", "measure")
    assert by_key["roi_6"].additivity == "non_additive"
    # Layer 3 derived division -> ("numeric", "measure", "non_additive")
    assert (by_key["custom_roi"].value_type, by_key["custom_roi"].semantic_role) == (
        "numeric",
        "measure",
    )
    assert by_key["custom_roi"].additivity == "non_additive"
