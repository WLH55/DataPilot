"""Read-only MySQL adapter enforcing read-only transactions and timeouts."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

from datapilot.data.adapters.base import (
    CostCheckConfig,
    CostCheckResult,
    KeyModel,
    PhysicalColumnInfo,
    PhysicalTableSchema,
    WarehouseAdapter,
    _row_value,
    validate_sql_identifier,
)

_MYSQL_PARTITION_COL_RE = re.compile(
    r"^\s*(?:[A-Za-z_][A-Za-z0-9_]*\s*\(\s*)?`?([A-Za-z_][A-Za-z0-9_]*)`?\s*\)?\s*$"
)


def parse_mysql_partition_column(expression: str | None) -> str | None:
    """Extract a single partition column name from MySQL PARTITION_EXPRESSION."""
    if not expression:
        return None
    cleaned = expression.strip()
    if "," in cleaned:
        return None
    match = _MYSQL_PARTITION_COL_RE.match(cleaned)
    return match.group(1) if match else None


def _collect_mysql_table_nodes(node: Any, out: list[Mapping[str, Any]]) -> None:
    if isinstance(node, Mapping):
        tbl = node.get("table")
        if isinstance(tbl, Mapping):
            out.append(tbl)
        for val in node.values():
            _collect_mysql_table_nodes(val, out)
    elif isinstance(node, list):
        for item in node:
            _collect_mysql_table_nodes(item, out)


def evaluate_mysql_explain_json(
    plan_json: str | Mapping[str, Any],
    *,
    config: CostCheckConfig | None = None,
) -> CostCheckResult:
    """Evaluate MySQL EXPLAIN FORMAT=JSON output and reject large full table scans."""
    cfg = config or CostCheckConfig()
    if isinstance(plan_json, str):
        raw_text = plan_json
        try:
            parsed: Any = json.loads(plan_json)
        except json.JSONDecodeError as exc:
            return CostCheckResult(
                passed=False,
                reason=f"无法解析 MySQL EXPLAIN JSON 执行计划: {exc}",
                raw_plan=raw_text,
            )
    else:
        parsed = plan_json
        raw_text = json.dumps(plan_json, ensure_ascii=False)

    table_nodes: list[Mapping[str, Any]] = []
    _collect_mysql_table_nodes(parsed, table_nodes)

    max_rows_est: int | None = None
    for tbl in table_nodes:
        access_type = str(tbl.get("access_type") or "").strip().upper()
        raw_rows = tbl.get("rows_examined_per_scan")
        if raw_rows is None:
            raw_rows = tbl.get("rows_produced_per_join")
        rows_est: int | None = None
        if raw_rows is not None:
            try:
                rows_est = int(float(raw_rows))
            except (TypeError, ValueError):
                rows_est = None
        if rows_est is not None:
            max_rows_est = rows_est if max_rows_est is None else max(max_rows_est, rows_est)
        if (
            access_type == "ALL"
            and rows_est is not None
            and rows_est > cfg.max_mysql_full_scan_rows
        ):
            tbl_name = str(tbl.get("table_name") or "<unknown>")
            return CostCheckResult(
                passed=False,
                reason=(
                    f"MySQL EXPLAIN 检测到表 '{tbl_name}' 大表全表扫描（access_type=ALL, "
                    f"预估扫描 {rows_est} 行 > 上限 {cfg.max_mysql_full_scan_rows} 行），"
                    "请补充索引/分区过滤条件"
                ),
                scanned_rows_estimate=rows_est,
                raw_plan=raw_text,
            )

    return CostCheckResult(
        passed=True,
        scanned_rows_estimate=max_rows_est,
        raw_plan=raw_text,
    )


class MySQLAdapter(WarehouseAdapter):
    """Read-only MySQL adapter enforcing session read-only mode and timeout limits."""

    engine_type = "mysql"
    default_query_timeout_sec = 15

    def _validate_catalog_and_db(self, database: str | None, catalog: str | None) -> str:
        if catalog is not None and catalog.strip() != "":
            raise ValueError(f"MySQL 不支持外部 Catalog: {catalog}")
        target = self._config.database_name if database is None else database
        if "." in target:
            raise ValueError(f"MySQL database_name 不允许包含点号: {target}")
        return validate_sql_identifier(target, "database_name")

    def _configure_session(self, conn: Any, *, database: str | None = None) -> None:
        timeout_ms = int(self.effective_query_timeout_sec * 1000)
        with conn.cursor() as cursor:
            cursor.execute("SET SESSION TRANSACTION READ ONLY")
            cursor.execute(f"SET SESSION max_execution_time = {timeout_ms}")

    def _inspect_tables_sync(
        self,
        database: str,
        tables: tuple[str, ...],
        prefixes: tuple[str, ...],
        all_tables: bool,
    ) -> list[PhysicalTableSchema]:
        conn = self._open_connection()
        try:
            with conn.cursor() as cursor:
                matched_tables, cols_by_table = self._fetch_tables_and_columns(
                    cursor, database, tables, prefixes, all_tables
                )
                if not matched_tables:
                    return []

                table_names = [item[0] for item in matched_tables]
                placeholders = ", ".join("%s" for _ in table_names)

                pk_sql = (
                    "SELECT TABLE_NAME, COLUMN_NAME "
                    "FROM information_schema.key_column_usage "
                    f"WHERE TABLE_SCHEMA = %s AND CONSTRAINT_NAME = 'PRIMARY' "
                    f"AND TABLE_NAME IN ({placeholders}) "
                    "ORDER BY TABLE_NAME, ORDINAL_POSITION"
                )
                cursor.execute(pk_sql, [database, *table_names])
                pks_by_table: dict[str, list[str]] = {name: [] for name in table_names}
                for row in cursor.fetchall():
                    t_name = str(_row_value(row, "TABLE_NAME", 0))
                    col_name = str(_row_value(row, "COLUMN_NAME", 1))
                    if t_name in pks_by_table and col_name not in pks_by_table[t_name]:
                        pks_by_table[t_name].append(col_name)

                part_sql = (
                    "SELECT TABLE_NAME, PARTITION_EXPRESSION "
                    "FROM information_schema.partitions "
                    f"WHERE TABLE_SCHEMA = %s AND PARTITION_EXPRESSION IS NOT NULL "
                    f"AND TABLE_NAME IN ({placeholders})"
                )
                cursor.execute(part_sql, [database, *table_names])
                part_by_table: dict[str, str | None] = {}
                for row in cursor.fetchall():
                    t_name = str(_row_value(row, "TABLE_NAME", 0))
                    if t_name not in part_by_table:
                        expr = _row_value(row, "PARTITION_EXPRESSION", 1)
                        part_by_table[t_name] = parse_mysql_partition_column(
                            None if expr is None else str(expr)
                        )

                results: list[PhysicalTableSchema] = []
                for t_name, _t_type, t_comment in matched_tables:
                    pk_cols = tuple(pks_by_table.get(t_name, ()))
                    key_model: KeyModel = "PRIMARY_KEY" if pk_cols else "NONE"
                    pk_set = {col.casefold() for col in pk_cols}
                    columns = tuple(
                        PhysicalColumnInfo(
                            column_name=col["column_name"],
                            data_type=col["data_type"],
                            raw_type=col["raw_type"] or col["data_type"],
                            is_nullable=col["is_nullable"],
                            is_key=(
                                col["column_name"].casefold() in pk_set
                                if pk_set
                                else col["column_key"] == "PRI"
                            ),
                            db_comment=col["db_comment"],
                        )
                        for col in cols_by_table.get(t_name, [])
                    )
                    results.append(
                        PhysicalTableSchema(
                            database_name=database,
                            table_name=t_name,
                            comment=t_comment,
                            columns=columns,
                            key_model=key_model,
                            key_columns=pk_cols,
                            partition_column=part_by_table.get(t_name),
                        )
                    )
                return results
        finally:
            conn.close()

    def _check_cost_sync(
        self,
        database: str,
        safe_sql: str,
        config: CostCheckConfig,
        *,
        single_row_cross_join_safe: bool,
        safe_cross_join_count: int | None = None,
    ) -> CostCheckResult:
        del single_row_cross_join_safe, safe_cross_join_count
        conn = self._open_connection(database=database)
        try:
            with conn.cursor() as cursor:
                cursor.execute(f"EXPLAIN FORMAT=JSON {safe_sql}")
                row = cursor.fetchone()
                if row is None:
                    return CostCheckResult(passed=False, reason="MySQL EXPLAIN 未返回执行计划")
                if isinstance(row, dict):
                    raw_plan = str(next(iter(row.values()), ""))
                else:
                    raw_plan = str(row[0] if row else "")
                return evaluate_mysql_explain_json(raw_plan, config=config)
        finally:
            conn.close()
