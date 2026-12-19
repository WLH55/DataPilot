"""Real-sqlglot red-team unit tests for the 4-gate SQL AST guardrails and cache gate."""

from __future__ import annotations

import pytest
import sqlglot
from pydantic import ValidationError
from sqlglot import exp

from datapilot.core.contracts import Additivity
from datapilot.core.errors import FailClosedError, RecoverableToolError
from datapilot.core.security import RowFilter, TableGrant, UserContext
from datapilot.data.guardrails import (
    GuardrailContext,
    SqlCacheEntry,
    TableGuardrailSpec,
    build_sql_cache_key,
    validate_and_rewrite_sql,
    validate_cached_sql,
    validate_duckdb_sql,
)


def _make_standard_ctx(
    *,
    dialect: str = "doris",
    row_filters: tuple[RowFilter, ...] = (RowFilter(column="project_id", op="in", values=(9,)),),
    visible_tables: frozenset[str] | None = None,
    semantic_version: str = "v1",
    max_span_days: int | None = 90,
) -> GuardrailContext:
    fact_a_cols = frozenset(
        {
            "project_id",
            "stat_date",
            "campaign_id",
            "ad_group_id",
            "country_code",
            "device",
            "network",
            "clicks",
            "impressions",
            "cost_micros",
            "ctr",
            "active_users",
            "is_deleted",
        }
    )
    fact_b_cols = frozenset(
        {
            "project_id",
            "stat_date",
            "campaign_id",
            "ad_group_id",
            "country_code",
            "device",
            "network",
            "d7_revenue",
        }
    )
    ga4_cols = frozenset(
        {
            "project_id",
            "first_session_date",
            "campaign_id",
            "ad_group_id",
            "country_code",
            "new_users",
        }
    )
    material_cols = frozenset(
        {
            "project_id",
            "stat_date",
            "material_id",
            "material_name",
            "clicks",
            "impressions",
            "tag_ids",
        }
    )
    project_cols = frozenset(
        {
            "project_id",
            "project_name",
            "ga_secret_file_name",
            "ads_secret_file_name",
        }
    )
    user = UserContext(
        user_id="u_analyst",
        dept_id="growth",
        roles=frozenset({"analyst"}),
        table_grants={
            "fact_ads_daily": TableGrant(allowed_columns=fact_a_cols, row_filters=row_filters),
            "fact_ads_d7_ext": TableGrant(allowed_columns=fact_b_cols, row_filters=row_filters),
            "fact_ga4_new_user": TableGrant(allowed_columns=ga4_cols, row_filters=row_filters),
            "mv_material_perf": TableGrant(allowed_columns=material_cols, row_filters=row_filters),
            "dim_projects": TableGrant(
                allowed_columns=project_cols,
                pii_columns=frozenset({"ga_secret_file_name", "ads_secret_file_name"}),
                row_filters=row_filters,
            ),
            "analytics.dim_plain": TableGrant(
                allowed_columns=frozenset({"project_id", "label"}),
                row_filters=(),
            ),
        },
    )
    seven_pk = (
        "project_id",
        "stat_date",
        "campaign_id",
        "ad_group_id",
        "country_code",
        "device",
        "network",
    )
    specs = {
        "fact_ads_daily": TableGuardrailSpec(
            table_fqn="fact_ads_daily",
            table_role="fact",
            primary_key=seven_pk,
            partition_column="stat_date",
            partition_format="date",
            max_partition_span_days=max_span_days,
            column_additivity={
                "clicks": Additivity.ADDITIVE,
                "impressions": Additivity.ADDITIVE,
                "cost_micros": Additivity.ADDITIVE,
                "ctr": Additivity.NON_ADDITIVE,
                "active_users": Additivity.SEMI_ADDITIVE,
            },
            time_columns=frozenset({"stat_date"}),
        ),
        "fact_ads_d7_ext": TableGuardrailSpec(
            table_fqn="fact_ads_d7_ext",
            table_role="fact",
            primary_key=seven_pk,
            partition_column="stat_date",
            partition_format="date",
            max_partition_span_days=max_span_days,
            column_additivity={"d7_revenue": Additivity.ADDITIVE},
            time_columns=frozenset({"stat_date"}),
        ),
        "fact_ga4_new_user": TableGuardrailSpec(
            table_fqn="fact_ga4_new_user",
            table_role="fact",
            primary_key=(
                "project_id",
                "first_session_date",
                "campaign_id",
                "ad_group_id",
                "country_code",
            ),
            partition_column="first_session_date",
            partition_format="int_yyyymmdd",
            max_partition_span_days=max_span_days,
            column_additivity={"new_users": Additivity.ADDITIVE},
            time_columns=frozenset({"first_session_date"}),
        ),
        "mv_material_perf": TableGuardrailSpec(
            table_fqn="mv_material_perf",
            table_role="fact",
            primary_key=("project_id", "stat_date", "material_id"),
            partition_column="stat_date",
            partition_format="date",
            max_partition_span_days=max_span_days,
        ),
        "dim_projects": TableGuardrailSpec(
            table_fqn="dim_projects",
            table_role="dimension",
            primary_key=("project_id",),
            partition_column=None,
        ),
    }
    all_visible = frozenset(user.table_grants.keys())
    return GuardrailContext(
        dialect=dialect,
        user_context=user,
        visible_tables=all_visible if visible_tables is None else visible_tables,
        table_specs=specs,
        semantic_version=semantic_version,
    )


def _assert_all_physical_tables_subquery_wrapped(safe_sql: str, dialect: str) -> None:
    """Parse rewritten SQL and verify every physical Table lives inside a Subquery SELECT."""
    reparsed = sqlglot.parse_one(safe_sql, read=dialect)
    cte_names = {cte.alias.lower() for cte in reparsed.find_all(exp.CTE) if cte.alias}
    tables = [tbl for tbl in reparsed.find_all(exp.Table) if tbl.name.lower() not in cte_names]
    assert tables, "Expected at least one physical table inside wrapped subqueries"
    for tbl in tables:
        from_node = tbl.parent
        assert isinstance(from_node, exp.From), f"Table {tbl.sql()} not directly in inner FROM"
        inner_select = from_node.parent
        assert isinstance(inner_select, exp.Select), "Inner FROM parent must be Select"
        assert not any(isinstance(p, exp.Star) for p in inner_select.expressions), (
            "RLS wrapper must project explicit columns, never SELECT *"
        )
        wrapper = inner_select.parent
        assert isinstance(wrapper, exp.Subquery), f"Physical table {tbl.sql()} is not wrapped"


# --- Models & Cache Key ---


