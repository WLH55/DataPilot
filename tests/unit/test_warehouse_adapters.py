"""Offline unit tests for read-only Doris and MySQL warehouse adapters."""

from __future__ import annotations

import json
import traceback
from collections.abc import Callable
from typing import Any

import pymysql
import pytest
from cryptography.fernet import Fernet
from pydantic import ValidationError
from pymysql import err as pymysql_err

from datapilot.core.errors import (
    FailClosedError,
    FailureDisposition,
    RecoverableToolError,
    RetryableTransientError,
)
from datapilot.core.security import CredentialCipher
from datapilot.data.adapters import (
    DorisAdapter,
    MySQLAdapter,
    WarehouseAdapter,
    WarehouseConnectionConfig,
    map_warehouse_error,
)


class _FakeCursor:
    """In-memory DB-API cursor double that tracks executed SQL, fetch limits, and close state."""

    def __init__(
        self,
        *,
        rows: list[Any] | None = None,
        description: tuple[tuple[str, ...], ...] | None = None,
        on_execute: Callable[[str], None] | None = None,
        close_error: Exception | None = None,
    ) -> None:
        self._rows = list(rows or [])
        self.description = description
        self._on_execute = on_execute
        self._close_error = close_error
        self.executed: list[str] = []
        self.fetchmany_sizes: list[int] = []
        self.fetchall_called = False
        self.closed = False

    def execute(self, sql: str) -> int:
        self.executed.append(sql)
        if self._on_execute is not None:
            self._on_execute(sql)
        return len(self._rows)

    def fetchone(self) -> Any:
        return self._rows[0] if self._rows else (1,)

    def fetchmany(self, size: int = 1) -> list[Any]:
        self.fetchmany_sizes.append(size)
        return self._rows[:size]

    def fetchall(self) -> list[Any]:
        self.fetchall_called = True
        raise AssertionError("Adapter must use bounded fetchmany(), never unbounded fetchall().")

    def close(self) -> None:
        self.closed = True
        if self._close_error is not None:
            raise self._close_error


class _FakeConnection:
    """In-memory DB-API connection double recording cursor creation and close guarantees."""

    def __init__(
        self,
        cursor: _FakeCursor | None = None,
        *,
        cursor_error: Exception | None = None,
    ) -> None:
        self._cursor = cursor or _FakeCursor()
        self._cursor_error = cursor_error
        self.closed = False

    def cursor(self) -> _FakeCursor:
        if self._cursor_error is not None:
            raise self._cursor_error
        return self._cursor

    def close(self) -> None:
        self.closed = True


def _make_cipher_and_config(
    *,
    password: str = "SuperSecret_RO#2026!",
    port: int = 9030,
    workload_group: str | None = "datapilot_ro",
    max_partitions: int = 90,
    max_full_scan_rows: int = 500_000,
    forbidden_catalogs: frozenset[str] = frozenset({"mysql_catalog"}),
) -> tuple[CredentialCipher, WarehouseConnectionConfig, str]:
    key = Fernet.generate_key().decode("ascii")
    cipher = CredentialCipher([key])
    encrypted = cipher.encrypt(password)
    config = WarehouseConnectionConfig(
        host="127.0.0.1",
        port=port,
        user="ro_analyst",
        encrypted_password=encrypted,
        database="analytics_dw",
        connect_timeout_sec=5,
        query_timeout_sec=20,
        exec_mem_limit_bytes=1_073_741_824,
        workload_group=workload_group,
        max_partitions=max_partitions,
        max_full_scan_rows=max_full_scan_rows,
        forbidden_catalogs=forbidden_catalogs,
    )
    return cipher, config, password


def test_config_validation_and_secret_redaction() -> None:
    """Config rejects invalid/injectable fields and never leaks plaintext or ciphertext."""
    cipher, config, plaintext = _make_cipher_and_config()
    adapter = DorisAdapter(config, cipher)
    mysql_adapter = MySQLAdapter(config, cipher)

    assert isinstance(adapter, WarehouseAdapter)
    assert isinstance(mysql_adapter, WarehouseAdapter)
    assert adapter.dialect == "doris"
    assert mysql_adapter.dialect == "mysql"

    for rendered in (
        str(config),
        repr(config),
        str(config.model_dump()),
        config.model_dump_json(),
        str(adapter),
        repr(adapter),
        str(mysql_adapter),
        repr(mysql_adapter),
    ):
        assert plaintext not in rendered
        assert config.encrypted_password not in rendered

    assert plaintext not in str(vars(adapter))
    assert plaintext not in str(vars(mysql_adapter))

    with pytest.raises(ValidationError):
        WarehouseConnectionConfig(
            host="127.0.0.1",
            port=9030,
            user="ro",
            encrypted_password=config.encrypted_password,
            database="dw",
            workload_group="ro'; DROP TABLE users; --",
        )
    with pytest.raises(ValidationError):
        WarehouseConnectionConfig(
            host="127.0.0.1",
            port=9030,
            user="ro",
            encrypted_password=config.encrypted_password,
            database="dw",
            forbidden_catalogs=frozenset({"bad-catalog!"}),
        )
    with pytest.raises(ValidationError):
        WarehouseConnectionConfig(
            host="127.0.0.1",
            port=70000,
            user="ro",
            encrypted_password=config.encrypted_password,
            database="dw",
        )


