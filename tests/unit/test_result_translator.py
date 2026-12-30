"""Offline unit tests for Gate-3 masking, front-of-house Chinese translator, and CLI commands."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from datapilot.core.security import SECRET_KEYS_ENV, generate_fernet_key
from datapilot.data.adapters import (
    CostCheckConfig,
    CostCheckResult,
    DatasourceConnectionConfig,
    PhysicalTableSchema,
    WarehouseAdapter,
)
from datapilot.data.executor import SafeQueryExecutor
from datapilot.data.guardrails import (
    GuardrailContext,
    ResultTranslator,
    SqlGuardrail,
    classify_column_meta,
    format_cell_display,
    mask_sensitive_value,
)
from datapilot.semantic.assets import (
    AssetType,
    ColumnAsset,
    DomainAsset,
    MetricRoute,
    SingleMetricAsset,
    TableAsset,
    ValueAnchorAsset,
)
from datapilot.semantic.cli import main as cli_main
from datapilot.semantic.release import AssetRecord, build_release_package
from datapilot.semantic.retriever import AccessScope
from datapilot.semantic.store import SemanticAssetStore
from datapilot.semantic.warehouse_store import DatasourceInput, WarehouseSyncStore

ADS_REF = "doris_main:tianji_bi.ads_daily"
FIXED_NOW = datetime(2026, 12, 27, 10, 0, tzinfo=ZoneInfo("Asia/Shanghai"))


def _make_translator_context() -> GuardrailContext:
    domain = DomainAsset(code="realtime", name="实时投放看板", table_refs=[ADS_REF])
    table = TableAsset(
        datasource="doris_main",
        table_fqn="tianji_bi.ads_daily",
        name="广告实时日表",
        category="business",
        partition_column="stat_date",
        timezone="Asia/Shanghai",
        lookback_days=7,
    )
    cols = [
        ColumnAsset(table_ref=ADS_REF, column_name="stat_date", name="统计日期"),
        ColumnAsset(
            table_ref=ADS_REF,
            column_name="country_code",
            name="国家",
            rls_dimension="country",
        ),
        ColumnAsset(table_ref=ADS_REF, column_name="asset_type", name="素材类型"),
        ColumnAsset(
            table_ref=ADS_REF,
            column_name="cost_micros",
            name="微美元消耗",
            additivity="additive",
        ),
        ColumnAsset(
            table_ref=ADS_REF,
            column_name="impressions",
            name="展示数",
            unit="count",
            additivity="additive",
        ),
        ColumnAsset(
            table_ref=ADS_REF,
            column_name="clicks",
            name="点击数",
            unit="count",
            additivity="additive",
        ),
        ColumnAsset(
            table_ref=ADS_REF,
            column_name="dau",
            name="日活用户",
            unit="count",
            additivity="semi_additive",
        ),
        ColumnAsset(
            table_ref=ADS_REF,
            column_name="contact_phone",
            name="联系手机",
            privacy="masked",
        ),
        ColumnAsset(
            table_ref=ADS_REF,
            column_name="contact_email",
            name="联系邮箱",
            privacy="masked",
        ),
    ]
    metrics = [
        SingleMetricAsset(
            domain_code="realtime",
            code="ad_spend",
            name="广告消耗",
            unit="USD",
            additivity="additive",
            routes=[MetricRoute(table_ref=ADS_REF, expression="SUM(cost_micros)/1000000.0")],
        ),
        SingleMetricAsset(
            domain_code="realtime",
            code="ctr",
            name="点击率",
            unit="ratio_0_1",
            additivity="non_additive",
            routes=[MetricRoute(table_ref=ADS_REF, expression="SUM(clicks)/COUNT(*)")],
        ),
    ]
    anchors = [
        ValueAnchorAsset(
            table_ref=ADS_REF,
            column_name="asset_type",
            raw_value="2",
            label="视频",
            synonyms=["video"],
        ),
        ValueAnchorAsset(
            table_ref=ADS_REF,
            column_name="asset_type",
            raw_value="4",
            label="图片",
            synonyms=["image"],
        ),
        ValueAnchorAsset(
            table_ref=ADS_REF,
            column_name="country_code",
            raw_value="US",
            label="美国",
            synonyms=["美区"],
        ),
        ValueAnchorAsset(
            table_ref=ADS_REF,
            column_name="country_code",
            raw_value="JP",
            label="日本",
            synonyms=["日区"],
        ),
    ]
    pkg = build_release_package(
        "realtime",
        [
            AssetRecord(domain),
            AssetRecord(table),
            *(AssetRecord(c) for c in cols),
            *(AssetRecord(m) for m in metrics),
            *(AssetRecord(a) for a in anchors),
        ],
    )
    return GuardrailContext.from_release_package(
        pkg,
        access_scope=AccessScope(rls_filters={"country": ("US", "JP")}),
        watermarks={ADS_REF: "2026-12-26"},
        reference_now=FIXED_NOW,
    )


def test_mask_sensitive_value_patterns() -> None:
    assert mask_sensitive_value(None) is None
    assert mask_sensitive_value("") == ""
    assert mask_sensitive_value("13812345678") == "138****5678"
    assert mask_sensitive_value("Alice@Example.com") == "A***@Example.com"
    # H2.4: '@'-prefix spoof must NOT echo phone or nested email verbatim
    spoof_phone = mask_sensitive_value("x@13812345678")
    assert "13812345678" not in spoof_phone
    spoof_email = mask_sensitive_value("x@alice@example.com")
    assert "alice@example.com" not in spoof_email
    assert mask_sensitive_value("张三丰先生") == "张****生"
    assert mask_sensitive_value("张三") == "张**"
    assert mask_sensitive_value("A") == "***"

    # M1: NaN / Infinity must never crash format_cell_display
    assert format_cell_display(float("nan"), unit="count") is None
    assert format_cell_display(float("inf"), unit="usd") is None
    assert format_cell_display(Decimal("NaN"), unit="usd") is None
    assert format_cell_display(Decimal("Infinity"), unit="ratio_0_1") is None


def test_masked_lineage_propagation_blocks_alias_and_function_bypass() -> None:
    guard = SqlGuardrail()
    translator = ResultTranslator()
    ctx = _make_translator_context()

    sql = (
        "SELECT contact_phone AS tel, LOWER(contact_email) AS email_l "
        "FROM tianji_bi.ads_daily WHERE stat_date = '2026-12-26'"
    )
    decision = guard.validate_and_rewrite(sql, ctx, dialect="doris")
    assert decision.passed

    res = translator.translate(
        decision,
        ctx,
        [{"tel": "13812345678", "email_l": "alice@example.com"}],
    )
    assert res.rows == ({"tel": "138****5678", "email_l": "a***@example.com"},)
    assert res.display_rows == ({"tel": "138****5678", "email_l": "a***@example.com"},)
    assert "13812345678" not in repr(res)
    assert "alice@example.com" not in repr(res)

    # UNION ALL mixing one masked branch must still mask entire column
    sql_union = (
        "SELECT country_code AS val FROM tianji_bi.ads_daily WHERE stat_date = '2026-12-26' "
        "UNION ALL "
        "SELECT contact_phone AS val FROM tianji_bi.ads_daily WHERE stat_date = '2026-12-26'"
    )
    dec_u = guard.validate_and_rewrite(sql_union, ctx, dialect="doris")
    assert dec_u.passed
    res_u = translator.translate(dec_u, ctx, [{"val": "US"}, {"val": "13987654321"}])
    assert "13987654321" not in repr(res_u)
    assert res_u.rows[1]["val"] == "139****4321"


def test_dual_output_three_tier_columns_and_relaxed_english_acronyms() -> None:
    guard = SqlGuardrail()
    translator = ResultTranslator()
    ctx = _make_translator_context()

    sql = (
        "SELECT stat_date AS dt, asset_type AS tp, "
        "SUM(cost_micros)/1000000.0 AS ad_spend, "
        "SUM(clicks)/COUNT(*) AS ctr, "
        "(SUM(cost_micros)/1000000.0) / SUM(clicks) AS CPC "
        "FROM tianji_bi.ads_daily "
        "WHERE stat_date = '2026-12-26' "
        "GROUP BY stat_date, asset_type"
    )
    decision = guard.validate_and_rewrite(sql, ctx, dialect="doris")
    assert decision.passed

    res = translator.translate(
        decision,
        ctx,
        [
            {
                "dt": "2026-12-26",
                "tp": 2,
                "ad_spend": Decimal("1234.5678"),
                "ctr": Decimal("0.0256"),
                "CPC": Decimal("0.45"),
            }
        ],
    )
    # Dual track: rows keep exact numeric/code values, display_rows hold formatted Chinese text
    assert res.rows[0]["ad_spend"] == Decimal("1234.5678")
    assert res.rows[0]["tp"] == 2
    assert res.display_rows[0] == {
        "dt": "2026-12-26",
        "tp": "视频",
        "ad_spend": "$1,234.57",
        "ctr": "2.56%",
        "CPC": "0.45",
    }
    col_by_key = {c.key: c for c in res.columns}
    assert col_by_key["dt"].display_name == "统计日期"
    assert col_by_key["dt"].lane == "green"
    assert col_by_key["tp"].display_name == "素材类型"
    assert col_by_key["tp"].has_value_anchors is True
    assert col_by_key["ad_spend"].display_name == "广告消耗 (USD)"
    assert col_by_key["ad_spend"].source_kind == "metric"
    assert col_by_key["ad_spend"].lane == "green"
    assert col_by_key["ctr"].display_name == "点击率"
    assert col_by_key["ctr"].lane == "green"
    # English acronym CPC is allowed and tagged yellow
    assert col_by_key["CPC"].display_name == "CPC"
    assert col_by_key["CPC"].source_kind == "derived"
    assert col_by_key["CPC"].lane == "yellow"
    assert res.lane == "yellow"
    assert any("CPC" in reason for reason in res.yellow_reasons)


def test_freshness_notices_and_empty_result_difflib_suggestions() -> None:
    guard = SqlGuardrail()
    translator = ResultTranslator()
    ctx = _make_translator_context()

    # Query crossing watermark (2026-12-27 > 2026-12-26) AND inside 7-day lookback window
    sql_fresh = (
        "SELECT stat_date, SUM(cost_micros)/1000000.0 AS ad_spend "
        "FROM tianji_bi.ads_daily "
        "WHERE stat_date BETWEEN '2026-12-24' AND '2026-12-27' AND country_code = 'USA' "
        "GROUP BY stat_date"
    )
    decision = guard.validate_and_rewrite(sql_fresh, ctx, dialect="doris")
    assert decision.passed

    res = translator.translate(decision, ctx, [])
    kinds = {n.kind for n in res.freshness_notices}
    assert kinds == {"beyond_watermark", "within_lookback"}
    assert len(res.empty_result_suggestions) == 1
    sug = res.empty_result_suggestions[0]
    assert sug.column_name == "country_code"
    assert sug.entered_value == "USA"
    assert ("US", "美国") in sug.candidates

    # Historical stable query (well before lookback) -> zero freshness notices
    sql_old = (
        "SELECT stat_date, SUM(cost_micros)/1000000.0 AS ad_spend "
        "FROM tianji_bi.ads_daily WHERE stat_date = '2026-11-01' GROUP BY stat_date"
    )
    dec_old = guard.validate_and_rewrite(sql_old, ctx, dialect="doris")
    res_old = translator.translate(dec_old, ctx, [{"stat_date": "2026-11-01", "ad_spend": 100}])
    assert res_old.freshness_notices == ()
    assert res_old.lane == "green"


def test_core_contracts_backward_compat_reexport() -> None:
    from datapilot.core import contracts as core_contracts
    from datapilot.data.guardrails import models as guardrail_models

    assert guardrail_models.ColumnDisplayMeta is core_contracts.ColumnDisplayMeta
    assert guardrail_models.ColumnSourceKind == core_contracts.ColumnSourceKind
    assert guardrail_models.GuardrailLane == core_contracts.GuardrailLane


def test_four_layer_additivity_propagation_in_translator() -> None:
    guard = SqlGuardrail()
    translator = ResultTranslator()
    ctx = _make_translator_context()

    # 1. Official metric (ad_spend=additive, ctr=non_additive), 2. Physical column (dau),
    # 3. Derived expressions (Div, Avg, Count(DISTINCT), Count(*), SUM(additive)/const, COALESCE),
    # 4. Complex window / CASE WHEN -> None
    sql = (
        "WITH base AS ("
        "  SELECT stat_date, dau, cost_micros, clicks, impressions, country_code "
        "  FROM tianji_bi.ads_daily WHERE stat_date = '2026-12-26'"
        ") "
        "SELECT stat_date, dau, "
        "  SUM(cost_micros) / 1000000.0 AS ad_spend, "
        "  SUM(clicks) / NULLIF(SUM(impressions), 0) AS ctr, "
        "  SUM(clicks) * 100.0 / NULLIF(SUM(impressions), 0) AS custom_ctr, "
        "  ROUND(SUM(cost_micros) / 1000000.0, 2) AS cost_usd, "
        "  COALESCE(SUM(clicks), 0) AS total_clicks, "
        "  COUNT(*) AS row_cnt, "
        "  COUNT(DISTINCT country_code) AS uniq_countries, "
        "  AVG(clicks) AS avg_clicks, "
        "  LAG(dau) OVER (ORDER BY stat_date) AS prev_dau, "
        "  CASE WHEN SUM(clicks) > 0 THEN 1 ELSE 0 END AS active_flag "
        "FROM base GROUP BY stat_date, dau"
    )
    decision = guard.validate_and_rewrite(sql, ctx, dialect="doris")
    assert decision.passed, f"Unexpected violations: {decision.violations}"

    res = translator.translate(
        decision,
        ctx,
        [
            {
                "stat_date": "2026-12-26",
                "dau": 500,
                "ad_spend": Decimal("100.0"),
                "ctr": Decimal("0.05"),
                "custom_ctr": Decimal("5.0"),
                "cost_usd": Decimal("100.0"),
                "total_clicks": 50,
                "row_cnt": 10,
                "uniq_countries": 2,
                "avg_clicks": Decimal("5.0"),
                "prev_dau": None,
                "active_flag": 1,
            }
        ],
    )
    add_by_key = {c.key: c.additivity for c in res.columns}
    assert add_by_key["stat_date"] is None
    assert add_by_key["dau"] == "semi_additive"
    assert add_by_key["ad_spend"] == "additive"
    assert add_by_key["ctr"] == "non_additive"
    assert add_by_key["custom_ctr"] == "non_additive"
    assert add_by_key["cost_usd"] == "additive"
    assert add_by_key["total_clicks"] == "additive"
    assert add_by_key["row_cnt"] == "additive"
    assert add_by_key["uniq_countries"] == "non_additive"
    assert add_by_key["avg_clicks"] == "non_additive"
    assert add_by_key["prev_dau"] is None
    assert add_by_key["active_flag"] is None

    # UNION ALL: matching branches preserve additivity; mismatched branches degrade to None
    sql_union_same = (
        "SELECT SUM(clicks) AS v FROM tianji_bi.ads_daily WHERE stat_date = '2026-12-26' "
        "UNION ALL "
        "SELECT COUNT(*) AS v FROM tianji_bi.ads_daily WHERE stat_date = '2026-12-26'"
    )
    dec_same = guard.validate_and_rewrite(sql_union_same, ctx, dialect="doris")
    assert dec_same.passed
    res_same = translator.translate(dec_same, ctx, [{"v": 10}, {"v": 2}])
    assert res_same.columns[0].additivity == "additive"

    sql_union_mixed = (
        "SELECT SUM(clicks) AS v FROM tianji_bi.ads_daily WHERE stat_date = '2026-12-26' "
        "UNION ALL "
        "SELECT AVG(clicks) AS v FROM tianji_bi.ads_daily WHERE stat_date = '2026-12-26'"
    )
    dec_mixed = guard.validate_and_rewrite(sql_union_mixed, ctx, dialect="doris")
    assert dec_mixed.passed
    res_mixed = translator.translate(dec_mixed, ctx, [{"v": 10}, {"v": 5}])
    assert res_mixed.columns[0].additivity is None

    # Regression: scalar multiply/subtract on non_additive preserves non_additive,
    # ABS(additive) degrades to None, semi_additive/const preserves semi_additive,
    # non-zero COALESCE fallback on additive degrades to None, IFNULL(..., 0) stays additive.
    sql_edge = (
        "SELECT "
        "  ROUND(SUM(clicks) / NULLIF(SUM(impressions), 0) * 1.1 * 100.0, 2) AS scaled_ratio, "
        "  (SUM(clicks) / NULLIF(SUM(impressions), 0)) - 1.0 AS net_ratio, "
        "  ABS(clicks) AS abs_clicks, "
        "  dau / 1000.0 AS dau_k, "
        "  COALESCE(SUM(clicks), 100) AS coal_nonzero, "
        "  IFNULL(SUM(clicks), 0) AS ifnull_zero "
        "FROM tianji_bi.ads_daily WHERE stat_date = '2026-12-26' "
        "GROUP BY clicks, dau"
    )
    dec_edge = guard.validate_and_rewrite(sql_edge, ctx, dialect="mysql")
    assert dec_edge.passed, f"Unexpected violations: {dec_edge.violations}"
    res_edge = translator.translate(
        dec_edge,
        ctx,
        [
            {
                "scaled_ratio": Decimal("5.5"),
                "net_ratio": Decimal("-0.95"),
                "abs_clicks": 50,
                "dau_k": Decimal("0.5"),
                "coal_nonzero": 50,
                "ifnull_zero": 50,
            }
        ],
    )
    edge_map = {c.key: c.additivity for c in res_edge.columns}
    assert edge_map == {
        "scaled_ratio": "non_additive",
        "net_ratio": "non_additive",
        "abs_clicks": None,
        "dau_k": "semi_additive",
        "coal_nonzero": None,
        "ifnull_zero": "additive",
    }


class _CliRunSqlAdapter(WarehouseAdapter):
    engine_type = "doris"

    def _configure_session(self, conn: Any, *, database: str | None = None) -> None:
        return None

    def _validate_catalog_and_db(self, database: str | None, catalog: str | None) -> str:
        return database or self._config.database_name

    def _inspect_tables_sync(
        self,
        database: str,
        tables: tuple[str, ...],
        prefixes: tuple[str, ...],
        all_tables: bool,
    ) -> list[PhysicalTableSchema]:
        return []

    def _check_cost_sync(
        self,
        database: str,
        safe_sql: str,
        config: CostCheckConfig,
        *,
        single_row_cross_join_safe: bool,
        safe_cross_join_count: int | None = None,
    ) -> CostCheckResult:
        del database, safe_sql, config, single_row_cross_join_safe, safe_cross_join_count
        return CostCheckResult(passed=True, max_hit_partitions=1)

    async def fetch_rows(
        self,
        sql: str,
        params: Sequence[Any] | None = None,
        *,
        max_rows: int = 20,
        database: str | None = None,
        catalog: str | None = None,
    ) -> list[dict[str, Any]]:
        del sql, params, max_rows, database, catalog
        return [
            {
                "stat_date": "2026-12-26",
                "asset_type": 2,
                "ad_spend": Decimal("88.5"),
                "contact_phone": "13800001234",
            }
        ]


def test_cli_check_sql_and_run_sql(
    migrated_pg_url: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv(SECRET_KEYS_ENV, generate_fernet_key())
    ctx = _make_translator_context()

    async def _seed() -> None:
        engine = create_async_engine(migrated_pg_url)
        try:
            async with engine.begin() as conn:
                await conn.execute(
                    text(
                        "TRUNCATE semantic_embeddings, semantic_drift_issues, "
                        "warehouse_table_states, warehouse_datasources, "
                        "semantic_active_releases, semantic_domain_releases, "
                        "semantic_assets RESTART IDENTITY CASCADE"
                    )
                )
            store = SemanticAssetStore(engine)
            wh_store = WarehouseSyncStore(engine)
            await wh_store.upsert_datasource(
                DatasourceInput(
                    code="doris_main",
                    name="测试Doris",
                    engine="doris",
                    host="127.0.0.1",
                    port=19030,
                    database_name="tianji_bi",
                    username="root",
                    password="",
                ),
                actor="tester",
            )
            await store.upsert_asset(
                AssetType.DOMAIN,
                DomainAsset(code="realtime", name="实时投放看板", table_refs=[ADS_REF]),
                actor="tester",
            )
            await store.upsert_asset(AssetType.TABLE, ctx.tables[ADS_REF], actor="tester")
            for col in ctx.allowed_columns_by_table[ADS_REF].values():
                await store.upsert_asset(AssetType.COLUMN, col, actor="tester")
            for metric in ctx.metrics_by_code.values():
                await store.upsert_asset(AssetType.METRIC, metric, actor="tester")
            for anchors in ctx.value_anchors_by_col.values():
                for anchor in anchors:
                    await store.upsert_asset(AssetType.VALUE_ANCHOR, anchor, actor="tester")
            await store.publish("realtime", actor="tester")
        finally:
            await engine.dispose()

    asyncio.run(_seed())

    # 1. check-sql PASS with RLS
    valid_sql = (
        "SELECT stat_date, asset_type, SUM(cost_micros)/1000000.0 AS ad_spend, contact_phone "
        "FROM tianji_bi.ads_daily WHERE stat_date = '2026-12-26' "
        "GROUP BY stat_date, asset_type, contact_phone"
    )
    rc_ok = cli_main(
        [
            "check-sql",
            "--database-url",
            migrated_pg_url,
            "--domain",
            "realtime",
            "--sql",
            valid_sql,
            "--rls",
            "country=US",
        ]
    )
    out_ok = capsys.readouterr().out
    assert rc_ok == 0
    assert "PASS" in out_ok
    assert "`country_code` = 'US'" in out_ok

    # 2. check-sql BLOCKED on SELECT *
    rc_bad = cli_main(
        [
            "check-sql",
            "--database-url",
            migrated_pg_url,
            "--domain",
            "realtime",
            "--sql",
            "SELECT * FROM tianji_bi.ads_daily WHERE stat_date = '2026-12-26'",
            "--rls",
            "country=US",
        ]
    )
    out_bad = capsys.readouterr().out
    assert rc_bad == 1
    assert "select_star_forbidden" in out_bad

    # 3. run-sql end-to-end with stub adapter -> masked + translated Chinese output
    monkeypatch.setattr(
        "datapilot.semantic.warehouse_store.create_warehouse_adapter",
        lambda cfg: _CliRunSqlAdapter(cfg),
    )
    rc_run = cli_main(
        [
            "run-sql",
            "--database-url",
            migrated_pg_url,
            "--domain",
            "realtime",
            "--datasource",
            "doris_main",
            "--sql",
            valid_sql,
            "--rls",
            "country=US",
        ]
    )
    out_run = capsys.readouterr().out
    assert rc_run == 0
    assert "安全执行成功" in out_run
    assert "广告消耗 (USD)" in out_run
    assert "$88.50" in out_run
    assert "视频" in out_run
    assert "138****1234" in out_run
    assert "13800001234" not in out_run

    # Sanity check SafeQueryExecutor directly too
    direct_res = asyncio.run(
        SafeQueryExecutor().execute(
            valid_sql,
            ctx,
            _CliRunSqlAdapter(
                DatasourceConnectionConfig(
                    engine="doris",
                    host="127.0.0.1",
                    port=19030,
                    database_name="tianji_bi",
                    username="root",
                    password="",
                )
            ),
        )
    )
    assert direct_res.status == "ok"
    assert direct_res.display_rows[0]["asset_type"] == "视频"


def test_lazy_top_40_preview_formatting_and_ungrouped_all_null_empty_detection() -> None:
    guard = SqlGuardrail()
    translator = ResultTranslator()
    ctx = _make_translator_context()

    # 1. Lazy top-40 display_rows formatting while masking ALL 100 rows in-place.
    sql_many = (
        "SELECT stat_date, contact_phone, cost_micros "
        "FROM tianji_bi.ads_daily WHERE stat_date = '2026-12-26'"
    )
    dec_many = guard.validate_and_rewrite(sql_many, ctx, dialect="mysql")
    assert dec_many.passed
    raw_100 = [
        {"stat_date": "2026-12-26", "contact_phone": f"1380000{i:04d}", "cost_micros": i}
        for i in range(100)
    ]
    res_many = translator.translate(dec_many, ctx, raw_100, is_truncated=True)
    assert res_many.row_count == 100
    assert len(res_many.rows) == 100
    assert len(res_many.display_rows) == 40
    assert res_many.is_truncated is True
    assert all(r["contact_phone"].startswith("138****") for r in res_many.rows)
    assert "13800000099" not in repr(res_many)

    # 2. Ungrouped pure-aggregate returning 1 all-NULL row triggers offline difflib suggestion.
    sql_sum_empty = (
        "SELECT SUM(cost_micros)/1000000.0 AS ad_spend "
        "FROM tianji_bi.ads_daily "
        "WHERE stat_date = '2026-12-26' AND country_code = 'USA'"
    )
    dec_sum = guard.validate_and_rewrite(sql_sum_empty, ctx, dialect="mysql")
    assert dec_sum.passed
    assert dec_sum.has_top_level_group_by is False
    assert dec_sum.has_top_level_agg is True
    res_sum_null = translator.translate(dec_sum, ctx, [{"ad_spend": None}])
    assert res_sum_null.status == "ok"
    assert len(res_sum_null.empty_result_suggestions) == 1
    assert ("US", "美国") in res_sum_null.empty_result_suggestions[0].candidates

    # Real non-NULL SUM=0 is NOT falsely flagged as empty.
    res_sum_zero = translator.translate(dec_sum, ctx, [{"ad_spend": Decimal("0")}])
    assert res_sum_zero.empty_result_suggestions == ()

    # 3. Ungrouped COUNT(*)=0 + SUM=NULL triggers offline difflib suggestion.
    sql_cnt_empty = (
        "SELECT COUNT(*) AS row_cnt, SUM(cost_micros)/1000000.0 AS ad_spend "
        "FROM tianji_bi.ads_daily "
        "WHERE stat_date = '2026-12-26' AND country_code = 'USA'"
    )
    dec_cnt = guard.validate_and_rewrite(sql_cnt_empty, ctx, dialect="mysql")
    assert dec_cnt.passed
    res_cnt_zero = translator.translate(dec_cnt, ctx, [{"row_cnt": 0, "ad_spend": None}])
    assert len(res_cnt_zero.empty_result_suggestions) == 1
    assert ("US", "美国") in res_cnt_zero.empty_result_suggestions[0].candidates

    # Real COUNT(*)=5 + SUM=NULL is NOT flagged as empty.
    res_cnt_five = translator.translate(dec_cnt, ctx, [{"row_cnt": 5, "ad_spend": None}])
    assert res_cnt_five.empty_result_suggestions == ()


def test_canonical_international_units_and_column_classification_zero_row() -> None:
    # 1. Canonical English international unit formatting (identical contract with frontend)
    assert format_cell_display(Decimal("12345.67"), unit="USD") == "$12,345.67"
    assert format_cell_display(Decimal("-12.5"), unit="usd") == "-$12.50"
    assert format_cell_display(Decimal("88.5"), unit="CNY") == "¥88.50"
    assert format_cell_display(Decimal("88.5"), unit="rmb") == "¥88.50"
    assert format_cell_display(100, unit="EUR") == "€100.00"
    assert format_cell_display(50.5, unit="GBP") == "£50.50"
    assert format_cell_display(1000, unit="JPY") == "¥1,000.00"
    assert format_cell_display(Decimal("44.68"), unit="%") == "44.68%"
    assert format_cell_display(Decimal("44.68"), unit="percent") == "44.68%"
    assert format_cell_display(Decimal("44.68"), unit="pct") == "44.68%"
    assert format_cell_display(Decimal("0.4468"), unit="ratio_0_1") == "44.68%"
    assert format_cell_display(8900, unit="count") == "8,900"
    assert format_cell_display(8900, unit="integer") == "8,900"
    assert format_cell_display(8900, unit="int") == "8,900"

    # 2. Direct classify_column_meta checks across physical types, fallback, and semantic roles
    assert classify_column_meta(
        "stat_date", source_kind="column", data_type="DATE", is_partition_col=True
    ) == ("temporal", "temporal")
    assert classify_column_meta("is_active", source_kind="column", data_type="TINYINT(1)") == (
        "boolean",
        "dimension",
    )
    assert classify_column_meta("flag", source_kind="derived", sample_values=(True,)) == (
        "boolean",
        "dimension",
    )
    assert classify_column_meta(
        "slot", source_kind="column", data_type="INT", has_value_anchors=True
    ) == ("numeric", "dimension")
    assert classify_column_meta(
        "project_id", source_kind="column", data_type="BIGINT", rls_dimension="project_id"
    ) == ("numeric", "id")
    assert classify_column_meta(
        "country_code", source_kind="column", data_type="VARCHAR(16)", rls_dimension="country"
    ) == ("categorical", "dimension")
    assert classify_column_meta("user_id", source_kind="column", data_type="BIGINT") == (
        "numeric",
        "id",
    )
    assert classify_column_meta("custom_roi", source_kind="derived", additivity="non_additive") == (
        "numeric",
        "measure",
    )

    # 3. ResultTranslator 0-row query derives accurate value_type & semantic_role from data_type
    domain = DomainAsset(code="viz_zero", name="可视化零行测试", table_refs=[ADS_REF])
    table = TableAsset(
        datasource="doris_main",
        table_fqn="tianji_bi.ads_daily",
        name="广告日表",
        category="business",
        partition_column="stat_date",
    )
    cols = [
        ColumnAsset(table_ref=ADS_REF, column_name="stat_date", name="统计日期", data_type="DATE"),
        ColumnAsset(
            table_ref=ADS_REF,
            column_name="project_id",
            name="项目ID",
            data_type="BIGINT",
            rls_dimension="project_id",
        ),
        ColumnAsset(table_ref=ADS_REF, column_name="slot", name="广告位", data_type="INT"),
        ColumnAsset(
            table_ref=ADS_REF,
            column_name="cost",
            name="花费",
            data_type="DECIMAL(18,4)",
            unit="USD",
            additivity="additive",
        ),
    ]
    anchors = [
        ValueAnchorAsset(table_ref=ADS_REF, column_name="slot", raw_value="2", label="Search Top")
    ]
    pkg = build_release_package(
        "viz_zero",
        [
            AssetRecord(domain),
            AssetRecord(table),
            *(AssetRecord(c) for c in cols),
            *(AssetRecord(a) for a in anchors),
        ],
    )
    ctx = GuardrailContext.from_release_package(
        pkg, access_scope=AccessScope(rls_filters={"project_id": ("1",)})
    )
    guard = SqlGuardrail()
    dec = guard.validate_and_rewrite(
        (
            "SELECT stat_date, project_id, slot, cost "
            "FROM tianji_bi.ads_daily WHERE stat_date = '2026-12-26'"
        ),
        ctx,
        dialect="doris",
    )
    assert dec.passed
    res = ResultTranslator().translate(dec, ctx, [])
    by_key = {c.key: (c.value_type, c.semantic_role) for c in res.columns}
    assert by_key == {
        "stat_date": ("temporal", "temporal"),
        "project_id": ("numeric", "id"),
        "slot": ("numeric", "dimension"),
        "cost": ("numeric", "measure"),
    }