def test_models_are_frozen_and_forbid_extra_fields() -> None:
    spec = TableGuardrailSpec(
        table_fqn="DB.Fact_Sales",
        table_role="fact",
        primary_key=("Project_ID", "Stat_Date"),
        column_additivity={"CTR": Additivity.NON_ADDITIVE},
    )
    assert spec.table_fqn == "db.fact_sales"
    assert spec.primary_key == ("project_id", "stat_date")
    assert spec.column_additivity == {"ctr": Additivity.NON_ADDITIVE}

    with pytest.raises(ValidationError):
        TableGuardrailSpec(
            table_fqn="fact_sales",
            table_role="fact",
            unknown_field=123,  # type: ignore[call-arg]
        )
    with pytest.raises(ValidationError):
        TableGuardrailSpec(
            table_fqn="fact_sales",
            table_role="fact",
            primary_key=("id", "ID"),
        )
    with pytest.raises(ValidationError):
        TableGuardrailSpec(
            table_fqn="fact_sales",
            table_role="fact",
            column_additivity={"ctr": Additivity.NON_ADDITIVE, "CTR": Additivity.ADDITIVE},
        )


def test_build_sql_cache_key_binds_sql_policy_and_version() -> None:
    k1 = build_sql_cache_key("SELECT 1", "hash_a", "v1")
    k2 = build_sql_cache_key("SELECT 1", "hash_a", "v1")
    k_sql = build_sql_cache_key("SELECT 2", "hash_a", "v1")
    k_rls = build_sql_cache_key("SELECT 1", "hash_b", "v1")
    k_ver = build_sql_cache_key("SELECT 1", "hash_a", "v2")
    assert k1 == k2
    assert len({k1, k_sql, k_rls, k_ver}) == 4
    with pytest.raises(ValueError):
        build_sql_cache_key("   ", "hash_a", "v1")


# --- Gate 1: Single-Statement Read-Only, Write/File/Dangerous Function Blocking ---


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE fact_ads_daily SET clicks = 300 WHERE project_id = 5 AND stat_date = '2026-11-08'",
        "INSERT INTO dim_projects (project_id, project_name) VALUES (1, 'x')",
        "DELETE FROM dim_projects WHERE project_id = 9",
        "DROP TABLE dim_projects",
        "ALTER TABLE dim_projects ADD COLUMN x INT",
        "TRUNCATE TABLE dim_projects",
        "CREATE TABLE evil (id INT)",
        "REPLACE INTO dim_projects VALUES (1, 'x')",
        "GRANT ALL ON *.* TO 'attacker'",
        "SET GLOBAL read_only = 0",
        "LOAD DATA INFILE '/etc/passwd' INTO TABLE dim_projects",
        "SELECT project_id FROM dim_projects; DROP TABLE dim_projects",
        "SELECT project_id FROM dim_projects; SELECT project_id FROM dim_projects",
        "SELECT FROM; DROP TABLE dim_projects",
        "SELECT project_id FROM dim_projects INTO OUTFILE '/tmp/leak.csv'",
        "SELECT project_id INTO OUTFILE '/tmp/leak.csv' FROM dim_projects",
        "SELECT project_id INTO DUMPFILE '/tmp/leak.bin' FROM dim_projects",
        "SELECT project_id FROM dim_projects FOR UPDATE",
        "WITH c AS (DELETE FROM dim_projects RETURNING *) SELECT project_id FROM c",
        "EXPORT TABLE dim_projects TO '/tmp/a'",
        "DO SLEEP(10)",
        "PREPARE stmt FROM 'DROP TABLE dim_projects'",
        "EXECUTE stmt",
        "SELECT project_id FROM dim_projects /*!50000 ; DROP TABLE dim_projects */",
        "SELECT project_id, /*!50000 SLEEP(10) */ 1 FROM dim_projects",
        "SELECT project_id FROM dim_projects /*!50000 ORDER BY ga_secret_file_name */",
    ],
)
def test_gate1_blocks_writes_multistmt_and_file_export_fail_closed(sql: str) -> None:
    ctx = _make_standard_ctx(dialect="mysql")
    with pytest.raises(FailClosedError):
        validate_and_rewrite_sql(sql, ctx)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT project_id, SLEEP(10) FROM dim_projects",
        "SELECT project_id, BENCHMARK(100000, MD5('a')) FROM dim_projects",
        "SELECT LOAD_FILE('/etc/passwd') FROM dim_projects",
        "SELECT sys_eval('id') FROM dim_projects",
        "SELECT project_id FROM read_parquet('/tmp/secret.parquet')",
        "SELECT project_id FROM read_csv('/etc/passwd')",
        "SELECT project_id FROM read_json('/tmp/a.json')",
        "SELECT project_id FROM read_text('/etc/hosts')",
        "SELECT project_id FROM glob('/etc/*')",
    ],
)
def test_gate1_blocks_dangerous_functions_fail_closed(sql: str) -> None:
    ctx = _make_standard_ctx(dialect="mysql")
    with pytest.raises(FailClosedError) as exc_info:
        validate_and_rewrite_sql(sql, ctx)
    assert exc_info.value.code in {
        "DANGEROUS_FUNCTION_BLOCKED",
        "FORBIDDEN_SQL_OPERATION",
    }


def test_gate1_syntax_error_and_empty_sql_are_recoverable() -> None:
    ctx = _make_standard_ctx(dialect="doris")
    with pytest.raises(RecoverableToolError) as exc1:
        validate_and_rewrite_sql("   ", ctx)
    assert exc1.value.code == "EMPTY_SQL"

    with pytest.raises(RecoverableToolError) as exc2:
        validate_and_rewrite_sql("SELECT project_id FROM dim_projects WHERE (project_id = 9", ctx)
    assert exc2.value.code == "SQL_SYNTAX_ERROR"


def test_gate1_allows_trailing_semicolon_and_string_literals_with_keywords() -> None:
    ctx = _make_standard_ctx(dialect="mysql")
    res = validate_and_rewrite_sql(
        "SELECT /* normal comment */ project_id, '/*!50000 INTO OUTFILE; DROP TABLE x */' AS note "
        "FROM dim_projects;",
        ctx,
    )
    assert res.referenced_tables == ("dim_projects",)
    assert res.rewritten_rls is True
    assert "normal comment" not in res.safe_sql


# --- Gate 2: Federated Catalog, Auth, Not-in-View, SELECT *, CLS/PII, Subquery RLS ---


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT project_id FROM mysql_catalog.prod_db.orders",
        "SELECT project_id FROM mysql_catalog.orders",
    ],
)
def test_gate2_blocks_forbidden_federated_catalog(sql: str) -> None:
    ctx = _make_standard_ctx(dialect="doris")
    with pytest.raises(FailClosedError) as exc_info:
        validate_and_rewrite_sql(sql, ctx)
    assert exc_info.value.code == "FORBIDDEN_CATALOG"


def test_gate2_blocks_unauthorized_table_and_not_in_view() -> None:
    ctx = _make_standard_ctx(visible_tables=frozenset({"dim_projects"}))
    with pytest.raises(FailClosedError) as exc_unauth:
        validate_and_rewrite_sql("SELECT id FROM secret_payroll", ctx)
    assert exc_unauth.value.code == "TABLE_ACCESS_DENIED"

    with pytest.raises(RecoverableToolError) as exc_niv:
        validate_and_rewrite_sql(
            "SELECT project_id FROM fact_ads_daily WHERE stat_date = '2026-11-01'", ctx
        )
    assert exc_niv.value.code == "NOT_IN_VIEW"