@pytest.mark.asyncio
async def test_corrupt_ciphertext_fails_closed_before_connecting() -> None:
    """Broken ciphertext raises FailClosedError before connect_fn is ever called."""
    cipher, config, _ = _make_cipher_and_config()
    bad_config = config.model_copy(update={"encrypted_password": "corrupted-ciphertext"})
    connect_calls = 0

    def _never_connect(**_kwargs: Any) -> Any:
        nonlocal connect_calls
        connect_calls += 1
        raise AssertionError("connect_fn must not be called when decryption fails")

    adapter = DorisAdapter(bad_config, cipher, connect_fn=_never_connect)
    for coro in (
        adapter.ping(),
        adapter.check_cost("SELECT 1 FROM dws_ads"),
        adapter.execute_query("SELECT 1 FROM dws_ads"),
        adapter.show_create_table("dws_ads"),
    ):
        with pytest.raises(FailClosedError) as exc_info:
            await coro
        assert exc_info.value.code == "CREDENTIAL_DECRYPT_FAILED"
    assert connect_calls == 0


@pytest.mark.asyncio
async def test_connect_failure_scrubs_plaintext_and_ciphertext_from_traceback() -> None:
    """Exceptions during connection scrub plaintext and ciphertext with zero cause leakage."""
    cipher, config, plaintext = _make_cipher_and_config()
    captured_password: list[str] = []

    def _failing_connect(**kwargs: Any) -> Any:
        captured_password.append(kwargs["password"])
        raise pymysql_err.OperationalError(
            1045,
            f"Access denied for user 'ro' using password '{kwargs['password']}' "
            f"(token={config.encrypted_password})",
        )

    adapter = MySQLAdapter(config, cipher, connect_fn=_failing_connect)
    with pytest.raises(FailClosedError) as exc_info:
        await adapter.execute_query("SELECT 1 FROM dim_projects")

    assert captured_password == [plaintext]
    err = exc_info.value
    assert err.code == "WAREHOUSE_ACCESS_DENIED"
    assert err.__cause__ is None
    assert err.__context__ is None
    formatted = "".join(traceback.format_exception(type(err), err, err.__traceback__))
    for blob in (str(err), repr(err), str(err.details), formatted):
        assert plaintext not in blob
        assert config.encrypted_password not in blob


@pytest.mark.asyncio
async def test_doris_session_init_query_execution_and_cleanup() -> None:
    """DorisAdapter sets timeout/memory/workload_group, uses fetchmany(max_rows+1), and closes."""
    cipher, config, plaintext = _make_cipher_and_config(workload_group="bi_ro_group")
    cursor = _FakeCursor(
        rows=[("US", 100.5), ("JP", 42.0)],
        description=(("country",), ("spend_usd",)),
    )
    conn = _FakeConnection(cursor)
    connect_kwargs: dict[str, Any] = {}

    def _connect(**kwargs: Any) -> _FakeConnection:
        connect_kwargs.update(kwargs)
        return conn

    adapter = DorisAdapter(config, cipher, connect_fn=_connect)
    result = await adapter.execute_query(
        "SELECT country, spend_usd FROM dws_ads WHERE dt = '2026-12-01';",
        max_rows=2,
    )

    assert connect_kwargs["password"] == plaintext
    assert connect_kwargs["connect_timeout"] == 5
    assert connect_kwargs["read_timeout"] == 20
    assert connect_kwargs["autocommit"] is True
    assert cursor.executed == [
        "SET query_timeout = 20",
        "SET exec_mem_limit = 1073741824",
        "SET workload_group = 'bi_ro_group'",
        "SELECT country, spend_usd FROM dws_ads WHERE dt = '2026-12-01';",
    ]
    assert cursor.fetchmany_sizes == [3]
    assert not cursor.fetchall_called
    assert cursor.closed and conn.closed
    assert result.columns == ("country", "spend_usd")
    assert result.rows == [
        {"country": "US", "spend_usd": 100.5},
        {"country": "JP", "spend_usd": 42.0},
    ]
    assert result.truncated is False
    assert result.elapsed_ms >= 0.0


