"""MySQL read-only warehouse adapter with EXPLAIN FORMAT=JSON full-scan detection."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from typing import Any

from datapilot.core.errors import RecoverableToolError
from datapilot.data.adapters.base import BaseWarehouseAdapter, CostCheckResult


def _parse_int_metric(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        try:
            return int(float(value.strip()))
        except ValueError:
            return None
    return None


def _collect_table_scans(node: Any, scans: list[tuple[str, str, int | None]]) -> None:
    if isinstance(node, Mapping):
        table_obj = node.get("table")
        if isinstance(table_obj, Mapping):
            table_name = str(table_obj.get("table_name", "<unknown>"))
            access_type = str(table_obj.get("access_type", "")).upper()
            rows_examined = _parse_int_metric(table_obj.get("rows_examined_per_scan"))
            scans.append((table_name, access_type, rows_examined))
        for child in node.values():
            _collect_table_scans(child, scans)
    elif isinstance(node, list):
        for item in node:
            _collect_table_scans(item, scans)


def _extract_explain_json(raw_rows: Any) -> str:
    for row in raw_rows:
        if isinstance(row, Mapping):
            for val in row.values():
                if val is not None:
                    return str(val)
        elif isinstance(row, (tuple, list)):
            for val in row:
                if val is not None:
                    return str(val)
        elif row is not None:
            return str(row)
    return ""


class MySQLAdapter(BaseWarehouseAdapter):
    """Read-only MySQL adapter enforcing READ ONLY transactions and JSON EXPLAIN cost checks."""

    dialect: str = "mysql"

    def _session_init_statements(self) -> tuple[str, ...]:
        return (
            "SET SESSION TRANSACTION READ ONLY",
            f"SET SESSION max_execution_time = {self._config.query_timeout_sec * 1000}",
        )

    def _check_cost_sync(self, sql: str) -> CostCheckResult:
        def _run(cursor: Any) -> CostCheckResult:
            cursor.execute(f"EXPLAIN FORMAT=JSON {sql}")
            raw_json = _extract_explain_json(cursor.fetchmany(16))
            try:
                plan = json.loads(raw_json)
            except json.JSONDecodeError as exc:
                raise RecoverableToolError(
                    "MYSQL_EXPLAIN_PARSE_ERROR",
                    "Failed to parse MySQL EXPLAIN FORMAT=JSON output.",
                    details={"dialect": self.dialect},
                ) from exc
            if not isinstance(plan, Mapping):
                raise RecoverableToolError(
                    "MYSQL_EXPLAIN_PARSE_ERROR",
                    "MySQL EXPLAIN FORMAT=JSON output must be a JSON object.",
                    details={"dialect": self.dialect},
                )

            scans: list[tuple[str, str, int | None]] = []
            _collect_table_scans(plan, scans)
            row_counts = [rows for _, _, rows in scans if rows is not None]
            estimated_rows = sum(row_counts) if row_counts else None

            violations = [
                {"table": name, "rows_examined_per_scan": rows}
                for name, access_type, rows in scans
                if access_type == "ALL"
                and rows is not None
                and rows > self._config.max_full_scan_rows
            ]
            if violations:
                offenders = ", ".join(
                    f"{v['table']}({v['rows_examined_per_scan']} rows)" for v in violations
                )
                raise RecoverableToolError(
                    "MYSQL_FULL_TABLE_SCAN",
                    f"MySQL EXPLAIN detected full table scan (access_type=ALL) on {offenders} "
                    f"exceeding max_full_scan_rows ({self._config.max_full_scan_rows}); "
                    "add indexed filter predicates.",
                    details={
                        "dialect": self.dialect,
                        "max_full_scan_rows": self._config.max_full_scan_rows,
                        "violating_tables": violations,
                    },
                )

            summary = f"tables={len(scans)}, estimated_rows={estimated_rows}"
            return CostCheckResult(
                allowed=True,
                dialect=self.dialect,
                summary=summary,
                estimated_rows=estimated_rows,
            )

        return self._run_with_cursor(_run)

    async def check_cost(self, sql: str) -> CostCheckResult:
        clean_sql = self._validate_sql_pre_execution(sql)
        return await asyncio.to_thread(self._check_cost_sync, clean_sql)