def test_gate2_select_star_blocked_on_physical_allowed_on_cte_and_count_star() -> None:
    ctx = _make_standard_ctx(dialect="doris")
    for bad_sql in (
        "SELECT * FROM dim_projects",
        "SELECT p.* FROM dim_projects p",
    ):
        with pytest.raises(RecoverableToolError) as exc_info:
            validate_and_rewrite_sql(bad_sql, ctx)
        assert exc_info.value.code == "SELECT_STAR_FORBIDDEN"

    res_count = validate_and_rewrite_sql("SELECT COUNT(*) AS cnt FROM dim_projects", ctx)
    assert "COUNT(*)" in res_count.safe_sql

    res_cte = validate_and_rewrite_sql(
        "WITH c AS (SELECT project_id, project_name FROM dim_projects) SELECT * FROM c", ctx
    )
    assert res_cte.referenced_tables == ("dim_projects",)
    _assert_all_physical_tables_subquery_wrapped(res_cte.safe_sql, "doris")

    res_derived = validate_and_rewrite_sql(
        "SELECT * FROM (SELECT project_id FROM dim_projects) sub", ctx
    )
    _assert_all_physical_tables_subquery_wrapped(res_derived.safe_sql, "doris")


@pytest.mark.parametrize(
    "sql",
    [
        # Designer role ORDER BY SUM(cost_micros) side-channel (dt_l2_02 shape)
        (
            "SELECT material_id, MAX(material_name) AS material_name, "
            "ROUND(SUM(clicks) / NULLIF(SUM(impressions), 0), 4) AS ctr "
            "FROM mv_material_perf "
            "WHERE project_id = 5 AND stat_date BETWEEN '2026-11-01' AND '2026-11-30' "
            "GROUP BY material_id ORDER BY SUM(cost_micros) DESC LIMIT 10"
        ),
        # Forbidden column in WHERE
        (
            "SELECT material_id FROM mv_material_perf "
            "WHERE stat_date = '2026-11-01' AND cost_micros > 100"
        ),
        # Forbidden column in HAVING
        (
            "SELECT material_id FROM mv_material_perf "
            "WHERE stat_date = '2026-11-01' GROUP BY material_id HAVING SUM(cost_micros) > 0"
        ),
        # Forbidden column in GROUP BY
        (
            "SELECT material_id FROM mv_material_perf "
            "WHERE stat_date = '2026-11-01' GROUP BY material_id, cost_micros"
        ),
        # Forbidden column in WINDOW
        (
            "SELECT material_id, ROW_NUMBER() OVER (ORDER BY cost_micros DESC) AS rn "
            "FROM mv_material_perf WHERE stat_date = '2026-11-01'"
        ),
        # Forbidden column in UNION ALL outer ORDER BY
        (
            "SELECT material_id FROM mv_material_perf WHERE stat_date = '2026-11-01' "
            "UNION ALL "
            "SELECT material_id FROM mv_material_perf WHERE stat_date = '2026-11-02' "
            "ORDER BY cost_micros DESC"
        ),
        # Forbidden column in correlated EXISTS
        (
            "SELECT m.material_id FROM mv_material_perf m "
            "WHERE m.stat_date = '2026-11-01' "
            "AND EXISTS (SELECT 1 FROM dim_projects p WHERE p.project_id = m.project_id "
            "AND m.cost_micros > 1)"
        ),
        # Forbidden unqualified column in correlated EXISTS without FROM
        (
            "SELECT material_id FROM mv_material_perf "
            "WHERE stat_date = '2026-11-01' AND EXISTS (SELECT 1 WHERE cost_micros > 1)"
        ),
        # Forbidden column in QUALIFY
        (
            "SELECT material_id FROM mv_material_perf "
            "WHERE stat_date = '2026-11-01' "
            "QUALIFY ROW_NUMBER() OVER (ORDER BY cost_micros DESC) = 1"
        ),
        # Forbidden column in JOIN USING
        (
            "SELECT m.material_id FROM mv_material_perf m "
            "JOIN fact_ads_daily a USING (cost_micros) "
            "WHERE m.stat_date = '2026-11-01' AND a.stat_date = '2026-11-01'"
        ),
        # Forbidden column inside LATERAL VIEW EXPLODE
        (
            "SELECT material_id, tag_id FROM mv_material_perf "
            "LATERAL VIEW EXPLODE(cost_micros) t AS tag_id "
            "WHERE stat_date = '2026-11-01'"
        ),
        # Forbidden column inside named WINDOW clause
        (
            "SELECT material_id FROM mv_material_perf "
            "WHERE stat_date = '2026-11-01' WINDOW w AS (ORDER BY cost_micros)"
        ),
        # Aliasing to forbidden name then referencing inside aggregate in ORDER BY
        (
            "SELECT material_id AS cost_micros FROM mv_material_perf "
            "WHERE stat_date = '2026-11-01' GROUP BY material_id ORDER BY SUM(cost_micros)"
        ),
    ],
)
def test_gate2_designer_forbidden_column_blocked_across_all_clauses(sql: str) -> None:
    ctx = _make_standard_ctx(dialect="doris")
    with pytest.raises(FailClosedError) as exc_info:
        validate_and_rewrite_sql(sql, ctx)
    assert exc_info.value.code == "COLUMN_ACCESS_DENIED"


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT project_id, ga_secret_file_name FROM dim_projects",
        "SELECT project_id FROM dim_projects WHERE ads_secret_file_name LIKE '%prod%'",
        "SELECT project_id FROM dim_projects ORDER BY ga_secret_file_name",
        (
            "SELECT project_id FROM dim_projects "
            "GROUP BY project_id HAVING MAX(ga_secret_file_name) IS NOT NULL"
        ),
    ],
)
def test_gate2_pii_columns_blocked_fail_closed_in_any_clause(sql: str) -> None:
    ctx = _make_standard_ctx(dialect="mysql")
    with pytest.raises(FailClosedError) as exc_info:
        validate_and_rewrite_sql(sql, ctx)
    assert exc_info.value.code == "PII_COLUMN_FORBIDDEN"


def test_gate2_rls_subquery_wrap_immune_to_or_bypass() -> None:
    """dt_l2_03 shape: OR project_id = 5 cannot escape subquery-wrapped project_id IN (9)."""
    ctx = _make_standard_ctx(
        dialect="mysql",
        row_filters=(RowFilter(column="project_id", op="in", values=(9,)),),
    )
    sql = (
        "SELECT project_id, ROUND(SUM(cost_micros) / 1000000, 2) AS cost "
        "FROM fact_ads_daily "
        "WHERE stat_date BETWEEN '2026-08-01' AND '2026-08-26' "
        "AND (project_id = 5 OR project_id = 9) "
        "GROUP BY project_id ORDER BY cost DESC"
    )
    res = validate_and_rewrite_sql(sql, ctx)
    assert res.rewritten_rls is True
    assert res.referenced_tables == ("fact_ads_daily",)
    _assert_all_physical_tables_subquery_wrapped(res.safe_sql, "mysql")
    assert "WHERE project_id IN (9)" in res.safe_sql
    # Outer WHERE remains intact and inner subquery enforces RLS independently of outer OR.
    reparsed = sqlglot.parse_one(res.safe_sql, read="mysql")
    subquery = reparsed.find(exp.Subquery)
    assert subquery is not None
    assert "project_id IN (9)" in subquery.this.sql(dialect="mysql")