@pytest.mark.asyncio
async def test_doris_omits_workload_group_when_unconfigured() -> None:
    """DorisAdapter skips SET workload_group when workload_group is None."""
    cipher, config, _ = _make_cipher_and_config(workload_group=None)
    cursor = _FakeCursor(rows=[{"ok": 1}])
    conn = _FakeConnection(cursor)
    adapter = DorisAdapter(config, cipher, connect_fn=lambda **_kw: conn)

    result = await adapter.execute_query("SELECT 1 AS ok", max_rows=5)
    assert cursor.executed == [
        "SET query_timeout = 20",
        "SET exec_mem_limit = 1073741824",
        "SELECT 1 AS ok",
    ]
    assert result.columns == ("ok",)
    assert result.rows == [{"ok": 1}]
    assert cursor.closed and conn.closed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "blocked_sql",
    [
        "SELECT * FROM mysql_catalog.prod_db.orders",
        "SELECT id FROM mysql_catalog.orders",
        "SELECT id FROM `mysql_catalog`.`prod_db`.`orders`",
        'SELECT id FROM "MYSQL_CATALOG"."orders"',
        "SELECT id FROM mysql_catalog /* bypass */ .orders",
        "SELECT 1--1 FROM mysql_catalog.orders",
        "SELECT `a'b` FROM mysql_catalog.prod_db.orders WHERE x = '1'",
        "SELECT \"x'\" FROM mysql_catalog.prod_db.orders WHERE x = '1'",
        "SWITCH mysql_catalog",
        "USE mysql_catalog",
    ],
)
async def test_doris_blocks_forbidden_catalog_before_connecting(blocked_sql: str) -> None:
    """DorisAdapter blocks blacklisted external catalog access before opening a connection."""
    cipher, config, _ = _make_cipher_and_config()
    connect_calls = 0

    def _connect(**_kwargs: Any) -> Any:
        nonlocal connect_calls
        connect_calls += 1
        return _FakeConnection()

    adapter = DorisAdapter(config, cipher, connect_fn=_connect)
    for coro in (adapter.check_cost(blocked_sql), adapter.execute_query(blocked_sql)):
        with pytest.raises(FailClosedError) as exc_info:
            await coro
        assert exc_info.value.code == "FORBIDDEN_CATALOG_ACCESS"
    assert connect_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "safe_sql",
    [
        "SELECT 'mysql_catalog.orders' AS note FROM dws_ads",
        'SELECT "mysql_catalog.orders" AS note FROM dws_ads',
        "SELECT id FROM dws_ads -- mysql_catalog.orders",
        "SELECT id FROM my_mysql_catalog.orders",
        "SELECT /*+ SET_VAR(query_timeout=10) */ ';' AS sep FROM dws_ads;",
        "(SELECT id FROM dws_ads) UNION ALL (SELECT id FROM dws_ads_v2)",
        "WITH cte AS (SELECT id FROM dws_ads) SELECT id FROM cte",
        "WITH RECURSIVE c(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM c WHERE n < 2) SELECT n FROM c",
    ],
)
async def test_doris_does_not_false_positive_on_safe_catalog_lookalikes(safe_sql: str) -> None:
    """String literals, comments, optimizer hints, and distinct names are not falsely blocked."""
    cipher, config, _ = _make_cipher_and_config()
    cursor = _FakeCursor(rows=[(1,)], description=(("id",),))
    conn = _FakeConnection(cursor)
    adapter = DorisAdapter(config, cipher, connect_fn=lambda **_kw: conn)

    result = await adapter.execute_query(safe_sql, max_rows=10)
    assert len(result.rows) == 1
    assert cursor.closed and conn.closed


