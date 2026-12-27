"""Read-only Apache Doris adapter with internal-catalog lock and DDL parser."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from datapilot.data.adapters.base import (
    CostCheckConfig,
    CostCheckResult,
    KeyModel,
    PhysicalColumnInfo,
    PhysicalTableSchema,
    WarehouseAdapter,
    _row_value,
    quote_backtick,
    validate_sql_identifier,
)

_DORIS_KEY_RE = re.compile(
    r"\b(UNIQUE|AGGREGATE|DUPLICATE)\s+KEY\s*\(([^)]+)\)",
    re.IGNORECASE,
)
_DORIS_PARTITION_RE = re.compile(
    r"(?:AUTO\s+)?PARTITION\s+BY\s+(?:RANGE|LIST)\s*\((.+?)\)\s*(?:\(|DISTRIBUTED|PROPERTIES|$)",
    re.IGNORECASE | re.DOTALL,
)
_DORIS_COL_DEF_RE = re.compile(
    r"^\s*`([^`]+)`\s+([A-Za-z][A-Za-z0-9_]*(?:\s*<[^>]+>)?)",
    re.MULTILINE,
)
_BACKTICK_IDENT_RE = re.compile(r"`([^`]+)`")
_BARE_IDENT_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\b")
_PARTITION_FUNC_NAMES = frozenset({"date_trunc", "time_slice", "from_unixtime", "to_date"})
_DORIS_SPECIAL_TYPES = frozenset(
    {"bitmap", "hll", "quantile_state", "array", "map", "struct", "json", "variant"}
)
_DORIS_EXPLAIN_PARTITIONS_RE = re.compile(r"\bpartitions\s*=\s*(\d+)\s*/\s*(\d+)", re.IGNORECASE)
_DORIS_EXPLAIN_CARDINALITY_RE = re.compile(r"\bcardinality\s*=\s*(\d+)", re.IGNORECASE)
_DORIS_EXPLAIN_NODE_HEADER_RE = re.compile(
    r"^\s*[|\s-]*(\d+):V?[A-Z][A-Z0-9_ ]+",
    re.IGNORECASE,
)
_DORIS_NESTED_LOOP_RE = re.compile(r"\bV?NESTED\s+LOOP\s+JOIN\b", re.IGNORECASE)
_DORIS_CROSS_JOIN_OP_RE = re.compile(r"\bjoin\s+op\s*:\s*CROSS\s+JOIN\b", re.IGNORECASE)
_DORIS_JOIN_PREDICATE_RE = re.compile(
    r"\b(?:eq\s+join\s+conjuncts|other\s+join\s+predicates|mark\s+join\s+predicates|"
    r"hash\s+predicates|conjuncts)\s*:",
    re.IGNORECASE,
)
_DORIS_SCALAR_AGG_RE = re.compile(r"\bV?AGGREGATION\b", re.IGNORECASE)
_DORIS_GROUP_BY_EXPR_RE = re.compile(r"\bgroup\s+by\s*:", re.IGNORECASE)
_DORIS_FRAGMENT_RE = re.compile(r"^\s*PLAN\s+FRAGMENT\b", re.IGNORECASE)


def evaluate_doris_explain_plan(
    plan_text: str,
    *,
    config: CostCheckConfig | None = None,
    single_row_cross_join_safe: bool = False,
    safe_cross_join_count: int | None = None,
) -> CostCheckResult:
    """Evaluate Doris EXPLAIN output for partition explosion and multi-row Cartesian joins."""
    cfg = config or CostCheckConfig()
    hits = [int(match.group(1)) for match in _DORIS_EXPLAIN_PARTITIONS_RE.finditer(plan_text)]
    max_hit = max(hits) if hits else None
    cards = [int(match.group(1)) for match in _DORIS_EXPLAIN_CARDINALITY_RE.finditer(plan_text)]
    max_card = max(cards) if cards else None

    if max_hit is not None and max_hit > cfg.max_partitions:
        return CostCheckResult(
            passed=False,
            reason=(
                f"Doris EXPLAIN 预计命中 {max_hit} 个分区，超过安全上限 "
                f"{cfg.max_partitions} 个，请缩小分区日期过滤范围"
            ),
            max_hit_partitions=max_hit,
            scanned_rows_estimate=max_card,
            raw_plan=plan_text,
        )

    # Split into plan node blocks preserving order (top-down: children appear AFTER parents)
    lines = plan_text.splitlines()
    blocks: list[tuple[int, str]] = []
    current_lines: list[str] = []
    current_indent = 0
    for line in lines:
        if _DORIS_FRAGMENT_RE.match(line):
            if current_lines:
                blocks.append((current_indent, "\n".join(current_lines)))
                current_lines = []
            continue
        match = _DORIS_EXPLAIN_NODE_HEADER_RE.match(line)
        if match:
            if current_lines:
                blocks.append((current_indent, "\n".join(current_lines)))
            current_indent = match.start(1)
            current_lines = [line]
        elif current_lines:
            current_lines.append(line)
    if current_lines:
        blocks.append((current_indent, "\n".join(current_lines)))

    # Count unconditional CROSS JOIN nodes and verify each against descendant scalar agg or budget
    allowed_safe_cross = (
        safe_cross_join_count
        if safe_cross_join_count is not None
        else (1 if single_row_cross_join_safe else 0)
    )
    unexplained_cross_count = 0

    for idx, (_indent, blk) in enumerate(blocks):
        if not _DORIS_NESTED_LOOP_RE.search(blk):
            continue
        is_unconditional_cross = bool(_DORIS_CROSS_JOIN_OP_RE.search(blk)) or (
            not _DORIS_JOIN_PREDICATE_RE.search(blk)
        )
        if not is_unconditional_cross:
            continue
        # Check ONLY blocks below this join node (never top-level SELECT COUNT(*) above it!)
        descendant_has_scalar_agg = any(
            _DORIS_SCALAR_AGG_RE.search(sub_blk) and not _DORIS_GROUP_BY_EXPR_RE.search(sub_blk)
            for _, sub_blk in blocks[idx + 1 :]
        )
        if descendant_has_scalar_agg:
            continue
        unexplained_cross_count += 1
        if unexplained_cross_count > allowed_safe_cross:
            return CostCheckResult(
                passed=False,
                reason=(
                    "Doris EXPLAIN 检测到多行无条件 VNESTED LOOP JOIN (CROSS JOIN) 笛卡尔积，"
                    "存在爆库风险，请补充等值 ON 条件或确保其中一侧为单行汇总"
                ),
                max_hit_partitions=max_hit,
                scanned_rows_estimate=max_card,
                raw_plan=plan_text,
            )

    return CostCheckResult(
        passed=True,
        max_hit_partitions=max_hit,
        scanned_rows_estimate=max_card,
        raw_plan=plan_text,
    )


@dataclass(frozen=True, slots=True)
class ParsedDorisDdl:
    """Structured metadata extracted from Doris SHOW CREATE TABLE DDL."""

    key_model: KeyModel
    key_columns: tuple[str, ...]
    partition_column: str | None
    special_column_types: dict[str, tuple[str, str]]


def parse_doris_create_table(ddl: str) -> ParsedDorisDdl:
    """Parse key model, ordered key columns, special column types, and partition column."""
    body_end = ddl.upper().find("ENGINE=")
    col_section = ddl[:body_end] if body_end != -1 else ddl
    opts_section = ddl[body_end:] if body_end != -1 else ddl

    key_model: KeyModel = "NONE"
    key_columns: tuple[str, ...] = ()
    key_match = _DORIS_KEY_RE.search(opts_section)
    if key_match:
        raw_kind = key_match.group(1).upper()
        if raw_kind == "UNIQUE":
            key_model = "UNIQUE_KEY"
        elif raw_kind == "AGGREGATE":
            key_model = "AGGREGATE_KEY"
        elif raw_kind == "DUPLICATE":
            key_model = "DUPLICATE_KEY"
        raw_cols = key_match.group(2)
        extracted = _BACKTICK_IDENT_RE.findall(raw_cols)
        if not extracted:
            extracted = [part.strip() for part in raw_cols.split(",") if part.strip()]
        key_columns = tuple(extracted)

    partition_column: str | None = None
    part_match = _DORIS_PARTITION_RE.search(opts_section)
    if part_match:
        expr = part_match.group(1)
        backticked = _BACKTICK_IDENT_RE.findall(expr)
        if backticked:
            partition_column = backticked[0]
        else:
            for ident in _BARE_IDENT_RE.findall(expr):
                if ident.casefold() not in _PARTITION_FUNC_NAMES:
                    partition_column = ident
                    break

    special_types: dict[str, tuple[str, str]] = {}
    for col_match in _DORIS_COL_DEF_RE.finditer(col_section):
        col_name = col_match.group(1)
        raw_type = " ".join(col_match.group(2).split())
        base_type = raw_type.split("<", 1)[0].strip().casefold()
        if base_type in _DORIS_SPECIAL_TYPES:
            special_types[col_name.casefold()] = (base_type, raw_type.casefold())

    return ParsedDorisDdl(
        key_model=key_model,
        key_columns=key_columns,
        partition_column=partition_column,
        special_column_types=special_types,
    )


class DorisAdapter(WarehouseAdapter):
    """Read-only Apache Doris adapter enforcing internal catalog and resource limits."""

    engine_type = "doris"
    default_query_timeout_sec = 30

    def _validate_catalog_and_db(self, database: str | None, catalog: str | None) -> str:
        if (
            catalog is not None
            and catalog.strip() != ""
            and catalog.strip().casefold() != "internal"
        ):
            raise ValueError(
                f"Doris 仅允许访问内部 internal Catalog，禁止访问外部联邦库: {catalog}"
            )
        target = self._config.database_name if database is None else database
        if "." in target:
            raise ValueError(f"Doris 禁止跨外部联邦 Catalog 查询: {target}")
        return validate_sql_identifier(target, "database_name")

    def _configure_session(self, conn: Any, *, database: str | None = None) -> None:
        opts = self._config.options
        with conn.cursor() as cursor:
            cursor.execute("SWITCH internal")
            if database is not None and database != self._config.database_name:
                cursor.execute(f"USE {quote_backtick(database, 'database_name')}")
            cursor.execute(f"SET query_timeout = {int(self.effective_query_timeout_sec)}")
            cursor.execute(f"SET exec_mem_limit = {int(opts.exec_mem_limit)}")
            if opts.workload_group:
                cursor.execute("SET workload_group = %s", (opts.workload_group,))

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

                results: list[PhysicalTableSchema] = []
                q_db = quote_backtick(database, "database_name")
                for t_name, t_type, t_comment in matched_tables:
                    parsed_ddl = ParsedDorisDdl(
                        key_model="NONE",
                        key_columns=(),
                        partition_column=None,
                        special_column_types={},
                    )
                    if t_type == "BASE TABLE":
                        q_tbl = quote_backtick(t_name, "table_name")
                        cursor.execute(f"SHOW CREATE TABLE {q_db}.{q_tbl}")
                        ddl_row = cursor.fetchone()
                        if ddl_row is not None:
                            ddl_text = str(_row_value(ddl_row, "Create Table", 1))
                            parsed_ddl = parse_doris_create_table(ddl_text)

                    key_set = {col.casefold() for col in parsed_ddl.key_columns}
                    columns: list[PhysicalColumnInfo] = []
                    for col in cols_by_table.get(t_name, []):
                        col_name = col["column_name"]
                        data_type = col["data_type"]
                        raw_type = col["raw_type"] or data_type
                        override = parsed_ddl.special_column_types.get(col_name.casefold())
                        if override is not None:
                            data_type, raw_type = override
                        is_key = (
                            col_name.casefold() in key_set
                            if key_set
                            else col["column_key"] in {"UNI", "AGG", "DUP", "PRI"}
                        )
                        columns.append(
                            PhysicalColumnInfo(
                                column_name=col_name,
                                data_type=data_type,
                                raw_type=raw_type,
                                is_nullable=col["is_nullable"],
                                is_key=is_key,
                                db_comment=col["db_comment"],
                            )
                        )
                    results.append(
                        PhysicalTableSchema(
                            database_name=database,
                            table_name=t_name,
                            comment=t_comment,
                            columns=tuple(columns),
                            key_model=parsed_ddl.key_model,
                            key_columns=parsed_ddl.key_columns,
                            partition_column=parsed_ddl.partition_column,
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
        conn = self._open_connection(database=database)
        try:
            with conn.cursor() as cursor:
                cursor.execute(f"EXPLAIN {safe_sql}")
                rows = cursor.fetchall()
                plan_lines: list[str] = []
                for row in rows:
                    if isinstance(row, dict):
                        val = next(iter(row.values()), "")
                    else:
                        val = row[0] if row else ""
                    plan_lines.append(str(val))
                plan_text = "\n".join(plan_lines)
                return evaluate_doris_explain_plan(
                    plan_text,
                    config=config,
                    single_row_cross_join_safe=single_row_cross_join_safe,
                    safe_cross_join_count=safe_cross_join_count,
                )
        finally:
            conn.close()