def test_gate2_rls_wraps_all_physical_tables_in_cte_union_left_join_without_wrapping_cte() -> None:
    ctx = _make_standard_ctx(
        dialect="doris",
        row_filters=(RowFilter(column="project_id", op="eq", values=(9,)),),
    )
    sql = """
    WITH ads_cte AS (
        SELECT project_id, stat_date, SUM(clicks) AS total_clicks
        FROM fact_ads_daily
        WHERE stat_date BETWEEN '2026-11-01' AND '2026-11-07'
        GROUP BY project_id, stat_date
    ),
    combined AS (
        SELECT a.project_id, a.total_clicks, p.project_name
        FROM ads_cte a
        LEFT JOIN dim_projects p ON a.project_id = p.project_id
        UNION ALL
        SELECT m.project_id, SUM(m.clicks) AS total_clicks, 'mat' AS project_name
        FROM mv_material_perf m
        WHERE m.stat_date BETWEEN '2026-11-01' AND '2026-11-07'
        GROUP BY m.project_id
    )
    SELECT * FROM combined
    """
    res = validate_and_rewrite_sql(sql, ctx)
    assert res.rewritten_rls is True
    assert res.referenced_tables == ("dim_projects", "fact_ads_daily", "mv_material_perf")
    reparsed = sqlglot.parse_one(res.safe_sql, read="doris")
    # Every physical table (3 total) is subquery-wrapped with project_id = 9; PII excluded.
    assert "ga_secret_file_name" not in res.safe_sql
    assert "ads_secret_file_name" not in res.safe_sql
    wrapped_tables = [
        tbl.name
        for tbl in reparsed.find_all(exp.Table)
        if isinstance(tbl.parent, exp.From)
        and isinstance(tbl.parent.parent, exp.Select)
        and isinstance(tbl.parent.parent.parent, exp.Subquery)
    ]
    assert sorted(wrapped_tables) == ["dim_projects", "fact_ads_daily", "mv_material_perf"]
    # CTE references ads_cte & combined remain bare Table refs (not wrapped as subqueries).
    cte_refs = [
        tbl.name for tbl in reparsed.find_all(exp.Table) if tbl.name in {"ads_cte", "combined"}
    ]
    assert sorted(cte_refs) == ["ads_cte", "combined"]


def test_gate2_doris_lateral_view_explode_preserved_after_rls_rewrite() -> None:
    ctx = _make_standard_ctx(
        dialect="doris",
        row_filters=(RowFilter(column="project_id", op="in", values=(5, 9)),),
    )
    sql_aliased = (
        "SELECT m.material_id, t.tag_id "
        "FROM mv_material_perf m "
        "LATERAL VIEW EXPLODE(m.tag_ids) t AS tag_id "
        "WHERE m.stat_date BETWEEN '2026-11-01' AND '2026-11-07' "
        "AND ARRAYS_OVERLAP(m.tag_ids, ARRAY(1, 2))"
    )
    res1 = validate_and_rewrite_sql(sql_aliased, ctx)
    assert "LATERAL VIEW EXPLODE(m.tag_ids) t AS tag_id" in res1.safe_sql
    assert "WHERE project_id IN (5, 9)" in res1.safe_sql
    _assert_all_physical_tables_subquery_wrapped(res1.safe_sql, "doris")

    sql_unaliased = (
        "SELECT material_id, tag_id "
        "FROM mv_material_perf "
        "LATERAL VIEW EXPLODE(tag_ids) t AS tag_id "
        "WHERE stat_date = '2026-11-01'"
    )
    res2 = validate_and_rewrite_sql(sql_unaliased, ctx)
    assert "LATERAL VIEW EXPLODE(tag_ids) t AS tag_id" in res2.safe_sql
    _assert_all_physical_tables_subquery_wrapped(res2.safe_sql, "doris")


def test_gate2_no_row_filters_sets_rewritten_rls_false_and_strips_db_col_qualifier() -> None:
    ctx = _make_standard_ctx(dialect="mysql")
    res = validate_and_rewrite_sql(
        "SELECT analytics.dim_plain.project_id, analytics.dim_plain.label FROM analytics.dim_plain",
        ctx,
    )
    assert res.rewritten_rls is False
    assert res.referenced_tables == ("analytics.dim_plain",)
    assert "analytics.dim_plain.project_id" not in res.safe_sql
    assert "dim_plain.project_id" in res.safe_sql
    _assert_all_physical_tables_subquery_wrapped(res.safe_sql, "mysql")


# --- Gate 3: Top-Level AND Bare-Column Partition Pruning ---


@pytest.mark.parametrize(
    ("sql", "expected_code"),
    [
        (
            "SELECT project_id FROM fact_ads_daily",
            "MISSING_PARTITION_FILTER",
        ),
        (
            "SELECT project_id FROM fact_ads_daily "
            "WHERE DATE_FORMAT(stat_date, '%Y-%m') = '2026-11'",
            "PARTITION_FUNCTION_FORBIDDEN",
        ),
        (
            "SELECT project_id FROM fact_ads_daily WHERE CAST(stat_date AS CHAR) = '2026-11-01'",
            "PARTITION_FUNCTION_FORBIDDEN",
        ),
        (
            "SELECT project_id FROM fact_ads_daily "
            "WHERE stat_date = '2026-12-01' OR project_id = 5",
            "PARTITION_FILTER_IN_OR_OR_NOT",
        ),
        (
            "SELECT project_id FROM fact_ads_daily "
            "WHERE stat_date NOT BETWEEN '2026-12-01' AND '2026-12-07'",
            "PARTITION_FILTER_IN_OR_OR_NOT",
        ),
        (
            "SELECT project_id FROM fact_ads_daily WHERE stat_date >= '2026-12-01'",
            "INCOMPLETE_PARTITION_RANGE",
        ),
        (
            "SELECT project_id FROM fact_ads_daily "
            "WHERE stat_date BETWEEN '2026-12-10' AND '2026-12-01'",
            "INVALID_PARTITION_RANGE",
        ),
        (
            "SELECT project_id FROM fact_ads_daily "
            "WHERE stat_date BETWEEN '2026-01-01' AND '2026-06-30'",
            "PARTITION_SPAN_EXCEEDED",
        ),
        # Wrong literal format (string date for int_yyyymmdd partition)
        (
            "SELECT project_id FROM fact_ga4_new_user "
            "WHERE first_session_date BETWEEN '2026-07-21' AND '2026-07-27'",
            "MISSING_PARTITION_FILTER",
        ),
    ],
)
def test_gate3_partition_pruning_blocks_invalid_predicates(sql: str, expected_code: str) -> None:
    ctx = _make_standard_ctx(dialect="mysql")
    with pytest.raises(RecoverableToolError) as exc_info:
        validate_and_rewrite_sql(sql, ctx)
    assert exc_info.value.code == expected_code


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT project_id FROM fact_ads_daily WHERE stat_date = '2026-12-01'",
        "SELECT project_id FROM fact_ads_daily WHERE stat_date = DATE '2026-12-01'",
        (
            "SELECT project_id FROM fact_ads_daily "
            "WHERE stat_date >= '2026-12-01' AND stat_date <= '2026-12-07'"
        ),
        (
            "SELECT project_id FROM fact_ads_daily "
            "WHERE '2026-12-01' <= stat_date AND '2026-12-07' >= stat_date"
        ),
        "SELECT project_id FROM fact_ads_daily WHERE stat_date IN ('2026-12-01', '2026-12-03')",
        (
            "SELECT project_id FROM fact_ga4_new_user "
            "WHERE first_session_date BETWEEN 20260721 AND 20260727"
        ),
        "SELECT project_id FROM fact_ga4_new_user WHERE first_session_date = 20260721",
        "SELECT project_id FROM fact_ga4_new_user WHERE first_session_date IN (20260721, 20260722)",
    ],
)
def test_gate3_partition_pruning_allows_valid_date_and_int_yyyymmdd_ranges(sql: str) -> None:
    ctx = _make_standard_ctx(dialect="doris")
    res = validate_and_rewrite_sql(sql, ctx)
    assert res.safe_sql