@pytest.mark.asyncio
async def test_doris_check_cost_allows_valid_plan_and_blocks_partitions_or_nlj() -> None:
    """Doris check_cost parses partitions=<hit>/<total> and per-block NESTED LOOP JOINs."""
    cipher, config, _ = _make_cipher_and_config(max_partitions=90)

    good_plan = [
        ("PLAN FRAGMENT 0",),
        ("  4:VHASH JOIN(210)",),
        ("  |  equal join conjunct: (a.id = b.id)",),
        ("  |  cardinality=12000",),
        ("  0:VOlapScanNode(102)",),
        ("     partitions=30/365 (p20261101)",),
        ("     cardinality=45000",),
    ]
    good_cursor = _FakeCursor(rows=good_plan)
    good_conn = _FakeConnection(good_cursor)
    doris = DorisAdapter(config, cipher, connect_fn=lambda **_kw: good_conn)
    cost = await doris.check_cost("SELECT a.id FROM t1 a JOIN t2 b ON a.id = b.id")
    assert cost.allowed is True
    assert cost.dialect == "doris"
    assert cost.hit_partitions == 30
    assert cost.total_partitions == 365
    assert cost.estimated_rows == 45_000
    assert good_cursor.closed and good_conn.closed

    too_many_partitions_plan = [
        ("PLAN FRAGMENT 0",),
        ("  0:VOlapScanNode(101)",),
        ("     partitions=50/365",),
        ("  1:VOlapScanNode(102)",),
        ("     partitions=45/365",),
    ]
    part_cursor = _FakeCursor(rows=too_many_partitions_plan)
    part_conn = _FakeConnection(part_cursor)
    doris_part = DorisAdapter(config, cipher, connect_fn=lambda **_kw: part_conn)
    with pytest.raises(RecoverableToolError) as part_exc:
        await doris_part.check_cost("SELECT 1 FROM t1 JOIN t2 ON t1.id = t2.id")
    assert part_exc.value.code == "DORIS_TOO_MANY_PARTITIONS"
    assert part_exc.value.details["hit_partitions"] == 95
    assert part_cursor.closed and part_conn.closed

    nlj_without_conjunct_plan = [
        ("PLAN FRAGMENT 0",),
        ("  6:VHASH JOIN(300)",),
        ("  |  equal join conjuncts: (a.id = b.id)",),
        ("  4:VNESTED LOOP JOIN(210)",),
        ("  |  join op: CROSS JOIN(BROADCAST)[]",),
        ("  |  other join conjuncts: (a.dt > c.dt)",),
        ("  |----2:VEXCHANGE",),
        ("  0:VOlapScanNode(102)",),
        ("     partitions=10/365",),
    ]
    nlj_cursor = _FakeCursor(rows=nlj_without_conjunct_plan)
    nlj_conn = _FakeConnection(nlj_cursor)
    doris_nlj = DorisAdapter(config, cipher, connect_fn=lambda **_kw: nlj_conn)
    with pytest.raises(RecoverableToolError) as nlj_exc:
        await doris_nlj.check_cost("SELECT 1 FROM t1 a CROSS JOIN t2 c")
    assert nlj_exc.value.code == "DORIS_NESTED_LOOP_JOIN"
    assert nlj_cursor.closed and nlj_conn.closed

    nlj_with_equal_conjunct_plan = [
        ("PLAN FRAGMENT 0",),
        ("  4:VNESTED LOOP JOIN(210)",),
        ("  |  equal join conjunct: (a.id = b.id)",),
        ("  0:VOlapScanNode(102)",),
        ("     partitions=5/365",),
    ]
    ok_nlj_cursor = _FakeCursor(rows=nlj_with_equal_conjunct_plan)
    ok_nlj_conn = _FakeConnection(ok_nlj_cursor)
    doris_ok_nlj = DorisAdapter(config, cipher, connect_fn=lambda **_kw: ok_nlj_conn)
    ok_nlj_cost = await doris_ok_nlj.check_cost("SELECT 1 FROM t1 a JOIN t2 b ON a.id = b.id")
    assert ok_nlj_cost.allowed is True
    assert ok_nlj_cursor.closed and ok_nlj_conn.closed

    multiline_empty_conjunct = [
        (
            "PLAN FRAGMENT 0\n"
            "  4:VNESTED LOOP JOIN(210)\n"
            "  |  equal join conjuncts: []\n"
            "  0:VOlapScanNode(102)\n"
            "     partitions=2/365\n",
        )
    ]
    empty_conj_cursor = _FakeCursor(rows=multiline_empty_conjunct)
    empty_conj_conn = _FakeConnection(empty_conj_cursor)
    doris_empty_conj = DorisAdapter(config, cipher, connect_fn=lambda **_kw: empty_conj_conn)
    with pytest.raises(RecoverableToolError) as empty_conj_exc:
        await doris_empty_conj.check_cost("SELECT 1 FROM t1 CROSS JOIN t2")
    assert empty_conj_exc.value.code == "DORIS_NESTED_LOOP_JOIN"
    assert empty_conj_cursor.closed and empty_conj_conn.closed

    dash_child_hash_plan = [
        ("PLAN FRAGMENT 0",),
        ("  6:VNESTED LOOP JOIN(300)",),
        ("  |  join op: CROSS JOIN",),
        ("  ----4:VHASH JOIN(210)",),
        ("  |  equal join conjuncts: (a.id = b.id)",),
        ("  0:VOlapScanNode(102)",),
        ("     partitions=4/365",),
    ]
    dash_cursor = _FakeCursor(rows=dash_child_hash_plan)
    dash_conn = _FakeConnection(dash_cursor)
    doris_dash = DorisAdapter(config, cipher, connect_fn=lambda **_kw: dash_conn)
    with pytest.raises(RecoverableToolError) as dash_exc:
        await doris_dash.check_cost("SELECT 1 FROM t1 CROSS JOIN t2 JOIN t3 ON t2.id = t3.id")
    assert dash_exc.value.code == "DORIS_NESTED_LOOP_JOIN"
    assert dash_cursor.closed and dash_conn.closed


