"""Read-only MySQL adapter enforcing read-only transactions and timeouts."""

from __future__ import annotations

import re
from typing import Any

from datapilot.data.adapters.base import (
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