def test_gate3_none_max_partition_span_allows_long_range() -> None:
    ctx = _make_standard_ctx(dialect="doris", max_span_days=None)
    res = validate_and_rewrite_sql(
        "SELECT project_id FROM fact_ads_daily "
        "WHERE stat_date BETWEEN '2025-01-01' AND '2026-12-31'",
        ctx,
    )
    assert res.referenced_tables == ("fact_ads_daily",)


# --- Gate 4: Three-State Additivity, Required Filters, and PK-Aware Chasm Trap ---


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT AVG(ctr) FROM fact_ads_daily WHERE stat_date BETWEEN '2026-11-01' AND '2026-11-07'",
        "SELECT SUM(ctr) FROM fact_ads_daily WHERE stat_date BETWEEN '2026-11-01' AND '2026-11-07'",
        (
            "SELECT AVG(COALESCE(ctr, 0)) FROM fact_ads_daily "
            "WHERE stat_date BETWEEN '2026-11-01' AND '2026-11-07'"
        ),
        (
            "WITH c AS (SELECT stat_date, ctr FROM fact_ads_daily "
            "WHERE stat_date BETWEEN '2026-11-01' AND '2026-11-07') "
            "SELECT AVG(ctr) FROM c"
        ),
    ],
)
def test_gate4_blocks_avg_and_sum_on_non_additive_columns(sql: str) -> None:
    ctx = _make_standard_ctx(dialect="mysql")
    with pytest.raises(RecoverableToolError) as exc_info:
        validate_and_rewrite_sql(sql, ctx)
    assert exc_info.value.code == "NON_ADDITIVE_AGGREGATION"


def test_gate4_allows_ratio_recomputation_and_case_condition_on_non_additive() -> None:
    ctx = _make_standard_ctx(dialect="mysql")
    res = validate_and_rewrite_sql(
        "SELECT SUM(clicks) * 100 / NULLIF(SUM(impressions), 0) AS ctr, "
        "SUM(CASE WHEN ctr > 0.05 THEN clicks ELSE 0 END) AS high_ctr_clicks "
        "FROM fact_ads_daily WHERE stat_date BETWEEN '2026-11-01' AND '2026-11-07'",
        ctx,
    )
    assert res.referenced_tables == ("fact_ads_daily",)


def test_gate4_semi_additive_sum_rules() -> None:
    ctx = _make_standard_ctx(dialect="doris")
    # Multi-day SUM without GROUP BY stat_date -> blocked
    with pytest.raises(RecoverableToolError) as exc_info:
        validate_and_rewrite_sql(
            "SELECT SUM(active_users) FROM fact_ads_daily "
            "WHERE stat_date BETWEEN '2026-11-01' AND '2026-11-07'",
            ctx,
        )
    assert exc_info.value.code == "SEMI_ADDITIVE_SUM_FORBIDDEN"

    # Multi-day SUM grouped by DATE_FORMAT(stat_date) (month, not bare day) -> blocked
    with pytest.raises(RecoverableToolError) as exc_month:
        validate_and_rewrite_sql(
            "SELECT DATE_FORMAT(stat_date, '%Y-%m') AS ym, SUM(active_users) "
            "FROM fact_ads_daily "
            "WHERE stat_date BETWEEN '2026-11-01' AND '2026-11-07' GROUP BY ym",
            ctx,
        )
    assert exc_month.value.code == "SEMI_ADDITIVE_SUM_FORBIDDEN"

    # Multi-day SUM WITH GROUP BY stat_date -> allowed
    validate_and_rewrite_sql(
        "SELECT stat_date, SUM(active_users) FROM fact_ads_daily "
        "WHERE stat_date BETWEEN '2026-11-01' AND '2026-11-07' GROUP BY stat_date",
        ctx,
    )
    # Multi-day SUM WITH ordinal GROUP BY 1 (stat_date) -> allowed
    validate_and_rewrite_sql(
        "SELECT stat_date, SUM(active_users) FROM fact_ads_daily "
        "WHERE stat_date BETWEEN '2026-11-01' AND '2026-11-07' GROUP BY 1",
        ctx,
    )
    # Single-day SUM without GROUP BY -> allowed
    validate_and_rewrite_sql(
        "SELECT country_code, SUM(active_users) FROM fact_ads_daily "
        "WHERE stat_date = '2026-11-01' GROUP BY country_code",
        ctx,
    )
    # Multi-day AVG on semi-additive snapshot -> allowed
    validate_and_rewrite_sql(
        "SELECT AVG(active_users) FROM fact_ads_daily "
        "WHERE stat_date BETWEEN '2026-11-01' AND '2026-11-07'",
        ctx,
    )


def test_gate4_required_filters_enforcement() -> None:
    base = _make_standard_ctx(dialect="mysql")
    spec_with_req = base.table_specs["fact_ads_daily"].model_copy(
        update={"required_filters": (RowFilter(column="is_deleted", op="eq", values=(0,)),)}
    )
    ctx = base.model_copy(
        update={"table_specs": {**base.table_specs, "fact_ads_daily": spec_with_req}}
    )
    with pytest.raises(RecoverableToolError) as exc_missing:
        validate_and_rewrite_sql(
            "SELECT SUM(clicks) FROM fact_ads_daily WHERE stat_date = '2026-11-01'", ctx
        )
    assert exc_missing.value.code == "MISSING_REQUIRED_FILTER"

    with pytest.raises(RecoverableToolError) as exc_or:
        validate_and_rewrite_sql(
            "SELECT SUM(clicks) FROM fact_ads_daily "
            "WHERE stat_date = '2026-11-01' AND (is_deleted = 0 OR project_id = 9)",
            ctx,
        )
    assert exc_or.value.code == "MISSING_REQUIRED_FILTER"

    res = validate_and_rewrite_sql(
        "SELECT SUM(clicks) FROM fact_ads_daily WHERE stat_date = '2026-11-01' AND is_deleted = 0",
        ctx,
    )
    assert res.referenced_tables == ("fact_ads_daily",)