@pytest.mark.asyncio
async def test_mysql_session_init_and_json_explain_cost_checks() -> None:
    """MySQLAdapter sets READ ONLY + max_execution_time and blocks large full table scans."""
    cipher, config, _ = _make_cipher_and_config(port=3306, max_full_scan_rows=500_000)

    small_and_indexed_plan = {
        "query_block": {
            "nested_loop": [
                {
                    "table": {
                        "table_name": "dim_country",
                        "access_type": "ALL",
                        "rows_examined_per_scan": 250,
                    }
                },
                {
                    "table": {
                        "table_name": "fact_orders",
                        "access_type": "ref",
                        "rows_examined_per_scan": 900_000,
                    }
                },
            ]
        }
    }
    ok_cursor = _FakeCursor(rows=[(json.dumps(small_and_indexed_plan),)])
    ok_conn = _FakeConnection(ok_cursor)
    mysql = MySQLAdapter(config, cipher, connect_fn=lambda **_kw: ok_conn)
    cost = await mysql.check_cost("SELECT * FROM fact_orders f JOIN dim_country d ON f.c = d.c")
    assert cost.allowed is True
    assert cost.dialect == "mysql"
    assert cost.estimated_rows == 900_250
    assert ok_cursor.executed == [
        "SET SESSION TRANSACTION READ ONLY",
        "SET SESSION max_execution_time = 20000",
        "EXPLAIN FORMAT=JSON SELECT * FROM fact_orders f JOIN dim_country d ON f.c = d.c",
    ]
    assert ok_cursor.closed and ok_conn.closed

    nested_big_scan_plan = {
        "query_block": {
            "table": {
                "table_name": "<derived2>",
                "access_type": "ALL",
                "rows_examined_per_scan": 100,
                "materialized_from_subquery": {
                    "query_block": {
                        "table": {
                            "table_name": "huge_events",
                            "access_type": "ALL",
                            "rows_examined_per_scan": 750_000,
                        }
                    }
                },
            }
        }
    }
    bad_cursor = _FakeCursor(rows=[(json.dumps(nested_big_scan_plan),)])
    bad_conn = _FakeConnection(bad_cursor)
    mysql_bad = MySQLAdapter(config, cipher, connect_fn=lambda **_kw: bad_conn)
    with pytest.raises(RecoverableToolError) as scan_exc:
        await mysql_bad.check_cost("SELECT * FROM (SELECT id FROM huge_events) t")
    assert scan_exc.value.code == "MYSQL_FULL_TABLE_SCAN"
    assert scan_exc.value.details["violating_tables"] == [
        {"table": "huge_events", "rows_examined_per_scan": 750_000}
    ]
    assert bad_cursor.closed and bad_conn.closed

    for bad_json in ("not-valid-json", "null", "[]"):
        malformed_cursor = _FakeCursor(rows=[(bad_json,)])
        malformed_conn = _FakeConnection(malformed_cursor)
        mysql_malformed = MySQLAdapter(
            config, cipher, connect_fn=lambda _c=malformed_conn, **_kw: _c
        )
        with pytest.raises(RecoverableToolError) as parse_exc:
            await mysql_malformed.check_cost("SELECT 1 FROM dim_country")
        assert parse_exc.value.code == "MYSQL_EXPLAIN_PARSE_ERROR"
        assert malformed_cursor.closed and malformed_conn.closed

    boundary_plan = {
        "query_block": {
            "table": {
                "table_name": "edge_table",
                "access_type": "ALL",
                "rows_examined_per_scan": 500_000,
            }
        }
    }
    boundary_cursor = _FakeCursor(rows=[(json.dumps(boundary_plan),)])
    boundary_conn = _FakeConnection(boundary_cursor)
    mysql_boundary = MySQLAdapter(config, cipher, connect_fn=lambda **_kw: boundary_conn)
    boundary_cost = await mysql_boundary.check_cost("SELECT id FROM edge_table")
    assert boundary_cost.allowed is True
    assert boundary_cursor.closed and boundary_conn.closed


