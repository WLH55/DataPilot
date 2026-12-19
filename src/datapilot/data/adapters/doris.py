"""Apache Doris read-only warehouse adapter with catalog blocklist and EXPLAIN checks."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping
from typing import Any

from datapilot.core.errors import FailClosedError, RecoverableToolError
from datapilot.data.adapters.base import (
    BaseWarehouseAdapter,
    CostCheckResult,
    strip_sql_literals_and_comments,
)

_MAX_EXPLAIN_ROWS = 4_096
_PARTITIONS_RE = re.compile(r"\bpartitions\s*=\s*(\d+)\s*/\s*(\d+)", re.IGNORECASE)
_CARDINALITY_RE = re.compile(r"\bcardinality\s*=\s*(\d+)", re.IGNORECASE)
_NLJ_RE = re.compile(r"\bV?NESTED\s+LOOP\s+JOIN\b", re.IGNORECASE)
_EQUAL_CONJUNCT_RE = re.compile(
    r"\bequal\s+join\s+conjuncts?\s*:\s*(?!\[\s*\]|\(\s*\)|none\b)\S+",
    re.IGNORECASE,
)
_PLAN_BLOCK_HEADER_RE = re.compile(
    r"^[|\-+ ]*(?:PLAN\s+FRAGMENT\b|\d+\s*:\s*[A-Za-z]|"
    r"V?(?:RESULT|DATA\s+STREAM|STREAM\s+DATA|OLAP\s+TABLE|MULTI\s+CAST\s+DATA)\s+SINK\b|"
    r"V?(?:HASH\s+JOIN|OLAP\s*SCAN|EXCHANGE|AGGREGATE|SORT|UNION|INTERSECT|EXCEPT)\b)",
    re.IGNORECASE,
)


def _assert_no_forbidden_catalog(
    sql: str,
    forbidden_catalogs: frozenset[str],
    *,
    dialect: str,
) -> None:
    if not forbidden_catalogs:
        return
    stripped = strip_sql_literals_and_comments(sql)
    for catalog in sorted(forbidden_catalogs):
        escaped = re.escape(catalog)
        ref_pattern = re.compile(
            rf"(?<![A-Za-z0-9_])(?:`{escaped}`|\"{escaped}\"|{escaped})(?![A-Za-z0-9_])\s*\."
            rf"|\b(?:use|switch)\s+(?:`{escaped}`|\"{escaped}\"|{escaped})(?![A-Za-z0-9_])",
            re.IGNORECASE,
        )
        if ref_pattern.search(stripped):
            raise FailClosedError(
                "FORBIDDEN_CATALOG_ACCESS",
                f"Access to forbidden external catalog '{catalog}' is blocked.",
                details={"dialect": dialect, "catalog": catalog},
            )


def _has_unconditional_nested_loop_join(lines: list[str]) -> bool:
    in_nlj_block = False
    nlj_has_equal_conjunct = False
    for line in lines:
        if _NLJ_RE.search(line):
            if in_nlj_block and not nlj_has_equal_conjunct:
                return True
            in_nlj_block = True
            nlj_has_equal_conjunct = bool(_EQUAL_CONJUNCT_RE.search(line))
            continue
        if not in_nlj_block:
            continue
        if _EQUAL_CONJUNCT_RE.search(line):
            nlj_has_equal_conjunct = True
        elif _PLAN_BLOCK_HEADER_RE.match(line.strip()):
            if not nlj_has_equal_conjunct:
                return True
            in_nlj_block = False
            nlj_has_equal_conjunct = False
    return in_nlj_block and not nlj_has_equal_conjunct


def _extract_explain_lines(raw_rows: Any) -> list[str]:
    lines: list[str] = []
    for row in raw_rows:
        if isinstance(row, Mapping):
            for val in row.values():
                if val is not None:
                    lines.extend(str(val).splitlines())
        elif isinstance(row, (tuple, list)):
            for val in row:
                if val is not None:
                    lines.extend(str(val).splitlines())
        elif row is not None:
            lines.extend(str(row).splitlines())
    return lines


class DorisAdapter(BaseWarehouseAdapter):
    """Read-only Apache Doris adapter enforcing resource isolation and EXPLAIN cost gates."""

    dialect: str = "doris"

    def _session_init_statements(self) -> tuple[str, ...]:
        stmts = [
            f"SET query_timeout = {self._config.query_timeout_sec}",
            f"SET exec_mem_limit = {self._config.exec_mem_limit_bytes}",
        ]
        if self._config.workload_group is not None:
            stmts.append(f"SET workload_group = '{self._config.workload_group}'")
        return tuple(stmts)

    def _validate_sql_pre_execution(self, sql: str) -> str:
        _assert_no_forbidden_catalog(
            sql,
            self._config.forbidden_catalogs,
            dialect=self.dialect,
        )
        return super()._validate_sql_pre_execution(sql)

    def _check_cost_sync(self, sql: str) -> CostCheckResult:
        def _run(cursor: Any) -> CostCheckResult:
            cursor.execute(f"EXPLAIN {sql}")
            lines = _extract_explain_lines(cursor.fetchmany(_MAX_EXPLAIN_ROWS))
            plan_text = "\n".join(lines)

            hit_total = 0
            partition_total = 0
            partition_matches = list(_PARTITIONS_RE.finditer(plan_text))
            for match in partition_matches:
                hit_total += int(match.group(1))
                partition_total += int(match.group(2))
            hit_partitions = hit_total if partition_matches else None
            total_partitions = partition_total if partition_matches else None

            cardinalities = [int(m.group(1)) for m in _CARDINALITY_RE.finditer(plan_text)]
            estimated_rows = max(cardinalities) if cardinalities else None

            if hit_partitions is not None and hit_partitions > self._config.max_partitions:
                raise RecoverableToolError(
                    "DORIS_TOO_MANY_PARTITIONS",
                    f"Doris EXPLAIN hits {hit_partitions} partitions "
                    f"(limit {self._config.max_partitions}); narrow the partition filter.",
                    details={
                        "dialect": self.dialect,
                        "hit_partitions": hit_partitions,
                        "total_partitions": total_partitions,
                        "max_partitions": self._config.max_partitions,
                    },
                )

            if _has_unconditional_nested_loop_join(lines):
                raise RecoverableToolError(
                    "DORIS_NESTED_LOOP_JOIN",
                    "Doris EXPLAIN detected a NESTED LOOP JOIN without equal join conjuncts; "
                    "add explicit equi-join conditions.",
                    details={
                        "dialect": self.dialect,
                        "hit_partitions": hit_partitions,
                        "total_partitions": total_partitions,
                    },
                )

            summary = (
                f"partitions={hit_partitions}/{total_partitions}"
                if hit_partitions is not None
                else "partitions=n/a"
            )
            return CostCheckResult(
                allowed=True,
                dialect=self.dialect,
                summary=summary,
                estimated_rows=estimated_rows,
                hit_partitions=hit_partitions,
                total_partitions=total_partitions,
            )

        return self._run_with_cursor(_run)

    async def check_cost(self, sql: str) -> CostCheckResult:
        clean_sql = self._validate_sql_pre_execution(sql)
        return await asyncio.to_thread(self._check_cost_sync, clean_sql)