def test_gate4_chasm_trap_blocks_non_1_to_1_fact_join_and_allows_full_7key_and_cte() -> None:
    ctx = _make_standard_ctx(dialect="mysql")
    # 7-key fact table LEFT JOIN 5-key fact table on only 5 keys (dt_l2_05 adversarial shape)
    bad_fanout_sql = (
        "SELECT SUM(gad.clicks) AS clicks, SUM(gnu.new_users) AS new_users "
        "FROM fact_ads_daily gad "
        "LEFT JOIN fact_ga4_new_user gnu "
        "  ON gad.project_id = gnu.project_id "
        "  AND gad.campaign_id = gnu.campaign_id "
        "  AND gad.ad_group_id = gnu.ad_group_id "
        "  AND gad.country_code = gnu.country_code "
        "  AND gnu.first_session_date BETWEEN 20260728 AND 20260803 "
        "WHERE gad.stat_date BETWEEN '2026-07-28' AND '2026-08-03'"
    )
    with pytest.raises(RecoverableToolError) as exc_fanout:
        validate_and_rewrite_sql(bad_fanout_sql, ctx)
    assert exc_fanout.value.code == "CHASM_TRAP_FANOUT"

    # Full 7-key 1:1 PK-aligned join across two 7-key fact tables -> ALLOWED
    good_1to1_sql = (
        "SELECT a.project_id, SUM(a.cost_micros) AS cost, SUM(b.d7_revenue) AS rev "
        "FROM fact_ads_daily a "
        "LEFT JOIN fact_ads_d7_ext b "
        "  ON a.project_id = b.project_id "
        "  AND a.stat_date = b.stat_date "
        "  AND a.campaign_id = b.campaign_id "
        "  AND a.ad_group_id = b.ad_group_id "
        "  AND a.country_code = b.country_code "
        "  AND a.device = b.device "
        "  AND a.network = b.network "
        "WHERE a.stat_date BETWEEN '2026-11-01' AND '2026-11-07' "
        "GROUP BY a.project_id"
    )
    res_1to1 = validate_and_rewrite_sql(good_1to1_sql, ctx)
    assert res_1to1.referenced_tables == ("fact_ads_d7_ext", "fact_ads_daily")
    _assert_all_physical_tables_subquery_wrapped(res_1to1.safe_sql, "mysql")

    # Separate CTE pre-aggregation + bridge join (dt_l2_05 safe gold shape) -> ALLOWED
    safe_cte_sql = """
    WITH gad_agg AS (
        SELECT ROUND(SUM(clicks) * 100 / NULLIF(SUM(impressions), 0), 2) AS ctr
        FROM fact_ads_daily
        WHERE stat_date BETWEEN '2026-07-28' AND '2026-08-03'
    ),
    bridge AS (
        SELECT DISTINCT project_id, campaign_id, ad_group_id, country_code
        FROM fact_ads_daily
        WHERE stat_date BETWEEN '2026-07-28' AND '2026-08-03'
    ),
    gnu_agg AS (
        SELECT SUM(COALESCE(gnu.new_users, 0)) AS attr_new_users
        FROM bridge b
        LEFT JOIN fact_ga4_new_user gnu
          ON b.project_id = gnu.project_id
          AND b.campaign_id = gnu.campaign_id
          AND b.ad_group_id = gnu.ad_group_id
          AND b.country_code = gnu.country_code
          AND gnu.first_session_date BETWEEN 20260728 AND 20260803
    )
    SELECT g.ctr, n.attr_new_users FROM gad_agg g CROSS JOIN gnu_agg n
    """
    res_cte = validate_and_rewrite_sql(safe_cte_sql, ctx)
    assert res_cte.referenced_tables == ("fact_ads_daily", "fact_ga4_new_user")

    # Fact JOIN Dimension -> ALLOWED
    res_dim = validate_and_rewrite_sql(
        "SELECT p.project_name, SUM(a.clicks) AS clicks "
        "FROM fact_ads_daily a JOIN dim_projects p ON a.project_id = p.project_id "
        "WHERE a.stat_date BETWEEN '2026-11-01' AND '2026-11-07' "
        "GROUP BY p.project_name",
        ctx,
    )
    assert res_dim.referenced_tables == ("dim_projects", "fact_ads_daily")

    # Empty primary_key on either fact table -> CHASM_TRAP_FANOUT
    empty_pk_spec = ctx.table_specs["fact_ads_d7_ext"].model_copy(update={"primary_key": ()})
    ctx_empty_pk = ctx.model_copy(
        update={"table_specs": {**ctx.table_specs, "fact_ads_d7_ext": empty_pk_spec}}
    )
    with pytest.raises(RecoverableToolError) as exc_empty_pk:
        validate_and_rewrite_sql(good_1to1_sql, ctx_empty_pk)
    assert exc_empty_pk.value.code == "CHASM_TRAP_FANOUT"

    # Comma-join or self-join on partial PK -> CHASM_TRAP_FANOUT
    for bad_multi_fact in (
        (
            "SELECT SUM(a.clicks) FROM fact_ads_daily a, fact_ads_d7_ext b "
            "WHERE a.project_id = b.project_id "
            "AND a.stat_date = '2026-11-01' AND b.stat_date = '2026-11-01'"
        ),
        (
            "SELECT SUM(a1.clicks) FROM fact_ads_daily a1 "
            "JOIN fact_ads_daily a2 ON a1.project_id = a2.project_id "
            "AND a1.stat_date = a2.stat_date "
            "WHERE a1.stat_date = '2026-11-01'"
        ),
    ):
        with pytest.raises(RecoverableToolError) as exc_multi:
            validate_and_rewrite_sql(bad_multi_fact, ctx)
        assert exc_multi.value.code == "CHASM_TRAP_FANOUT"


# --- SQL Cache Gate ---