@pytest.mark.asyncio
async def test_resource_cleanup_on_max_rows_timeout_sql_error_and_close_failures() -> None:
    """Cursor and connection always close on max_rows, timeout, SQL error, and cursor errors."""
    cipher, config, _ = _make_cipher_and_config(port=3306)

    overflow_cursor = _FakeCursor(
        rows=[(1,), (2,), (3,), (4,)],
        description=(("id",),),
    )
    overflow_conn = _FakeConnection(overflow_cursor)
    adapter = MySQLAdapter(config, cipher, connect_fn=lambda **_kw: overflow_conn)
    with pytest.raises(RecoverableToolError) as overflow_exc:
        await adapter.execute_query("SELECT id FROM dim_projects", max_rows=3)
    assert overflow_exc.value.code == "MAX_ROWS_EXCEEDED"
    assert overflow_cursor.fetchmany_sizes == [4]
    assert not overflow_cursor.fetchall_called
    assert overflow_cursor.closed and overflow_conn.closed

    def _raise_timeout(sql: str) -> None:
        if sql.startswith("SELECT"):
            raise pymysql_err.OperationalError(
                3024, "Query execution was interrupted, maximum statement execution time exceeded"
            )

    timeout_cursor = _FakeCursor(on_execute=_raise_timeout)
    timeout_conn = _FakeConnection(timeout_cursor)
    timeout_adapter = MySQLAdapter(config, cipher, connect_fn=lambda **_kw: timeout_conn)
    with pytest.raises(RecoverableToolError) as timeout_exc:
        await timeout_adapter.execute_query("SELECT id FROM slow_table")
    assert timeout_exc.value.code == "WAREHOUSE_QUERY_TIMEOUT"
    assert timeout_cursor.closed and timeout_conn.closed

    def _raise_syntax(sql: str) -> None:
        if sql.startswith("SELECT FROM"):
            raise pymysql_err.ProgrammingError(1064, "You have an error in your SQL syntax")

    syntax_cursor = _FakeCursor(on_execute=_raise_syntax)
    syntax_conn = _FakeConnection(syntax_cursor)
    syntax_adapter = MySQLAdapter(config, cipher, connect_fn=lambda **_kw: syntax_conn)
    with pytest.raises(RecoverableToolError) as syntax_exc:
        await syntax_adapter.execute_query("SELECT FROM dim_projects")
    assert syntax_exc.value.code == "WAREHOUSE_QUERY_ERROR"
    assert syntax_cursor.closed and syntax_conn.closed

    broken_cursor = _FakeCursor(close_error=RuntimeError("cursor close failed"))
    broken_cursor_conn = _FakeConnection(broken_cursor)
    broken_adapter = MySQLAdapter(config, cipher, connect_fn=lambda **_kw: broken_cursor_conn)
    with pytest.raises(RuntimeError, match="cursor close failed"):
        await broken_adapter.execute_query("SELECT 1 FROM dim_projects")
    assert broken_cursor.closed and broken_cursor_conn.closed

    cursor_init_conn = _FakeConnection(cursor_error=pymysql_err.InterfaceError(0, "broken socket"))
    cursor_init_adapter = MySQLAdapter(config, cipher, connect_fn=lambda **_kw: cursor_init_conn)
    with pytest.raises(RetryableTransientError):
        await cursor_init_adapter.execute_query("SELECT 1 FROM dim_projects")
    assert cursor_init_conn.closed

    with pytest.raises(ValueError, match="max_rows"):
        await adapter.execute_query("SELECT 1", max_rows=0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "unsafe_sql",
    [
        "DELETE FROM orders WHERE id = 1",
        "/* hint */ DROP TABLE orders",
        "SELECT 1; DROP TABLE orders",
        "SELECT \"x'\" ; DROP TABLE orders; -- '",
        "/*!50000 DROP TABLE orders */",
        "SELECT 1 INTO OUTFILE '/tmp/leak.csv' FROM orders",
        "WITH cte AS (SELECT 1) DELETE FROM orders",
        "WITH cte AS (SELECT 1) UPDATE orders SET x = 1",
        "WITH cte AS (SELECT 1) INSERT INTO orders SELECT * FROM cte",
        "WITH cte AS (DELETE FROM orders RETURNING *) SELECT * FROM cte",
        "WITH c1 AS (WITH c2 AS (SELECT 1) DELETE FROM orders) SELECT * FROM c1",
        "EXPORT TABLE orders TO 's3://bucket/out'",
        "DO SLEEP(10)",
        "PREPARE stmt FROM 'DELETE FROM orders'",
        "ADMIN SET FRONTEND CONFIG ('k'='v')",
    ],
)
async def test_readonly_precheck_blocks_writes_and_multistatement(unsafe_sql: str) -> None:
    """Write verbs, multi-statements, and executable comments fail closed before connecting."""
    cipher, config, _ = _make_cipher_and_config(port=3306)
    connect_calls = 0

    def _connect(**_kwargs: Any) -> Any:
        nonlocal connect_calls
        connect_calls += 1
        return _FakeConnection()

    adapter = MySQLAdapter(config, cipher, connect_fn=_connect)
    with pytest.raises(FailClosedError) as exc_info:
        await adapter.execute_query(unsafe_sql)
    assert exc_info.value.code == "READ_ONLY_VIOLATION"
    assert connect_calls == 0

    with pytest.raises(RecoverableToolError) as empty_exc:
        await adapter.execute_query("   ")
    assert empty_exc.value.code == "EMPTY_SQL"
    assert connect_calls == 0


