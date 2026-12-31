"""Offline unit tests for DorisAdapter, MySQLAdapter, and DDL/safety helpers."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from typing import Any

import pytest

from datapilot.data.adapters import (
    DatasourceConnectionConfig,
    DatasourceOptions,
    DorisAdapter,
    MySQLAdapter,
    create_warehouse_adapter,
    escape_like_prefix,
    parse_doris_create_table,
    parse_mysql_partition_column,
    validate_readonly_view_sql,
    validate_table_filter,
)


class _FakeCursor:
    def __init__(self, handler: Any, log: list[tuple[str, Any]]) -> None:
        self._handler = handler
        self._log = log
        self._rows: list[dict[str, Any]] = []

    def __enter__(self) -> _FakeCursor:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def execute(self, sql: str, params: Any = None) -> None:
        self._log.append((sql, params))
        self._rows = list(self._handler(sql, params))

    def fetchall(self) -> list[dict[str, Any]]:
        return list(self._rows)

    def fetchone(self) -> dict[str, Any] | None:
        return self._rows[0] if self._rows else None

    def fetchmany(self, size: int = 1) -> list[dict[str, Any]]:
        return list(self._rows[:size])


class _FakeConnection:
    def __init__(self, handler: Any, log: list[tuple[str, Any]]) -> None:
        self._handler = handler
        self._log = log
        self.closed = False

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self._handler, self._log)

    def close(self) -> None:
        self.closed = True


def test_options_validation_and_password_redaction() -> None:
    opts = DatasourceOptions(query_timeout_sec=45, workload_group="bi_agent")
    cfg = DatasourceConnectionConfig(
        engine="doris",
        host="127.0.0.1",
        port=19030,
        database_name="tianji_bi",
        username="dp_ro",
        password="super-secret-password",
        options=opts,
    )
    assert "super-secret-password" not in repr(cfg)

    with pytest.raises(ValueError, match="workload_group"):
        DatasourceOptions(workload_group="bad; DROP TABLE x")

    assert escape_like_prefix(r"ads_100%\x") == r"ads\_100\%\\x"
    with pytest.raises(ValueError, match="all_tables"):
        validate_table_filter()


def test_parse_doris_create_table_variants() -> None:
    unique_ddl = """
    CREATE TABLE `ads_daily` (
      `stat_date` date NOT NULL COMMENT "统计日期",
      `project_id` bigint NOT NULL,
      `tag_ids` array<bigint> NOT NULL,
      `cost_micros` bigint NOT NULL
    ) ENGINE=OLAP
    UNIQUE KEY(`stat_date`, `project_id`)
    PARTITION BY RANGE(`stat_date`) (
      PARTITION p202612 VALUES [("2026-12-01"), ("2027-01-01"))
    )
    DISTRIBUTED BY HASH(`project_id`) BUCKETS 4
    """
    parsed = parse_doris_create_table(unique_ddl)
    assert parsed.key_model == "UNIQUE_KEY"
    assert parsed.key_columns == ("stat_date", "project_id")
    assert parsed.partition_column == "stat_date"
    assert parsed.special_column_types["tag_ids"] == ("array", "array<bigint>")

    agg_ddl = """
    CREATE TABLE `user_uv_daily` (
      `dt` date NOT NULL,
      `country` varchar(16) NOT NULL,
      `uv_bitmap` bitmap BITMAP_UNION NULL,
      `uv_hll` hll HLL_UNION NULL
    ) ENGINE=OLAP
    AGGREGATE KEY(`dt`, `country`)
    AUTO PARTITION BY RANGE (date_trunc(`dt`, 'day')) ()
    DISTRIBUTED BY HASH(`country`) BUCKETS 2
    """
    parsed_agg = parse_doris_create_table(agg_ddl)
    assert parsed_agg.key_model == "AGGREGATE_KEY"
    assert parsed_agg.key_columns == ("dt", "country")
    assert parsed_agg.partition_column == "dt"
    assert parsed_agg.special_column_types["uv_bitmap"] == ("bitmap", "bitmap")
    assert parsed_agg.special_column_types["uv_hll"] == ("hll", "hll")

    dup_ddl = """
    CREATE TABLE `mv_mat` (
      `stat_date` date NOT NULL,
      `material_id` char(32) NOT NULL
    ) ENGINE=OLAP
    DUPLICATE KEY(`stat_date`, `material_id`)
    DISTRIBUTED BY HASH(`material_id`) BUCKETS 1
    """
    parsed_dup = parse_doris_create_table(dup_ddl)
    assert parsed_dup.key_model == "DUPLICATE_KEY"
    assert parsed_dup.key_columns == ("stat_date", "material_id")
    assert parsed_dup.partition_column is None

    # Verify column comments containing KEY/PARTITION phrases do not cause false DDL matches.
    comment_trap_ddl = """
    CREATE TABLE `note_tbl` (
      `id` bigint NOT NULL COMMENT "not a UNIQUE KEY(`fake`) or PARTITION BY RANGE(`fake`)"
    ) ENGINE=OLAP
    DUPLICATE KEY(`id`)
    DISTRIBUTED BY HASH(`id`) BUCKETS 1
    """
    parsed_trap = parse_doris_create_table(comment_trap_ddl)
    assert parsed_trap.key_model == "DUPLICATE_KEY"
    assert parsed_trap.key_columns == ("id",)
    assert parsed_trap.partition_column is None


async def test_doris_adapter_session_guards_introspection_and_catalog_block() -> None:
    executed: list[tuple[str, Any]] = []
    connections: list[_FakeConnection] = []

    def handler(sql: str, params: Any) -> Sequence[dict[str, Any]]:
        if "FROM information_schema.tables" in sql:
            # Include a decoy 'adsX_temp' to verify Python prefix check blocks wildcard leak.
            return [
                {
                    "TABLE_NAME": "ads_daily",
                    "TABLE_TYPE": "BASE TABLE",
                    "TABLE_COMMENT": "广告日表",
                },
                {
                    "TABLE_NAME": "adsX_temp",
                    "TABLE_TYPE": "BASE TABLE",
                    "TABLE_COMMENT": "误匹配表",
                },
                {
                    "TABLE_NAME": "ads_v_summary",
                    "TABLE_TYPE": "VIEW",
                    "TABLE_COMMENT": "逻辑汇总视图",
                },
            ]
        if "FROM information_schema.columns" in sql:
            return [
                {
                    "TABLE_NAME": "ads_daily",
                    "COLUMN_NAME": "stat_date",
                    "DATA_TYPE": "date",
                    "COLUMN_TYPE": "date",
                    "IS_NULLABLE": "NO",
                    "COLUMN_KEY": "UNI",
                    "COLUMN_COMMENT": "统计日期",
                },
                {
                    "TABLE_NAME": "ads_daily",
                    "COLUMN_NAME": "project_id",
                    "DATA_TYPE": "bigint",
                    "COLUMN_TYPE": "bigint(20)",
                    "IS_NULLABLE": "NO",
                    "COLUMN_KEY": "UNI",
                    "COLUMN_COMMENT": "项目ID",
                },
                {
                    "TABLE_NAME": "ads_daily",
                    "COLUMN_NAME": "uv_bitmap",
                    "DATA_TYPE": "varchar",
                    "COLUMN_TYPE": "varchar",
                    "IS_NULLABLE": "YES",
                    "COLUMN_KEY": "",
                    "COLUMN_COMMENT": "去重位图",
                },
                {
                    "TABLE_NAME": "ads_v_summary",
                    "COLUMN_NAME": "stat_date",
                    "DATA_TYPE": "date",
                    "COLUMN_TYPE": "date",
                    "IS_NULLABLE": "NO",
                    "COLUMN_KEY": "",
                    "COLUMN_COMMENT": "日期",
                },
            ]
        if sql.startswith("SHOW CREATE TABLE"):
            return [
                {
                    "Table": "ads_daily",
                    "Create Table": (
                        "CREATE TABLE `ads_daily` (\n"
                        "  `stat_date` date NOT NULL,\n"
                        "  `project_id` bigint NOT NULL,\n"
                        "  `uv_bitmap` bitmap NULL\n"
                        ") ENGINE=OLAP\n"
                        "UNIQUE KEY(`stat_date`, `project_id`)\n"
                        "PARTITION BY RANGE(`stat_date`) ()\n"
                    ),
                }
            ]
        if sql.startswith("SELECT MAX("):
            return [{"max_val": date(2026, 12, 26)}]
        return []

    def fake_connect(**kwargs: Any) -> _FakeConnection:
        conn = _FakeConnection(handler, executed)
        connections.append(conn)
        return conn

    cfg = DatasourceConnectionConfig(
        engine="doris",
        host="127.0.0.1",
        port=19030,
        database_name="tianji_bi",
        username="dp_ro",
        password="",
        options=DatasourceOptions(
            query_timeout_sec=25, exec_mem_limit=1_073_741_824, workload_group="bi_agent"
        ),
    )
    adapter = create_warehouse_adapter(cfg, connect_fn=fake_connect)
    assert isinstance(adapter, DorisAdapter)

    schemas = await adapter.inspect_tables(prefixes=["ads_"])
    assert [s.table_name for s in schemas] == ["ads_daily", "ads_v_summary"]
    daily, view = schemas
    assert daily.key_model == "UNIQUE_KEY"
    assert daily.key_columns == ("stat_date", "project_id")
    assert daily.partition_column == "stat_date"
    assert daily.columns[2].data_type == "bitmap"
    assert view.key_model == "NONE"
    assert view.partition_column is None
    assert all(c.closed for c in connections)

    # Verify session guardrails executed first and LIKE escaped underscore.
    assert executed[0] == ("SWITCH internal", None)
    assert executed[1] == ("SET query_timeout = 25", None)
    assert executed[2] == ("SET exec_mem_limit = 1073741824", None)
    assert executed[3] == ("SET workload_group = %s", ("bi_agent",))
    table_query_sql, table_query_params = executed[4]
    assert "ESCAPE '\\\\'" in table_query_sql
    assert r"ads\_%" in table_query_params

    # Watermark on physical table & logical view.
    wm = await adapter.probe_max_value(partition_column="stat_date", table_name="ads_daily")
    assert wm == date(2026, 12, 26)
    wm_view = await adapter.probe_max_value(
        partition_column="stat_date",
        view_sql="SELECT stat_date FROM tianji_bi.ads_daily;",
    )
    assert wm_view == date(2026, 12, 26)

    # Federated external catalogs must be blocked Fail-Closed without opening a connection.
    conn_before = len(connections)
    with pytest.raises(ValueError, match="internal"):
        await adapter.inspect_tables(prefixes=["ads_"], catalog="mysql_catalog")
    with pytest.raises(ValueError, match="联邦"):
        await adapter.inspect_tables(database="mysql_catalog.orders", prefixes=["ord_"])
    with pytest.raises(ValueError, match="外部联邦"):
        await adapter.probe_max_value(
            partition_column="stat_date",
            view_sql="SELECT stat_date FROM mysql_catalog.orders.t",
        )
    assert len(connections) == conn_before


async def test_mysql_adapter_readonly_pk_and_partition_introspection() -> None:
    executed: list[tuple[str, Any]] = []

    def handler(sql: str, params: Any) -> Sequence[dict[str, Any]]:
        if "FROM information_schema.tables" in sql:
            return [
                {
                    "TABLE_NAME": "billing_daily",
                    "TABLE_TYPE": "BASE TABLE",
                    "TABLE_COMMENT": "结算日表",
                }
            ]
        if "FROM information_schema.columns" in sql:
            return [
                {
                    "TABLE_NAME": "billing_daily",
                    "COLUMN_NAME": "stat_date",
                    "DATA_TYPE": "date",
                    "COLUMN_TYPE": "date",
                    "IS_NULLABLE": "NO",
                    "COLUMN_KEY": "PRI",
                    "COLUMN_COMMENT": "结算日",
                },
                {
                    "TABLE_NAME": "billing_daily",
                    "COLUMN_NAME": "account_id",
                    "DATA_TYPE": "bigint",
                    "COLUMN_TYPE": "bigint",
                    "IS_NULLABLE": "NO",
                    "COLUMN_KEY": "PRI",
                    "COLUMN_COMMENT": "账户ID",
                },
            ]
        if "FROM information_schema.key_column_usage" in sql:
            return [
                {"TABLE_NAME": "billing_daily", "COLUMN_NAME": "stat_date"},
                {"TABLE_NAME": "billing_daily", "COLUMN_NAME": "account_id"},
            ]
        if "FROM information_schema.partitions" in sql:
            return [{"TABLE_NAME": "billing_daily", "PARTITION_EXPRESSION": "TO_DAYS(`stat_date`)"}]
        return []

    cfg = DatasourceConnectionConfig(
        engine="mysql",
        host="10.0.15.20",
        port=3306,
        database_name="billing_db",
        username="dp_ro",
        password="secret",
        options=DatasourceOptions(),
    )
    adapter = create_warehouse_adapter(
        cfg, connect_fn=lambda **kw: _FakeConnection(handler, executed)
    )
    assert isinstance(adapter, MySQLAdapter)
    assert adapter.effective_query_timeout_sec == 15

    schemas = await adapter.inspect_tables(tables=["billing_daily"])
    assert len(schemas) == 1
    tbl = schemas[0]
    assert tbl.key_model == "PRIMARY_KEY"
    assert tbl.key_columns == ("stat_date", "account_id")
    assert tbl.partition_column == "stat_date"
    assert executed[0] == ("SET SESSION TRANSACTION READ ONLY", None)
    assert executed[1] == ("SET SESSION max_execution_time = 15000", None)

    assert parse_mysql_partition_column("`stat_date`") == "stat_date"
    assert parse_mysql_partition_column("TO_DAYS(`dt`)") == "dt"
    assert parse_mysql_partition_column("`a`, `b`") is None

    with pytest.raises(ValueError, match="Catalog"):
        await adapter.inspect_tables(tables=["billing_daily"], catalog="other")


def test_validate_readonly_view_sql_rejects_unsafe_queries() -> None:
    regenerated = validate_readonly_view_sql(
        "SELECT dt /* normal comment */ FROM db.t;", forbid_external_catalog=True
    )
    assert "normal comment" not in regenerated
    assert "SELECT" in regenerated.upper()

    for bad in (
        "DELETE FROM db.t",
        "SELECT 1; DROP TABLE db.t",
        "SELECT SLEEP(5) FROM db.t",
        "SELECT * FROM mysql_catalog.db.t",
        "SELECT dt FROM db.t /*!50000 UNION SELECT dt FROM mysql_catalog.db.secret */",
        "SELECT /*!50000 SLEEP(10), */ dt FROM db.t",
        "SELECT dt FROM db.t /*+ SET_VAR(query_timeout=999999) */",
        "# '\nSELECT /*!50000 SLEEP(5), */ 1 FROM db.t",
        "SELECT `a\\` /*!50000 , SLEEP(5) */ FROM db.t",
        "SELECT 1--1 /*!50000 + SLEEP(5) */ FROM db.t",
        "SELECT IS_FREE_LOCK('x') FROM db.t",
        "SELECT dt FROM db.t WHERE dt = ?",
        "WITH RECURSIVE cte AS (SELECT 1 UNION ALL SELECT 1 FROM cte) SELECT * FROM cte",
    ):
        with pytest.raises(ValueError):
            validate_readonly_view_sql(bad, forbid_external_catalog=True)

    # Adapter constructor must validate default database_name eagerly against federated catalogs.
    with pytest.raises(ValueError, match="联邦"):
        create_warehouse_adapter(
            DatasourceConnectionConfig(
                engine="doris",
                host="127.0.0.1",
                port=19030,
                database_name="mysql_catalog.secret_db",
                username="dp_ro",
                password="",
            )
        )


async def test_fetch_rows_security_placeholders_and_truncation() -> None:
    executed: list[tuple[str, Any]] = []
    connections: list[_FakeConnection] = []

    def handler(sql: str, params: Any) -> Sequence[dict[str, Any]]:
        return [{"idx": i, "tag": "ok"} for i in range(15)]

    def fake_connect(**kwargs: Any) -> _FakeConnection:
        conn = _FakeConnection(handler, executed)
        connections.append(conn)
        return conn

    cfg = DatasourceConnectionConfig(
        engine="doris",
        host="127.0.0.1",
        port=19030,
        database_name="tianji_bi",
        username="dp_ro",
        password="",
    )
    adapter = create_warehouse_adapter(cfg, connect_fn=fake_connect)

    # Comment stripped, %s converted & literal % inside LIKE escaped to %%, truncated to max_rows=3.
    rows = await adapter.fetch_rows(
        "SELECT idx /* note */ FROM tianji_bi.ads_daily WHERE stat_date = %s AND tag LIKE '%vip%'",
        params=("2026-12-26",),
        max_rows=3,
    )
    assert len(rows) == 3
    assert rows[0]["idx"] == 0
    query_sql, query_params = executed[-1]
    assert "note" not in query_sql
    assert "%%vip%%" in query_sql
    assert "%s" in query_sql
    assert query_params == ("2026-12-26",)

    # '?' placeholder also works and strips comments cleanly.
    rows_q = await adapter.fetch_rows(
        "SELECT idx FROM tianji_bi.ads_daily WHERE stat_date = ?",
        params=["2026-12-26"],
        max_rows=2,
    )
    assert len(rows_q) == 2
    assert executed[-1][1] == ("2026-12-26",)

    # Non-default database override must issue USE after SWITCH internal on Doris.
    rows_other_db = await adapter.fetch_rows(
        "SELECT idx FROM other_db.ads_daily WHERE stat_date = %s",
        params=("2026-12-26",),
        max_rows=1,
        database="other_db",
    )
    assert len(rows_other_db) == 1
    assert ("USE `other_db`", None) in executed

    # Security and parameter-validation rejections happen Fail-Closed without opening connections.
    conn_before = len(connections)
    for bad_sql, bad_params in (
        ("DELETE FROM tianji_bi.ads_daily", None),
        ("SELECT 1 /*!50000 UNION SELECT 2 */", None),
        ("SELECT /*+ SET_VAR(query_timeout=999) */ 1", None),
        ("SELECT * FROM mysql_catalog.orders.t", None),
        ("SELECT * FROM tianji_bi.ads_daily WHERE stat_date = ?", None),
        ("SELECT * FROM tianji_bi.ads_daily WHERE stat_date = %s", ("2026-12-26", "extra")),
    ):
        with pytest.raises(ValueError):
            await adapter.fetch_rows(bad_sql, params=bad_params)
    with pytest.raises(ValueError, match="max_rows"):
        await adapter.fetch_rows("SELECT 1", max_rows=0)
    with pytest.raises(ValueError, match="max_rows"):
        await adapter.fetch_rows("SELECT 1", max_rows=100_002)
    with pytest.raises(TypeError, match="序列"):
        await adapter.fetch_rows("SELECT 1 WHERE a = %s", params="2026-12-26")
    with pytest.raises(ValueError, match="internal"):
        await adapter.fetch_rows("SELECT 1", catalog="mysql_catalog")
    assert len(connections) == conn_before

    # Spec B: max_rows=10_001 (10_000 + 1 probe row) is accepted cleanly.
    rows_large_cap = await adapter.fetch_rows(
        "SELECT stat_date FROM tianji_bi.ads_daily",
        max_rows=10_001,
    )
    assert len(rows_large_cap) == 15


async def test_fetch_table_column_signatures_batch_and_missing_tables() -> None:
    executed: list[tuple[str, Any]] = []
    connections: list[_FakeConnection] = []

    def handler(sql: str, params: Any) -> Sequence[dict[str, Any]]:
        if "FROM information_schema.columns" in sql:
            return [
                {
                    "TABLE_NAME": "ads_daily",
                    "COLUMN_NAME": "stat_date",
                    "DATA_TYPE": "DATE",
                    "COLUMN_TYPE": "date",
                },
                {
                    "TABLE_NAME": "ads_daily",
                    "COLUMN_NAME": "clicks",
                    "DATA_TYPE": "BIGINT",
                    "COLUMN_TYPE": "bigint(20)",
                },
            ]
        return []

    def fake_connect(**kwargs: Any) -> _FakeConnection:
        conn = _FakeConnection(handler, executed)
        connections.append(conn)
        return conn

    cfg = DatasourceConnectionConfig(
        engine="mysql",
        host="10.0.15.20",
        port=3306,
        database_name="billing_db",
        username="dp_ro",
        password="",
    )
    adapter = create_warehouse_adapter(cfg, connect_fn=fake_connect)

    # Empty list validates catalog/db Fail-Closed and skips DB connection.
    assert await adapter.fetch_table_column_signatures(table_names=[]) == {}
    assert len(connections) == 0
    with pytest.raises(ValueError, match="Catalog"):
        await adapter.fetch_table_column_signatures(table_names=[], catalog="ext")

    sigs = await adapter.fetch_table_column_signatures(
        table_names=["ads_daily", "deleted_tbl", "ads_daily"]
    )
    assert sigs == {
        "ads_daily": (
            ("stat_date", "date", "date"),
            ("clicks", "bigint", "bigint(20)"),
        )
    }
    assert "deleted_tbl" not in sigs
    assert len(connections) == 1
    assert executed[0] == ("SET SESSION TRANSACTION READ ONLY", None)
    assert executed[2][1] == ["billing_db", "ads_daily", "deleted_tbl"]