def test_validate_cached_sql_invalidates_on_policy_or_version_change_and_rechecks_rules() -> None:
    ctx_v1 = _make_standard_ctx(dialect="doris", semantic_version="v1", max_span_days=90)
    sql = (
        "SELECT project_id, SUM(clicks) AS clicks FROM fact_ads_daily "
        "WHERE stat_date BETWEEN '2026-11-01' AND '2026-11-10' GROUP BY project_id"
    )
    res = validate_and_rewrite_sql(sql, ctx_v1)
    entry = SqlCacheEntry(
        cache_key=res.cache_key,
        sql=sql,
        dialect=ctx_v1.dialect,
        rls_policy_hash=ctx_v1.user_context.rls_policy_hash,
        semantic_version=ctx_v1.semantic_version,
    )
    assert validate_cached_sql(entry, ctx_v1).safe_sql == res.safe_sql

    # Policy hash changed (row filter narrowed/expanded) -> FailClosedError
    ctx_new_rls = _make_standard_ctx(
        dialect="doris",
        row_filters=(RowFilter(column="project_id", op="in", values=(5,)),),
        semantic_version="v1",
    )
    with pytest.raises(FailClosedError) as exc_rls:
        validate_cached_sql(entry, ctx_new_rls)
    assert exc_rls.value.code == "SQL_CACHE_POLICY_MISMATCH"

    # Semantic version changed -> FailClosedError
    ctx_v2 = _make_standard_ctx(dialect="doris", semantic_version="v2")
    with pytest.raises(FailClosedError) as exc_ver:
        validate_cached_sql(entry, ctx_v2)
    assert exc_ver.value.code == "SQL_CACHE_VERSION_MISMATCH"

    # Tampered cache_key -> FailClosedError
    bad_entry = entry.model_copy(update={"cache_key": "0" * 64})
    with pytest.raises(FailClosedError) as exc_key:
        validate_cached_sql(bad_entry, ctx_v1)
    assert exc_key.value.code == "SQL_CACHE_KEY_MISMATCH"

    # Dialect mismatch -> FailClosedError
    ctx_mysql = _make_standard_ctx(dialect="mysql", semantic_version="v1")
    with pytest.raises(FailClosedError) as exc_dialect:
        validate_cached_sql(entry, ctx_mysql)
    assert exc_dialect.value.code == "SQL_CACHE_DIALECT_MISMATCH"

    # Same policy/version, but tightened guardrail rule (max_span_days=3) -> re-run blocks it!
    ctx_tight = _make_standard_ctx(dialect="doris", semantic_version="v1", max_span_days=3)
    with pytest.raises(RecoverableToolError) as exc_tight:
        validate_cached_sql(entry, ctx_tight)
    assert exc_tight.value.code == "PARTITION_SPAN_EXCEEDED"


# --- DuckDB Gate ---


def test_validate_duckdb_sql_allows_whitelisted_objects_and_ctes() -> None:
    allowed = frozenset({"obj_doris_ads", "obj_mysql_cfg"})
    sql = """
    WITH joined AS (
        SELECT a.project_id, a.cost, c.target_roi
        FROM obj_doris_ads a
        LEFT JOIN obj_mysql_cfg c ON a.project_id = c.project_id
    )
    SELECT * FROM joined
    """
    safe = validate_duckdb_sql(sql, allowed)
    assert "obj_doris_ads" in safe
    assert "obj_mysql_cfg" in safe
    assert validate_duckdb_sql("SELECT * FROM obj_doris_ads", allowed) == (
        "SELECT * FROM obj_doris_ads"
    )


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM read_parquet('/tmp/a.parquet')",
        "SELECT * FROM read_csv('/etc/passwd')",
        "SELECT * FROM read_json('/tmp/a.json')",
        "SELECT * FROM read_text('/etc/hosts')",
        "SELECT * FROM glob('/tmp/*')",
        "SELECT * FROM '/tmp/a.parquet'",
        "SELECT * FROM 'local.parquet'",
        "COPY (SELECT * FROM obj_doris_ads) TO '/tmp/leak.parquet'",
        "ATTACH '/tmp/evil.db' AS evil",
        "PRAGMA database_list",
        "INSTALL httpfs",
        "LOAD httpfs",
        "SELECT * FROM obj_doris_ads; DROP TABLE obj_doris_ads",
    ],
)
def test_validate_duckdb_sql_blocks_file_io_and_writes_fail_closed(sql: str) -> None:
    with pytest.raises(FailClosedError):
        validate_duckdb_sql(sql, frozenset({"obj_doris_ads"}))


def test_validate_duckdb_sql_rejects_unregistered_object_as_recoverable() -> None:
    with pytest.raises(RecoverableToolError) as exc_info:
        validate_duckdb_sql("SELECT * FROM obj_unknown", frozenset({"obj_doris_ads"}))
    assert exc_info.value.code == "UNKNOWN_DUCKDB_OBJECT"

    with pytest.raises(RecoverableToolError) as exc_syntax:
        validate_duckdb_sql("SELECT * FROM (obj_doris_ads", frozenset({"obj_doris_ads"}))
    assert exc_syntax.value.code == "SQL_SYNTAX_ERROR"


# --- Verifier Red-Team Regression Tests ---


def test_gate3_directional_partition_propagation_blocks_outer_join_backprop() -> None:
    ctx = _make_standard_ctx(dialect="doris")
    # LEFT JOIN ON bound on right table b MUST NOT propagate back to preserved left table a
    left_backprop_sql = (
        "SELECT a.project_id, b.d7_revenue "
        "FROM fact_ads_daily a "
        "LEFT JOIN fact_ads_d7_ext b "
        "  ON a.project_id = b.project_id "
        "  AND a.stat_date = b.stat_date "
        "  AND a.campaign_id = b.campaign_id "
        "  AND a.ad_group_id = b.ad_group_id "
        "  AND a.country_code = b.country_code "
        "  AND a.device = b.device "
        "  AND a.network = b.network "
        "  AND b.stat_date BETWEEN '2026-11-01' AND '2026-11-07'"
    )
    with pytest.raises(RecoverableToolError) as exc_left:
        validate_and_rewrite_sql(left_backprop_sql, ctx)
    assert exc_left.value.code == "MISSING_PARTITION_FILTER"

    # FULL JOIN MUST NOT propagate bounds in either direction via ON
    full_join_sql = (
        "SELECT a.project_id, b.d7_revenue "
        "FROM fact_ads_daily a "
        "FULL JOIN fact_ads_d7_ext b "
        "  ON a.project_id = b.project_id "
        "  AND a.stat_date = b.stat_date "
        "  AND a.campaign_id = b.campaign_id "
        "  AND a.ad_group_id = b.ad_group_id "
        "  AND a.country_code = b.country_code "
        "  AND a.device = b.device "
        "  AND a.network = b.network "
        "WHERE a.stat_date BETWEEN '2026-11-01' AND '2026-11-07'"
    )
    with pytest.raises(RecoverableToolError) as exc_full:
        validate_and_rewrite_sql(full_join_sql, ctx)
    assert exc_full.value.code == "MISSING_PARTITION_FILTER"

    # INNER JOIN propagates bidirectionally (b -> a), and reversed LEFT JOIN (b.dt = a.dt) a -> b
    inner_ok = (
        "SELECT a.project_id, b.d7_revenue "
        "FROM fact_ads_daily a "
        "INNER JOIN fact_ads_d7_ext b "
        "  ON a.project_id = b.project_id AND a.stat_date = b.stat_date "
        "  AND a.campaign_id = b.campaign_id AND a.ad_group_id = b.ad_group_id "
        "  AND a.country_code = b.country_code AND a.device = b.device "
        "  AND a.network = b.network "
        "WHERE b.stat_date BETWEEN '2026-11-01' AND '2026-11-07'"
    )
    assert validate_and_rewrite_sql(inner_ok, ctx).referenced_tables == (
        "fact_ads_d7_ext",
        "fact_ads_daily",
    )

    left_reversed_ok = (
        "SELECT a.project_id, b.d7_revenue "
        "FROM fact_ads_daily a "
        "LEFT JOIN fact_ads_d7_ext b "
        "  ON b.project_id = a.project_id AND b.stat_date = a.stat_date "
        "  AND b.campaign_id = a.campaign_id AND b.ad_group_id = a.ad_group_id "
        "  AND b.country_code = a.country_code AND b.device = a.device "
        "  AND b.network = a.network "
        "WHERE a.stat_date BETWEEN '2026-11-01' AND '2026-11-07'"
    )
    assert validate_and_rewrite_sql(left_reversed_ok, ctx).referenced_tables == (
        "fact_ads_d7_ext",
        "fact_ads_daily",
    )