@pytest.mark.asyncio
async def test_ping_returns_bool_on_health_and_transient_errors() -> None:
    """ping() returns True on healthy DB, False on transient failures, and closes resources."""
    cipher, config, _ = _make_cipher_and_config(port=3306)
    ok_cursor = _FakeCursor(rows=[(1,)])
    ok_conn = _FakeConnection(ok_cursor)
    ok_adapter = MySQLAdapter(config, cipher, connect_fn=lambda **_kw: ok_conn)
    assert await ok_adapter.ping() is True
    assert ok_cursor.closed and ok_conn.closed

    def _conn_refused(**_kwargs: Any) -> Any:
        raise pymysql_err.OperationalError(2003, "Can't connect to MySQL server")

    down_adapter = MySQLAdapter(config, cipher, connect_fn=_conn_refused)
    assert await down_adapter.ping() is False


def test_map_warehouse_error_tiers_and_secret_scrubbing() -> None:
    """Error mapper accurately routes transient, recoverable, and fail-closed exceptions."""
    transient_cases: list[BaseException] = [
        pymysql_err.OperationalError(2003, "Can't connect to MySQL server on 'db' (timed out)"),
        pymysql_err.OperationalError(2006, "MySQL server has gone away"),
        pymysql_err.OperationalError(2013, "Lost connection to MySQL server during query"),
        pymysql_err.OperationalError(1205, "Lock wait timeout exceeded"),
        pymysql_err.OperationalError(1040, "Too many connections"),
        pymysql_err.InterfaceError(0, ""),
        ConnectionResetError("connection reset by peer"),
    ]
    for exc in transient_cases:
        mapped = map_warehouse_error(exc, dialect="mysql")
        assert isinstance(mapped, RetryableTransientError)
        assert mapped.disposition is FailureDisposition.RETRYABLE_TRANSIENT

    recoverable_cases: list[BaseException] = [
        pymysql_err.OperationalError(3024, "maximum statement execution time exceeded"),
        pymysql_err.OperationalError(
            2013, "Lost connection to MySQL server during query (timed out)"
        ),
        pymysql_err.OperationalError(1105, "errCode = 2, detailMessage = Query timeout"),
        pymysql_err.OperationalError(1105, "Memory limit exceeded: 2147483648"),
        pymysql_err.ProgrammingError(1064, "You have an error in your SQL syntax"),
        TimeoutError("read timed out"),
    ]
    for exc in recoverable_cases:
        mapped = map_warehouse_error(exc, dialect="doris")
        assert isinstance(mapped, RecoverableToolError)
        assert mapped.disposition is FailureDisposition.RECOVERABLE_TOOL

    pymysql_read_timeout = map_warehouse_error(
        pymysql_err.OperationalError(
            2013, "Lost connection to MySQL server during query (timed out)"
        ),
        dialect="mysql",
    )
    assert isinstance(pymysql_read_timeout, RecoverableToolError)
    assert pymysql_read_timeout.code == "WAREHOUSE_QUERY_TIMEOUT"

    fail_closed_cases: list[BaseException] = [
        pymysql_err.OperationalError(1792, "Cannot execute statement in a READ ONLY transaction"),
        pymysql_err.OperationalError(1290, "The MySQL server is running with --read-only"),
        pymysql_err.ProgrammingError(1142, "INSERT command denied to user 'ro'"),
        pymysql_err.OperationalError(1045, "Access denied for user 'ro' using 'TopSecretPW'"),
    ]
    for exc in fail_closed_cases:
        mapped = map_warehouse_error(exc, dialect="mysql", secrets=("TopSecretPW",))
        assert isinstance(mapped, FailClosedError)
        assert mapped.disposition is FailureDisposition.FAIL_CLOSED
        assert "TopSecretPW" not in str(mapped)

    assert isinstance(pymysql.connect, object)


