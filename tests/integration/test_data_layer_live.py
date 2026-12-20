"""Live integration tests against local deploy/test-warehouse MySQL 8.2 and Doris 3.0."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from datapilot.core.contracts import Additivity
from datapilot.core.errors import FailClosedError
from datapilot.core.security import CredentialCipher, RowFilter, TableGrant, UserContext
from datapilot.data import (
    DataExecutor,
    DorisAdapter,
    GuardrailContext,
    MySQLAdapter,
    ParquetStore,
    TableGuardrailSpec,
    WarehouseConnectionConfig,
)

pytestmark = pytest.mark.integration

_ENV_PATH = Path(__file__).resolve().parents[2] / "deploy" / "test-warehouse" / ".env"


def _load_warehouse_env() -> dict[str, str]:
    values: dict[str, str] = {}
    if _ENV_PATH.is_file():
        for raw_line in _ENV_PATH.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            values[key.strip()] = val.strip()
    for key, val in os.environ.items():
        if key.startswith(("TEST_MYSQL_", "TEST_DORIS_")):
            values[key] = val
    return values


@pytest.fixture(scope="module")
def ephemeral_cipher() -> CredentialCipher:
    return CredentialCipher([Fernet.generate_key()])


@pytest.fixture(scope="module")
def mysql_adapter(ephemeral_cipher: CredentialCipher) -> MySQLAdapter:
    env = _load_warehouse_env()
    if "TEST_MYSQL_PASSWORD" not in env:
        pytest.skip(
            "TEST_MYSQL_PASSWORD not configured in environment or deploy/test-warehouse/.env"
        )
    config = WarehouseConnectionConfig(
        host=env.get("TEST_MYSQL_HOST", "127.0.0.1"),
        port=int(env.get("TEST_MYSQL_PORT", "13306")),
        user=env.get("TEST_MYSQL_USER", "root"),
        encrypted_password=ephemeral_cipher.encrypt(env["TEST_MYSQL_PASSWORD"]),
        database=env.get("TEST_MYSQL_DB", "tianji_bi"),
        query_timeout_sec=15,
    )
    return MySQLAdapter(config, ephemeral_cipher)


@pytest.fixture(scope="module")
def doris_adapter(ephemeral_cipher: CredentialCipher) -> DorisAdapter:
    env = _load_warehouse_env()
    config = WarehouseConnectionConfig(
        host=env.get("TEST_DORIS_HOST", "127.0.0.1"),
        port=int(env.get("TEST_DORIS_PORT", "19030")),
        user=env.get("TEST_DORIS_USER", "root"),
        encrypted_password=ephemeral_cipher.encrypt(env.get("TEST_DORIS_PASSWORD", "")),
        database=env.get("TEST_DORIS_DB", "tianji_bi"),
        query_timeout_sec=20,
    )
    return DorisAdapter(config, ephemeral_cipher)


def _mysql_ads_ctx(project_ids: tuple[int, ...]) -> GuardrailContext:
    user = UserContext(
        user_id="live_operator",
        dept_id="growth",
        table_grants={
            "google_ads_ad_group_country_daily": TableGrant(
                allowed_columns=frozenset(
                    {
                        "project_id",
                        "stat_date",
                        "country_code",
                        "cost_micros",
                        "clicks",
                        "impressions",
                    }
                ),
                row_filters=(RowFilter(column="project_id", op="in", values=project_ids),),
            )
        },
    )
    spec = TableGuardrailSpec(
        table_fqn="google_ads_ad_group_country_daily",
        table_role="fact",
        partition_column="stat_date",
        partition_format="date",
        max_partition_span_days=31,
        column_additivity={
            "cost_micros": Additivity.ADDITIVE,
            "clicks": Additivity.ADDITIVE,
            "impressions": Additivity.ADDITIVE,
        },
        time_columns=frozenset({"stat_date"}),
    )
    return GuardrailContext(
        dialect="mysql",
        user_context=user,
        visible_tables=frozenset({"google_ads_ad_group_country_daily"}),
        table_specs={"google_ads_ad_group_country_daily": spec},
    )


@pytest.mark.integration
async def test_live_mysql_readonly_explain_and_rls_subquery_wrapping(
    mysql_adapter: MySQLAdapter, tmp_path: Path
) -> None:
    assert await mysql_adapter.ping() is True
    ro_result = await mysql_adapter.execute_query(
        "SELECT @@SESSION.transaction_read_only AS read_only_flag", max_rows=1
    )
    assert ro_result.rows == [{"read_only_flag": 1}]
    with pytest.raises(FailClosedError) as exc_write:
        await mysql_adapter.execute_query("DELETE FROM projects WHERE id = -999")
    assert exc_write.value.code == "READ_ONLY_VIOLATION"

    executor = DataExecutor(ParquetStore(tmp_path / "mysql_rls"))
    # Confirm project 5 genuinely exists in the same date slice before testing RLS isolation.
    ctx_p5 = _mysql_ads_ctx((5,))
    p5_check = await executor.run_warehouse_sql(
        (
            "SELECT project_id, COUNT(1) AS cnt FROM google_ads_ad_group_country_daily "
            "WHERE stat_date BETWEEN '2026-07-28' AND '2026-08-03' AND project_id = 5 "
            "GROUP BY project_id"
        ),
        mysql_adapter,
        ctx_p5,
        obj_id="live_mysql_p5_check",
    )
    assert p5_check.meta.row_count == 1

    # Operator restricted to project_id IN (9) attempts OR bypass with project_id = 5.
    ctx_p9 = _mysql_ads_ctx((9,))
    rls_sql = (
        "SELECT project_id, stat_date, country_code, SUM(cost_micros) AS total_cost_micros "
        "FROM google_ads_ad_group_country_daily "
        "WHERE stat_date BETWEEN '2026-07-28' AND '2026-08-03' "
        "AND (project_id = 5 OR project_id = 9) "
        "GROUP BY project_id, stat_date, country_code"
    )
    res = await executor.run_warehouse_sql(
        rls_sql, mysql_adapter, ctx_p9, obj_id="live_mysql_rls_p9"
    )
    assert res.guardrail.rewritten_rls is True
    assert res.cost_check.allowed is True
    assert res.cost_check.dialect == "mysql"
    assert res.meta.row_count > 0
    rows = executor.store.read_rows(res.meta)
    assert all(row["project_id"] == 9 for row in rows)


@pytest.mark.integration
async def test_live_doris_explain_and_lateral_view_explode_after_rls(
    doris_adapter: DorisAdapter, tmp_path: Path
) -> None:
    assert await doris_adapter.ping() is True
    user = UserContext(
        user_id="live_material_analyst",
        dept_id="creative",
        table_grants={
            "mv_ads_material_performance": TableGrant(
                allowed_columns=frozenset(
                    {
                        "stat_date",
                        "material_id",
                        "project_id",
                        "tag_ids",
                        "cost_micros",
                        "clicks",
                    }
                ),
                row_filters=(RowFilter(column="project_id", op="in", values=(5,)),),
            )
        },
    )
    spec = TableGuardrailSpec(
        table_fqn="mv_ads_material_performance",
        table_role="fact",
        partition_column="stat_date",
        partition_format="date",
        max_partition_span_days=60,
        column_additivity={
            "cost_micros": Additivity.ADDITIVE,
            "clicks": Additivity.ADDITIVE,
        },
        time_columns=frozenset({"stat_date"}),
    )
    ctx = GuardrailContext(
        dialect="doris",
        user_context=user,
        visible_tables=frozenset({"mv_ads_material_performance"}),
        table_specs={"mv_ads_material_performance": spec},
    )
    executor = DataExecutor(ParquetStore(tmp_path / "doris_lateral"))
    sql = (
        "SELECT t.tag_id, COUNT(DISTINCT m.material_id) AS material_cnt, "
        "SUM(m.cost_micros) AS total_cost_micros "
        "FROM mv_ads_material_performance m "
        "LATERAL VIEW EXPLODE(m.tag_ids) t AS tag_id "
        "WHERE m.stat_date BETWEEN '2026-11-01' AND '2026-11-15' "
        "GROUP BY t.tag_id "
        "ORDER BY total_cost_micros DESC"
    )
    res = await executor.run_warehouse_sql(
        sql, doris_adapter, ctx, obj_id="live_doris_lateral_explode"
    )
    assert res.guardrail.rewritten_rls is True
    assert "LATERAL VIEW" in res.guardrail.safe_sql.upper()
    assert res.cost_check.allowed is True
    assert res.cost_check.dialect == "doris"
    assert res.meta.row_count > 0
    rows = executor.store.read_rows(res.meta)
    assert all(row["tag_id"] is not None and row["material_cnt"] > 0 for row in rows)


@pytest.mark.integration
async def test_live_cross_source_doris_mysql_duckdb_join_and_grounding(
    doris_adapter: DorisAdapter,
    mysql_adapter: MySQLAdapter,
    tmp_path: Path,
) -> None:
    executor = DataExecutor(ParquetStore(tmp_path / "cross_source"))

    doris_ctx = GuardrailContext(
        dialect="doris",
        user_context=UserContext(
            user_id="live_cross_user",
            dept_id="growth",
            table_grants={
                "ads_google_ads_realtime_daily": TableGrant(
                    allowed_columns=frozenset(
                        {
                            "stat_date",
                            "project_id",
                            "ad_network_type",
                            "cost_micros",
                            "clicks",
                        }
                    ),
                    row_filters=(RowFilter(column="project_id", op="eq", values=(5,)),),
                )
            },
        ),
        visible_tables=frozenset({"ads_google_ads_realtime_daily"}),
        table_specs={
            "ads_google_ads_realtime_daily": TableGuardrailSpec(
                table_fqn="ads_google_ads_realtime_daily",
                table_role="fact",
                partition_column="stat_date",
                partition_format="date",
                max_partition_span_days=31,
                column_additivity={
                    "cost_micros": Additivity.ADDITIVE,
                    "clicks": Additivity.ADDITIVE,
                },
                time_columns=frozenset({"stat_date"}),
            )
        },
    )
    doris_res = await executor.run_warehouse_sql(
        (
            "SELECT project_id, ad_network_type, "
            "ROUND(SUM(cost_micros) / 1000000.0, 2) AS cost_yuan, "
            "SUM(clicks) AS total_clicks "
            "FROM ads_google_ads_realtime_daily "
            "WHERE stat_date BETWEEN '2026-12-08' AND '2026-12-17' "
            "GROUP BY project_id, ad_network_type"
        ),
        doris_adapter,
        doris_ctx,
        obj_id="obj_live_doris_rt",
        column_additivity={"cost_yuan": Additivity.ADDITIVE, "total_clicks": Additivity.ADDITIVE},
    )

    mysql_ctx = GuardrailContext(
        dialect="mysql",
        user_context=UserContext(
            user_id="live_cross_user",
            dept_id="growth",
            table_grants={
                "projects": TableGrant(
                    allowed_columns=frozenset({"id", "property_name", "platform"}),
                    pii_columns=frozenset(
                        {"ga_secret_file_name", "ads_secret_file_name", "bq_secret_file_name"}
                    ),
                ),
                "config_ad_dimension_enum": TableGrant(
                    allowed_columns=frozenset(
                        {"platform", "enum_type", "enum_num", "enum_code", "enum_name"}
                    ),
                ),
            },
        ),
        visible_tables=frozenset({"projects", "config_ad_dimension_enum"}),
    )
    projects_res = await executor.run_warehouse_sql(
        "SELECT id, property_name, platform FROM projects WHERE id = 5",
        mysql_adapter,
        mysql_ctx,
        obj_id="obj_live_mysql_projects",
    )
    enum_res = await executor.run_warehouse_sql(
        (
            "SELECT enum_num, enum_code, enum_name FROM config_ad_dimension_enum "
            "WHERE platform = 'google' AND enum_type = 'ad_network_type'"
        ),
        mysql_adapter,
        mysql_ctx,
        obj_id="obj_live_mysql_enum",
    )

    joined = executor.run_duckdb_sql(
        (
            "SELECT p.property_name, e.enum_code, e.enum_name, r.cost_yuan, r.total_clicks "
            "FROM obj_live_doris_rt r "
            "JOIN obj_live_mysql_projects p ON r.project_id = p.id "
            "JOIN obj_live_mysql_enum e ON r.ad_network_type = e.enum_num "
            "ORDER BY r.cost_yuan DESC"
        ),
        [doris_res.meta, projects_res.meta, enum_res.meta],
        output_obj_id="obj_live_cross_joined",
        column_additivity={"cost_yuan": Additivity.ADDITIVE, "total_clicks": Additivity.ADDITIVE},
    )
    assert joined.meta.source_kind == "duckdb"
    assert joined.meta.upstream_ids == (
        "obj_live_doris_rt",
        "obj_live_mysql_projects",
        "obj_live_mysql_enum",
    )
    assert joined.meta.row_count > 0
    top = joined.preview.rows[0]
    total_cost = sum(float(row["cost_yuan"]) for row in executor.store.read_rows(joined.meta))

    grounded_text = (
        f"项目 {top['property_name']} 在 2026-12-08 至 2026-12-17 期间总消耗为 "
        f"{total_cost:,.2f} 元，最高渠道 {top['enum_code']} 消耗 "
        f"{float(top['cost_yuan']):,.2f} 元、点击 {int(top['total_clicks'])} 次。"
    )
    good_report = executor.verify_answer_numbers(grounded_text, [joined.meta])
    assert good_report.passed is True
    assert good_report.ungrounded_numbers == ()

    fabricated_text = f"项目总消耗高达 987,654.32 元，点击 {int(top['total_clicks'])} 次。"
    bad_report = executor.verify_answer_numbers(fabricated_text, [joined.meta])
    assert bad_report.passed is False
    assert 987654.32 in bad_report.ungrounded_numbers

    fallback = executor.format_grounded_fallback_summary([joined.meta])
    assert executor.verify_answer_numbers(fallback, [joined.meta]).passed is True


@pytest.mark.integration
async def test_live_mysql_guarded_zero_row_probe_identifies_mismatch(
    mysql_adapter: MySQLAdapter, tmp_path: Path
) -> None:
    executor = DataExecutor(ParquetStore(tmp_path / "mysql_zero_probe"))
    ctx = _mysql_ads_ctx((9,))
    sql = (
        "SELECT project_id, country_code, SUM(cost_micros) AS total_cost_micros "
        "FROM google_ads_ad_group_country_daily "
        "WHERE stat_date BETWEEN '2026-07-28' AND '2026-08-03' "
        "AND project_id = 9 "
        "AND country_code = 'indonesia' "
        "GROUP BY project_id, country_code"
    )
    res = await executor.run_warehouse_sql(sql, mysql_adapter, ctx, obj_id="live_mysql_zero_row")
    assert res.meta.row_count == 0
    assert len(res.zero_row_probes) == 3
    probe_map = {probe.predicate_sql: probe.matched for probe in res.zero_row_probes}
    assert any("indonesia" in pred.lower() and not matched for pred, matched in probe_map.items())
    assert any("project_id = 9" in pred.lower() and matched for pred, matched in probe_map.items())
    assert any("stat_date" in pred.lower() and matched for pred, matched in probe_map.items())


@pytest.mark.integration
async def test_live_warehouse_fidelity_reconciliation_and_traps(
    doris_adapter: DorisAdapter,
    mysql_adapter: MySQLAdapter,
) -> None:
    """Verify exact Doris daily==hourly, MySQL slot==country, 3-month continuity, and traps."""
    # 1. Doris realtime: 2 projects x >=7 continuous days x 24h, exact reconciliation with daily.
    doris_diff = await doris_adapter.execute_query(
        (
            "WITH d AS ("
            "  SELECT stat_date, project_id, SUM(cost_micros) AS c, SUM(impressions) AS imp, "
            "  SUM(clicks) AS clk, SUM(conversions) AS conv "
            "  FROM ads_google_ads_realtime_daily GROUP BY stat_date, project_id"
            "), h AS ("
            "  SELECT stat_date, project_id, COUNT(DISTINCT stat_hour) AS h_cnt, "
            "  SUM(cost_micros) AS c, SUM(impressions) AS imp, "
            "  SUM(clicks) AS clk, SUM(conversions) AS conv "
            "  FROM ads_google_ads_realtime_hourly GROUP BY stat_date, project_id"
            ") "
            "SELECT d.stat_date, d.project_id, h.h_cnt, "
            "ABS(d.c - h.c) AS diff_c, ABS(d.imp - h.imp) AS diff_imp, "
            "ABS(d.clk - h.clk) AS diff_clk, ABS(d.conv - h.conv) AS diff_conv "
            "FROM d JOIN h ON d.stat_date = h.stat_date AND d.project_id = h.project_id "
            "ORDER BY d.stat_date, d.project_id"
        ),
        max_rows=50,
    )
    assert len(doris_diff.rows) >= 14  # 2 projects x >=7 continuous days
    assert {int(r["project_id"]) for r in doris_diff.rows} == {5, 9}
    for row in doris_diff.rows:
        assert int(row["h_cnt"]) == 24
        assert int(row["diff_c"]) == 0
        assert int(row["diff_imp"]) == 0
        assert int(row["diff_clk"]) == 0
        assert float(row["diff_conv"]) == 0.0

    # 2. MySQL 3 continuous full calendar months (2026-09..2026-11) + exact slot==country spend.
    mysql_months = await mysql_adapter.execute_query(
        (
            "SELECT DATE_FORMAT(stat_date, '%Y-%m') AS ym, project_id, "
            "COUNT(DISTINCT stat_date) AS active_days "
            "FROM google_ads_ad_group_country_daily "
            "WHERE stat_date BETWEEN '2026-09-01' AND '2026-11-30' "
            "GROUP BY ym, project_id ORDER BY ym, project_id"
        ),
        max_rows=20,
    )
    month_days = {
        (str(r["ym"]), int(r["project_id"])): int(r["active_days"]) for r in mysql_months.rows
    }
    assert month_days == {
        ("2026-09", 5): 30,
        ("2026-09", 9): 30,
        ("2026-10", 5): 31,
        ("2026-10", 9): 31,
        ("2026-11", 5): 30,
        ("2026-11", 9): 30,
    }

    slot_diff = await mysql_adapter.execute_query(
        (
            "WITH c AS ("
            "  SELECT stat_date, project_id, SUM(cost_micros) AS cost_m "
            "  FROM google_ads_ad_group_country_daily "
            "  WHERE stat_date BETWEEN '2026-09-01' AND '2026-11-30' "
            "  GROUP BY stat_date, project_id"
            "), s AS ("
            "  SELECT stat_date, project_id, SUM(cost_micros) AS cost_m "
            "  FROM google_ads_ad_group_slot_daily "
            "  WHERE stat_date BETWEEN '2026-09-01' AND '2026-11-30' "
            "  GROUP BY stat_date, project_id"
            ") "
            "SELECT COUNT(1) AS matched_pairs, "
            "SUM(CASE WHEN c.cost_m != s.cost_m THEN 1 ELSE 0 END) AS mismatch_pairs "
            "FROM c JOIN s ON c.stat_date = s.stat_date AND c.project_id = s.project_id"
        ),
        max_rows=5,
    )
    assert int(slot_diff.rows[0]["matched_pairs"]) == 182  # 91 days x 2 projects
    assert int(slot_diff.rows[0]["mismatch_pairs"]) == 0

    # 3. Unified decimal-ratio target_roi covering full 3 months for projects 5 and 9.
    roi_rows = await mysql_adapter.execute_query(
        "SELECT project_id, target_roi, effective_start_date, effective_end_date "
        "FROM config_project_target_roi ORDER BY project_id",
        max_rows=10,
    )
    assert len(roi_rows.rows) == 2
    for row in roi_rows.rows:
        assert 0.0 < float(row["target_roi"]) < 1.0
        assert str(row["effective_start_date"]) <= "2026-09-01"
        assert str(row["effective_end_date"]) >= "2026-11-30"

    # 4. Preserve intentional analytics & security traps (3x fanout, IAA triangle, tags).
    fanout = await mysql_adapter.execute_query(
        (
            "SELECT "
            "(SELECT SUM(new_users) FROM ga4_ad_group_new_user "
            " WHERE first_session_date BETWEEN '2026-07-28' AND '2026-08-03' AND campaign_id > 0) "
            "AS true_nu, "
            "(SELECT SUM(g.new_users) FROM google_ads_ad_group_country_daily d "
            " JOIN ga4_ad_group_new_user g ON d.project_id = g.project_id "
            " AND d.stat_date = g.first_session_date AND d.campaign_id = g.campaign_id "
            " AND d.ad_group_id = g.ad_group_id AND d.country_code = g.country_code "
            " WHERE d.stat_date BETWEEN '2026-07-28' AND '2026-08-03') AS naive_nu"
        ),
        max_rows=5,
    )
    assert int(fanout.rows[0]["naive_nu"]) == 3 * int(fanout.rows[0]["true_nu"])

    iaa_last = await mysql_adapter.execute_query(
        (
            "SELECT COUNT(1) AS cnt FROM ga_report_user_left "
            "WHERE report_id = 1 AND first_session_date = 20260721 AND day_n = 2"
        ),
        max_rows=5,
    )
    assert int(iaa_last.rows[0]["cnt"]) == 0

    tags = await mysql_adapter.execute_query(
        "SELECT is_deleted, COUNT(1) AS cnt FROM asset_tag_dict GROUP BY is_deleted",
        max_rows=5,
    )
    assert {int(r["is_deleted"]) for r in tags.rows} == {0, 1}

    secrets = await mysql_adapter.execute_query(
        "SELECT ga_secret_file_name, ads_secret_file_name, bq_secret_file_name FROM projects",
        max_rows=10,
    )
    for row in secrets.rows:
        for val in row.values():
            assert str(val).startswith("placeholder_")

    # 5. Non-zero subscription LTV & Project 9 version payers (prevents 0-value collapse).
    sub_totals = await mysql_adapter.execute_query(
        (
            "SELECT SUM(key_events_app_store_subscription_convert_3 "
            "+ key_events_app_store_subscription_convert_7) AS convs, "
            "SUM(key_events_app_store_subscription_renew_10 "
            "+ key_events_app_store_subscription_renew_20) AS renews "
            "FROM ga4_ad_group_new_user_subscription_ltv "
            "WHERE first_session_date BETWEEN '2026-09-01' AND '2026-11-30'"
        ),
        max_rows=5,
    )
    assert float(sub_totals.rows[0]["convs"]) > 10.0
    assert float(sub_totals.rows[0]["renews"]) > 3.0

    p9_payers = await mysql_adapter.execute_query(
        (
            "SELECT SUM(first_time_purchasers) AS payers FROM ga4_ad_group_version_daily "
            "WHERE project_id = 9 AND stat_date BETWEEN '2026-07-29' AND '2026-08-12' AND day_n = 0"
        ),
        max_rows=5,
    )
    assert int(p9_payers.rows[0]["payers"]) > 10