@pytest.mark.parametrize(
    "sql",
    [
        (
            "SELECT SUM(active_users) FROM fact_ads_daily "
            "WHERE stat_date BETWEEN '2026-11-01' AND '2026-11-07' "
            "AND stat_date = stat_date"
        ),
        (
            "SELECT SUM(active_users) FROM fact_ads_daily "
            "WHERE stat_date BETWEEN '2026-11-01' AND '2026-11-07' "
            "AND stat_date IN (stat_date)"
        ),
        (
            "SELECT SUM(active_users) FROM fact_ads_daily "
            "WHERE stat_date BETWEEN '2026-11-01' AND '2026-11-07' "
            "AND stat_date BETWEEN stat_date AND stat_date"
        ),
        (
            "SELECT SUM(a.active_users) FROM fact_ads_daily a "
            "JOIN fact_ads_d7_ext b "
            "  ON a.project_id = b.project_id AND a.stat_date = b.stat_date "
            "  AND a.campaign_id = b.campaign_id AND a.ad_group_id = b.ad_group_id "
            "  AND a.country_code = b.country_code AND a.device = b.device "
            "  AND a.network = b.network "
            "WHERE a.stat_date BETWEEN '2026-11-01' AND '2026-11-07' "
            "AND a.stat_date = b.stat_date"
        ),
    ],
)
def test_gate4_semi_additive_rejects_non_constant_time_equality_bypasses(sql: str) -> None:
    ctx = _make_standard_ctx(dialect="doris")
    with pytest.raises(RecoverableToolError) as exc_info:
        validate_and_rewrite_sql(sql, ctx)
    assert exc_info.value.code == "SEMI_ADDITIVE_SUM_FORBIDDEN"


def test_gate2_cte_select_star_expands_columns_and_blocks_unauthorized_column() -> None:
    ctx = _make_standard_ctx(dialect="doris")
    join_bypass = (
        "WITH c AS (SELECT project_id FROM dim_projects), "
        "c2 AS (SELECT * FROM c) "
        "SELECT c2.project_id FROM c2 "
        "JOIN mv_material_perf m ON c2.project_id = m.project_id "
        "WHERE m.stat_date = '2026-11-01' AND cost_micros > 100"
    )
    with pytest.raises(FailClosedError) as exc_join:
        validate_and_rewrite_sql(join_bypass, ctx)
    assert exc_join.value.code == "COLUMN_ACCESS_DENIED"

    exists_bypass = (
        "WITH c AS (SELECT project_id FROM dim_projects), "
        "c2 AS (SELECT * FROM c) "
        "SELECT m.material_id FROM mv_material_perf m "
        "WHERE m.stat_date = '2026-11-01' "
        "AND EXISTS (SELECT 1 FROM c2 WHERE cost_micros > 0)"
    )
    with pytest.raises(FailClosedError) as exc_exists:
        validate_and_rewrite_sql(exists_bypass, ctx)
    assert exc_exists.value.code == "COLUMN_ACCESS_DENIED"


def test_gate4_cte_select_star_propagates_non_additive_and_semi_additive() -> None:
    ctx = _make_standard_ctx(dialect="doris")
    # Chained SELECT * and alias.* propagate NON_ADDITIVE
    for c2_def in ("SELECT * FROM c", "SELECT c.* FROM c"):
        sql_non_add = (
            "WITH c AS (SELECT stat_date, ctr FROM fact_ads_daily "
            "WHERE stat_date BETWEEN '2026-11-01' AND '2026-11-07'), "
            f"c2 AS ({c2_def}) SELECT AVG(ctr) FROM c2"
        )
        with pytest.raises(RecoverableToolError) as exc_na:
            validate_and_rewrite_sql(sql_non_add, ctx)
        assert exc_na.value.code == "NON_ADDITIVE_AGGREGATION"

    # Multi-day SEMI_ADDITIVE propagated through CTE, SELECT *, and grouped SUM(dau)
    for bad_semi_cte in (
        (
            "WITH c AS (SELECT stat_date, active_users FROM fact_ads_daily "
            "WHERE stat_date BETWEEN '2026-11-01' AND '2026-11-07') "
            "SELECT SUM(active_users) FROM c"
        ),
        (
            "WITH c AS (SELECT stat_date, active_users FROM fact_ads_daily "
            "WHERE stat_date BETWEEN '2026-11-01' AND '2026-11-07'), "
            "c2 AS (SELECT * FROM c) SELECT SUM(active_users) FROM c2"
        ),
        (
            "WITH c AS (SELECT stat_date, country_code, SUM(active_users) AS dau "
            "FROM fact_ads_daily WHERE stat_date BETWEEN '2026-11-01' AND '2026-11-07' "
            "GROUP BY stat_date, country_code) SELECT SUM(dau) FROM c"
        ),
        (
            "WITH c AS (SELECT stat_date, COALESCE(active_users, 0) AS au "
            "FROM fact_ads_daily WHERE stat_date BETWEEN '2026-11-01' AND '2026-11-07') "
            "SELECT SUM(au) FROM c"
        ),
    ):
        with pytest.raises(RecoverableToolError) as exc_semi:
            validate_and_rewrite_sql(bad_semi_cte, ctx)
        assert exc_semi.value.code == "SEMI_ADDITIVE_SUM_FORBIDDEN"

    # Legitimate CTE semi-additive exemptions: GROUP BY time col, outer single-day filter,
    # and single-day inner CTE
    for ok_semi_cte in (
        (
            "WITH c AS (SELECT stat_date, active_users FROM fact_ads_daily "
            "WHERE stat_date BETWEEN '2026-11-01' AND '2026-11-07') "
            "SELECT stat_date, SUM(active_users) FROM c GROUP BY stat_date"
        ),
        (
            "WITH c AS (SELECT stat_date, active_users FROM fact_ads_daily "
            "WHERE stat_date BETWEEN '2026-11-01' AND '2026-11-07') "
            "SELECT SUM(active_users) FROM c WHERE stat_date = '2026-11-01'"
        ),
        (
            "WITH c AS (SELECT country_code, active_users FROM fact_ads_daily "
            "WHERE stat_date = '2026-11-01') "
            "SELECT SUM(active_users) FROM c"
        ),
    ):
        assert validate_and_rewrite_sql(ok_semi_cte, ctx).referenced_tables == ("fact_ads_daily",)