@pytest.mark.asyncio
async def test_show_create_table_valid_identifiers_and_mapping_extraction() -> None:
    """show_create_table quotes validated table / db.table on read-only sessions and closes."""
    cipher, doris_cfg, _ = _make_cipher_and_config(workload_group="bi_ro_group")
    doris_ddl = "CREATE TABLE `dws_ads` (`dt` DATE) UNIQUE KEY(`dt`) PARTITION BY RANGE(`dt`) ()"
    doris_cursor = _FakeCursor(rows=[("dws_ads", doris_ddl)])
    doris_conn = _FakeConnection(doris_cursor)
    doris = DorisAdapter(doris_cfg, cipher, connect_fn=lambda **_kw: doris_conn)

    got_doris = await doris.show_create_table("dws_ads")
    assert got_doris == doris_ddl
    assert doris_cursor.executed == [
        "SET query_timeout = 20",
        "SET exec_mem_limit = 1073741824",
        "SET workload_group = 'bi_ro_group'",
        "SHOW CREATE TABLE `dws_ads`",
    ]
    assert doris_cursor.fetchmany_sizes == [2]
    assert not doris_cursor.fetchall_called
    assert doris_cursor.closed and doris_conn.closed

    mysql_cipher, mysql_cfg, _ = _make_cipher_and_config(port=3306)
    mysql_ddl = "CREATE TABLE `projects` (`id` BIGINT NOT NULL, PRIMARY KEY (`id`)) ENGINE=InnoDB"
    mysql_cursor = _FakeCursor(rows=[{"Table": "projects", "Create Table": mysql_ddl}])
    mysql_conn = _FakeConnection(mysql_cursor)
    mysql = MySQLAdapter(mysql_cfg, mysql_cipher, connect_fn=lambda **_kw: mysql_conn)

    got_mysql = await mysql.show_create_table("analytics_dw.projects")
    assert got_mysql == mysql_ddl
    assert mysql_cursor.executed == [
        "SET SESSION TRANSACTION READ ONLY",
        "SET SESSION max_execution_time = 20000",
        "SHOW CREATE TABLE `analytics_dw`.`projects`",
    ]
    assert mysql_cursor.fetchmany_sizes == [2]
    assert mysql_cursor.closed and mysql_conn.closed

    # execute_query must remain strictly SELECT/WITH-only even though show_create_table exists.
    with pytest.raises(FailClosedError) as exec_err:
        await mysql.execute_query("SHOW CREATE TABLE `projects`")
    assert exec_err.value.code == "READ_ONLY_VIOLATION"

    empty_cursor = _FakeCursor(rows=[])
    empty_conn = _FakeConnection(empty_cursor)
    empty_adapter = MySQLAdapter(mysql_cfg, mysql_cipher, connect_fn=lambda **_kw: empty_conn)
    with pytest.raises(RecoverableToolError) as empty_err:
        await empty_adapter.show_create_table("projects")
    assert empty_err.value.code == "SHOW_CREATE_TABLE_EMPTY"
    assert empty_cursor.closed and empty_conn.closed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_fqn",
    [
        "",
        "   ",
        "orders; DROP TABLE users",
        "orders -- comment",
        "`orders`",
        "db.table.extra",
        "123_orders",
        ".orders",
        "db.",
        "orders\n",
        "orders\n; SELECT 1",
        "orders WHERE 1=1",
    ],
)
async def test_show_create_table_blocks_injected_and_malformed_identifiers(bad_fqn: str) -> None:
    """Malformed or injected table_fqn fails closed before opening any warehouse connection."""
    cipher, config, _ = _make_cipher_and_config()
    connect_calls = 0

    def _connect(**_kwargs: Any) -> Any:
        nonlocal connect_calls
        connect_calls += 1
        return _FakeConnection()

    adapter = DorisAdapter(config, cipher, connect_fn=_connect)
    with pytest.raises(FailClosedError) as exc_info:
        await adapter.show_create_table(bad_fqn)
    assert exc_info.value.code == "INVALID_TABLE_IDENTIFIER"
    assert connect_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "forbidden_fqn",
    [
        "mysql_catalog.orders",
        "MYSQL_CATALOG.orders",
        "mysql_catalog.prod_db.orders",
    ],
)
async def test_show_create_table_blocks_forbidden_catalog_before_connecting(
    forbidden_fqn: str,
) -> None:
    """Forbidden catalog qualifiers in show_create_table raise FORBIDDEN_CATALOG_ACCESS."""
    cipher, config, _ = _make_cipher_and_config()
    connect_calls = 0

    def _connect(**_kwargs: Any) -> Any:
        nonlocal connect_calls
        connect_calls += 1
        return _FakeConnection()

    adapter = DorisAdapter(config, cipher, connect_fn=_connect)
    with pytest.raises(FailClosedError) as exc_info:
        await adapter.show_create_table(forbidden_fqn)
    assert exc_info.value.code == "FORBIDDEN_CATALOG_ACCESS"
    assert connect_calls == 0
