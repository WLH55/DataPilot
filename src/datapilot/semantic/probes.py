"""Pure offline SQL builders, type compatibility matrix, and column-level drift tracing."""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from sqlglot import exp
from sqlglot.optimizer.scope import build_scope

from datapilot.data.adapters.base import (
    PhysicalColumnInfo,
    quote_backtick,
    validate_readonly_view_sql,
)
from datapilot.semantic.assets import (
    AssetType,
    CompositeMetricAsset,
    JoinAsset,
    JoinCardinality,
    MetricAsset,
    MetricRoute,
    SingleMetricAsset,
    TableAsset,
    compute_asset_key,
)
from datapilot.semantic.linter import (
    extract_single_table_columns,
    extract_table_refs,
    parse_safe_expression,
    parse_safe_query,
)
from datapilot.semantic.release import ReleasePackage

DriftKind = Literal["table_missing", "column_dropped", "column_type_changed"]
DriftStatus = Literal["incompatible", "resolved"]
JoinProbeMode = Literal["right_uniqueness", "both_uniqueness", "left_join_1d"]
SmokeStatus = Literal["ok", "skipped", "error"]

_TYPE_SPEC_RE = re.compile(r"^\s*([a-zA-Z_][a-zA-Z0-9_ ]*?)\s*(?:\(([^)]*)\)|<(.+)>)?\s*$")
_DRIFT_TYPE_DETAIL_RE = re.compile(r"类型发生不兼容变更 \((.+?)\s*->\s*(.+?)\)(?:（|$)")
_TYPE_ALIASES: dict[str, str] = {
    "integer": "int",
    "int4": "int",
    "int8": "bigint",
    "int2": "smallint",
    "int1": "tinyint",
    "bool": "boolean",
    "numeric": "decimal",
    "dec": "decimal",
    "decimalv3": "decimal",
    "double precision": "double",
    "real": "float",
    "datetimev2": "datetime",
    "datev2": "date",
    "nvarchar": "varchar",
    "character varying": "varchar",
    "character": "char",
    "text": "string",
    "tinytext": "string",
    "mediumtext": "string",
    "longtext": "string",
}
_INT_RANK: dict[str, int] = {
    "tinyint": 1,
    "smallint": 2,
    "mediumint": 3,
    "int": 4,
    "bigint": 5,
    "largeint": 6,
}
_INT_MAX_DIGITS: dict[tuple[str, bool], int] = {
    ("tinyint", False): 3,
    ("tinyint", True): 3,
    ("smallint", False): 5,
    ("smallint", True): 5,
    ("mediumint", False): 8,
    ("mediumint", True): 8,
    ("int", False): 10,
    ("int", True): 10,
    ("bigint", False): 19,
    ("bigint", True): 20,
    ("largeint", False): 39,
    ("largeint", True): 39,
}
_NUMERIC_TYPES = frozenset({*_INT_RANK, "float", "double", "decimal"})
_STRING_TYPES = frozenset({"char", "varchar", "string"})
_TEMPORAL_TYPES = frozenset({"date", "datetime", "timestamp", "time"})
_COMPLEX_TYPES = frozenset(
    {
        "array",
        "map",
        "struct",
        "json",
        "jsonb",
        "variant",
        "bitmap",
        "hll",
        "quantile_state",
        "binary",
        "varbinary",
        "blob",
    }
)
_DRIFT_ERROR_CODES = frozenset({1054, 1146})
_DRIFT_ERROR_PATTERNS = (
    "unknown column",
    "doesn't exist",
    "does not exist",
    "table not found",
    "errcode = 1054",
    "errcode = 1146",
    "(1054,",
    "(1146,",
)


@dataclass(frozen=True, slots=True)
class DuplicateKeySample:
    """One duplicate key example returned by a live JOIN probe."""

    key_values: dict[str, Any]
    duplicate_count: int


@dataclass(frozen=True, slots=True)
class JoinProbeResult:
    """Result of probing JOIN key uniqueness and fan-out risk against a live warehouse."""

    join_key: str
    left_table_ref: str
    right_table_ref: str
    declared_cardinality: JoinCardinality
    probe_mode: JoinProbeMode
    fanout_detected: bool
    matches_declared: bool
    message: str
    right_total_rows: int | None = None
    right_distinct_keys: int | None = None
    right_null_key_rows: int | None = None
    right_key_unique: bool | None = None
    left_total_rows: int | None = None
    left_distinct_keys: int | None = None
    left_null_key_rows: int | None = None
    left_key_unique: bool | None = None
    joined_rows: int | None = None
    partition_date: str | None = None
    duplicate_samples: tuple[DuplicateKeySample, ...] = ()


@dataclass(frozen=True, slots=True)
class MetricSmokeItem:
    """Outcome of smoke-previewing one changed metric route (or skipped composite metric)."""

    metric_code: str
    metric_name: str
    metric_kind: Literal["single", "composite"]
    change_type: Literal["added", "modified"]
    status: SmokeStatus
    table_ref: str | None = None
    partition_date: str | None = None
    value: Any = None
    unit: str | None = None
    row_count: int | None = None
    message: str = ""


@dataclass(frozen=True, slots=True)
class SmokePreviewReport:
    """Summary of pre-publish 1-day partition smoke preview for a domain."""

    domain_code: str
    compared_against_version: int | None
    items: tuple[MetricSmokeItem, ...] = ()
    skipped_unchanged_count: int = 0


@dataclass(frozen=True, slots=True)
class PhysicalColumnDrift:
    """One physical breaking schema drift event on a warehouse table or column."""

    table_ref: str
    drift_kind: DriftKind
    column_name: str | None = None
    old_type: str | None = None
    new_type: str | None = None


@dataclass(frozen=True, slots=True)
class DriftedAssetImpact:
    """One published asset impacted by a physical schema drift event."""

    domain_code: str | None
    asset_type: AssetType
    asset_key: str
    table_ref: str
    column_name: str | None
    drift_kind: DriftKind
    detail: str


@dataclass(frozen=True, slots=True)
class ExtraConditionAnalysis:
    """Parsed classification and alias-normalized forms of JoinAsset.extra_condition."""

    is_cross_table: bool
    left_columns: frozenset[str]
    right_columns: frozenset[str]
    left_strict_columns: frozenset[str]
    right_strict_columns: frozenset[str]
    ambiguous_columns: frozenset[str]
    unrecognized_qualifiers: frozenset[str]
    join_sql: str
    right_only_sql: str | None


def split_table_ref_parts(table_ref: str) -> tuple[str, str | None, str]:
    """Split '{datasource}:{db.table}' into (datasource, db_or_none, short_table_name)."""
    datasource, fqn = table_ref.split(":", 1)
    if "." in fqn:
        db_name, table_name = fqn.rsplit(".", 1)
        return datasource, db_name, table_name
    return datasource, None, fqn


def build_table_source_sql(table: TableAsset, *, dialect: str) -> str:
    """Build a safe FROM target for either a physical table or a validated logical view."""
    if table.view_sql is not None:
        cleaned = validate_readonly_view_sql(
            table.view_sql,
            forbid_external_catalog=(dialect == "doris"),
            dialect=dialect,
        )
        return f"(\n{cleaned}\n)"
    _, db_name, table_name = split_table_ref_parts(table.table_ref)
    q_tbl = quote_backtick(table_name, "table_name")
    if db_name is None:
        return q_tbl
    return f"{quote_backtick(db_name, 'database_name')}.{q_tbl}"


def _rewrite_table_expression_sql(
    expr_sql: str,
    table: TableAsset,
    target_alias: str,
    *,
    dialect: str,
) -> str:
    """Validate expr_sql and rewrite self-table qualifiers (tbl / db.tbl) to target_alias."""
    ast = parse_safe_expression(expr_sql).copy()
    _, target_db, target_short = split_table_ref_parts(table.table_ref)
    target_db_cf = target_db.casefold() if target_db else None
    target_short_cf = target_short.casefold()
    for col in ast.find_all(exp.Column):
        if not col.table:
            continue
        db_parts = [part.casefold() for part in (col.catalog, col.db) if part]
        if col.table.casefold() == target_short_cf and (
            not db_parts or (target_db_cf is not None and ".".join(db_parts) == target_db_cf)
        ):
            col.set("table", exp.to_identifier(target_alias))
            col.set("db", None)
            col.set("catalog", None)
    return ast.sql(dialect=dialect, comments=False)


def _col_matches_side(
    col: exp.Column,
    *,
    aliases: frozenset[str],
    db_name: str | None,
    short_name: str,
) -> bool:
    if not col.table:
        return False
    db_parts = [part.casefold() for part in (col.catalog, col.db) if part]
    tbl_cf = col.table.casefold()
    if db_parts:
        return (
            db_name is not None
            and ".".join(db_parts) == db_name.casefold()
            and tbl_cf == short_name.casefold()
        )
    return tbl_cf in aliases


def _rewrite_join_condition_node(
    node: exp.Expression,
    *,
    left_aliases: frozenset[str],
    right_aliases: frozenset[str],
    left_db: str | None,
    left_short: str,
    right_db: str | None,
    right_short: str,
    right_only: bool,
) -> exp.Expression:
    cloned = node.copy()
    for col in cloned.find_all(exp.Column):
        if not col.table:
            continue
        if not right_only and _col_matches_side(
            col, aliases=left_aliases, db_name=left_db, short_name=left_short
        ):
            col.set("table", exp.to_identifier("l"))
            col.set("db", None)
            col.set("catalog", None)
        elif _col_matches_side(
            col, aliases=right_aliases, db_name=right_db, short_name=right_short
        ):
            col.set("table", exp.to_identifier("r"))
            col.set("db", None)
            col.set("catalog", None)
    return cloned


def analyze_extra_condition(
    extra_condition: str,
    *,
    left_table_ref: str,
    right_table_ref: str,
    dialect: str = "doris",
) -> ExtraConditionAnalysis:
    """Classify extra_condition as right-only vs cross-table and extract referenced columns."""
    ast = parse_safe_expression(extra_condition)
    _, left_db, left_short = split_table_ref_parts(left_table_ref)
    _, right_db, right_short = split_table_ref_parts(right_table_ref)
    same_short = left_short.casefold() == right_short.casefold()
    left_aliases = frozenset({"l", "left"} if same_short else {"l", "left", left_short.casefold()})
    right_aliases = frozenset(
        {"r", "right"} if same_short else {"r", "right", right_short.casefold()}
    )

    qualifiers: set[str] = set()
    left_strict: set[str] = set()
    right_strict: set[str] = set()
    unqualified: set[str] = set()
    unrecognized_quals: set[str] = set()
    unknown_cols: set[str] = set()

    for col in ast.find_all(exp.Column):
        if not col.name:
            continue
        col_cf = col.name.casefold()
        if not col.table:
            unqualified.add(col_cf)
            continue
        qual_key = ".".join(p.casefold() for p in (col.catalog, col.db, col.table) if p)
        qualifiers.add(qual_key)
        is_left = _col_matches_side(
            col, aliases=left_aliases, db_name=left_db, short_name=left_short
        )
        is_right = _col_matches_side(
            col, aliases=right_aliases, db_name=right_db, short_name=right_short
        )
        if is_left and not is_right:
            left_strict.add(col_cf)
        elif is_right and not is_left:
            right_strict.add(col_cf)
        else:
            unrecognized_quals.add(qual_key)
            unknown_cols.add(col_cf)

    is_cross_table = bool(left_strict) or len(qualifiers) > 1 or bool(unrecognized_quals)
    if is_cross_table:
        ambiguous = frozenset(unqualified | unknown_cols)
        left_cols = frozenset(left_strict | ambiguous)
        right_cols = frozenset(right_strict | ambiguous)
        right_strict_final = frozenset(right_strict)
    else:
        ambiguous = frozenset()
        left_cols = frozenset()
        right_cols = frozenset(right_strict | unqualified)
        right_strict_final = right_cols

    join_sql = _rewrite_join_condition_node(
        ast,
        left_aliases=left_aliases,
        right_aliases=right_aliases,
        left_db=left_db,
        left_short=left_short,
        right_db=right_db,
        right_short=right_short,
        right_only=False,
    ).sql(dialect=dialect, comments=False)

    right_only_sql: str | None = None
    if not is_cross_table:
        right_only_sql = _rewrite_join_condition_node(
            ast,
            left_aliases=left_aliases,
            right_aliases=right_aliases,
            left_db=left_db,
            left_short=left_short,
            right_db=right_db,
            right_short=right_short,
            right_only=True,
        ).sql(dialect=dialect, comments=False)

    return ExtraConditionAnalysis(
        is_cross_table=is_cross_table,
        left_columns=left_cols,
        right_columns=right_cols,
        left_strict_columns=frozenset(left_strict),
        right_strict_columns=right_strict_final,
        ambiguous_columns=ambiguous,
        unrecognized_qualifiers=frozenset(unrecognized_quals),
        join_sql=join_sql,
        right_only_sql=right_only_sql,
    )


def _filtered_subquery_sql(
    table: TableAsset,
    *,
    dialect: str,
    partition_date: str | None = None,
    extra_where: str | None = None,
) -> tuple[str, list[Any]]:
    """Build a safe subquery or base table source applying default_filter / partition filter."""
    src = build_table_source_sql(table, dialect=dialect)
    clauses: list[str] = []
    params: list[Any] = []
    if table.default_filter:
        df_sql = _rewrite_table_expression_sql(
            table.default_filter, table, "_dp_base", dialect=dialect
        )
        clauses.append(f"({df_sql})")
    if partition_date is not None and table.partition_column:
        q_part = quote_backtick(table.partition_column, "partition_column")
        clauses.append(f"_dp_base.{q_part} = %s")
        params.append(partition_date)
    if extra_where:
        clauses.append(f"({extra_where})")
    if not clauses:
        return src, params
    return f"(SELECT * FROM {src} AS _dp_base WHERE {' AND '.join(clauses)})", params


def _composite_key_expr(q_cols: Sequence[str], *, dialect: str) -> str:
    if len(q_cols) == 1:
        return f"r.{q_cols[0]}"
    sep = "CHAR(31 USING utf8mb4)" if dialect == "mysql" else "UNHEX('1F')"
    cast_parts = ", ".join(f"CAST(r.{q} AS CHAR)" for q in q_cols)
    return f"CONCAT_WS({sep}, {cast_parts})"


def build_key_uniqueness_sql(
    table: TableAsset,
    key_columns: Sequence[str],
    *,
    dialect: str = "doris",
    extra_where: str | None = None,
) -> str:
    """Build a 1-query key uniqueness probe returning total_rows, null_key_rows, distinct_keys."""
    if not key_columns:
        raise ValueError("key_columns 不能为空")
    q_cols = [quote_backtick(col, "column_name") for col in key_columns]
    src = build_table_source_sql(table, dialect=dialect)
    any_null = " OR ".join(f"r.{q} IS NULL" for q in q_cols)
    all_not_null = " AND ".join(f"r.{q} IS NOT NULL" for q in q_cols)
    key_expr = _composite_key_expr(q_cols, dialect=dialect)

    where_parts: list[str] = []
    if table.default_filter:
        where_parts.append(
            f"({_rewrite_table_expression_sql(table.default_filter, table, 'r', dialect=dialect)})"
        )
    if extra_where:
        where_parts.append(f"({extra_where})")
    where_clause = f" WHERE {' AND '.join(where_parts)}" if where_parts else ""

    return (
        "SELECT "
        "COUNT(*) AS total_rows, "
        f"COALESCE(SUM(CASE WHEN {any_null} THEN 1 ELSE 0 END), 0) AS null_key_rows, "
        f"COUNT(DISTINCT CASE WHEN {all_not_null} THEN {key_expr} END) AS distinct_keys "
        f"FROM {src} AS r{where_clause}"
    )


def build_partitioned_key_uniqueness_sql(
    table: TableAsset,
    key_columns: Sequence[str],
    *,
    dialect: str = "doris",
    partition_date: str | None = None,
) -> tuple[str, tuple[Any, ...]]:
    """Build a 1-day partition-scoped key uniqueness probe (for left_join_1d one_to_one checks)."""
    if not key_columns:
        raise ValueError("key_columns 不能为空")
    q_cols = [quote_backtick(col, "column_name") for col in key_columns]
    sub_src, params = _filtered_subquery_sql(table, dialect=dialect, partition_date=partition_date)
    any_null = " OR ".join(f"r.{q} IS NULL" for q in q_cols)
    all_not_null = " AND ".join(f"r.{q} IS NOT NULL" for q in q_cols)
    key_expr = _composite_key_expr(q_cols, dialect=dialect)
    sql = (
        "SELECT "
        "COUNT(*) AS total_rows, "
        f"COALESCE(SUM(CASE WHEN {any_null} THEN 1 ELSE 0 END), 0) AS null_key_rows, "
        f"COUNT(DISTINCT CASE WHEN {all_not_null} THEN {key_expr} END) AS distinct_keys "
        f"FROM {sub_src} AS r"
    )
    return sql, tuple(params)


def build_duplicate_key_samples_sql(
    table: TableAsset,
    key_columns: Sequence[str],
    *,
    dialect: str = "doris",
    extra_where: str | None = None,
    limit: int = 5,
) -> str:
    """Build a bounded query returning up to `limit` duplicate key samples."""
    if not key_columns:
        raise ValueError("key_columns 不能为空")
    q_cols = [quote_backtick(col, "column_name") for col in key_columns]
    src = build_table_source_sql(table, dialect=dialect)
    select_cols = ", ".join(f"r.{q}" for q in q_cols)
    all_not_null = " AND ".join(f"r.{q} IS NOT NULL" for q in q_cols)

    where_parts: list[str] = [all_not_null]
    if table.default_filter:
        where_parts.append(
            f"({_rewrite_table_expression_sql(table.default_filter, table, 'r', dialect=dialect)})"
        )
    if extra_where:
        where_parts.append(f"({extra_where})")

    return (
        f"SELECT {select_cols}, COUNT(*) AS dup_cnt "
        f"FROM {src} AS r "
        f"WHERE {' AND '.join(where_parts)} "
        f"GROUP BY {select_cols} "
        "HAVING COUNT(*) > 1 "
        "ORDER BY dup_cnt DESC "
        f"LIMIT {int(limit)}"
    )


def build_left_join_fanout_sql(
    *,
    left_table: TableAsset,
    right_table: TableAsset,
    join: JoinAsset,
    dialect: str = "doris",
    partition_date: str | None = None,
) -> tuple[str, tuple[Any, ...], str, tuple[Any, ...]]:
    """Build (left_count_sql, left_params, joined_count_sql, joined_params) for 1-day fan-out."""
    left_sub, left_params = _filtered_subquery_sql(
        left_table, dialect=dialect, partition_date=partition_date
    )
    right_sub, _ = _filtered_subquery_sql(right_table, dialect=dialect)

    on_parts = [
        f"l.{quote_backtick(cond.left_column, 'left_column')} = "
        f"r.{quote_backtick(cond.right_column, 'right_column')}"
        for cond in join.on
    ]
    if join.extra_condition:
        analysis = analyze_extra_condition(
            join.extra_condition,
            left_table_ref=join.left_table_ref,
            right_table_ref=join.right_table_ref,
            dialect=dialect,
        )
        if analysis.unrecognized_qualifiers:
            bad = ", ".join(sorted(analysis.unrecognized_qualifiers))
            raise ValueError(
                f"extra_condition 包含无法识别的表别名 ({bad})，请使用 l/r 或完整表名限定列"
            )
        on_parts.append(f"({analysis.join_sql})")

    left_count_sql = f"SELECT COUNT(*) AS left_rows FROM {left_sub} AS l"
    joined_count_sql = (
        f"SELECT COUNT(*) AS joined_rows FROM {left_sub} AS l "
        f"LEFT JOIN {right_sub} AS r ON {' AND '.join(on_parts)}"
    )
    params_tuple = tuple(left_params)
    return left_count_sql, params_tuple, joined_count_sql, params_tuple


def evaluate_uniqueness_join_probe(
    *,
    join: JoinAsset,
    right_total_rows: int,
    right_null_key_rows: int,
    right_distinct_keys: int,
    duplicate_samples: Sequence[DuplicateKeySample] = (),
    left_total_rows: int | None = None,
    left_null_key_rows: int | None = None,
    left_distinct_keys: int | None = None,
    cross_source_fallback: bool = False,
) -> JoinProbeResult:
    """Evaluate key-uniqueness probe statistics against JoinAsset.cardinality."""
    right_non_null = max(0, right_total_rows - right_null_key_rows)
    right_unique = right_non_null == right_distinct_keys
    fanout_detected = not right_unique

    left_unique: bool | None = None
    probe_mode: JoinProbeMode = "right_uniqueness"
    if (
        left_total_rows is not None
        and left_null_key_rows is not None
        and left_distinct_keys is not None
    ):
        probe_mode = "both_uniqueness"
        left_non_null = max(0, left_total_rows - left_null_key_rows)
        left_unique = left_non_null == left_distinct_keys

    cardinality = join.cardinality
    if cardinality == "many_to_one":
        matches_declared = right_unique
        if matches_declared:
            msg = (
                f"右表关联键唯一（共 {right_total_rows} 行，去重键 {right_distinct_keys} 个），"
                "符合 many_to_one，不会放大左表行数"
            )
        else:
            msg = (
                f"右表关联键存在重复（非空 {right_non_null} 行 vs 去重键 "
                f"{right_distinct_keys} 个），"
                "与声明的 many_to_one 冲突且会导致左表行数翻倍；"
                "请核对是否写反左右表方向或漏配日期区间/状态过滤条件"
            )
    elif cardinality == "one_to_one":
        matches_declared = bool(right_unique and (left_unique is not False))
        if matches_declared:
            msg = "左右两表关联键均唯一，符合 one_to_one 声明"
        elif not right_unique and left_unique is False:
            msg = "左右两表关联键均存在重复值，与声明的 one_to_one 冲突且会导致连表行数翻倍"
        elif not right_unique:
            msg = (
                f"右表关联键存在重复（非空 {right_non_null} 行 vs 去重键 "
                f"{right_distinct_keys} 个），"
                "与声明的 one_to_one 冲突且会导致左表行数翻倍；请核对方向或改为 one_to_many"
            )
        else:
            msg = (
                "右表关联键唯一，但左表关联键存在重复值，不符合 one_to_one 声明"
                "（若业务上多行左表对应一行右表，请改为 many_to_one）"
            )
    else:
        matches_declared = True
        if fanout_detected:
            msg = (
                f"检测到右表关联键存在重复（与声明的 {cardinality} 一致），"
                "直接连表会放大左表行数，查指标时须先预聚合"
            )
        else:
            msg = f"右表关联键当前唯一（已声明为 {cardinality}）"

    if cross_source_fallback:
        msg += (
            "；跨数据源带跨表条件无法单库直连验证，已退回键唯一性测通，"
            "线上跨源连表请走 DuckDB 预聚合"
        )

    return JoinProbeResult(
        join_key=compute_asset_key(join),
        left_table_ref=join.left_table_ref,
        right_table_ref=join.right_table_ref,
        declared_cardinality=cardinality,
        probe_mode=probe_mode,
        right_total_rows=right_total_rows,
        right_distinct_keys=right_distinct_keys,
        right_null_key_rows=right_null_key_rows,
        right_key_unique=right_unique,
        left_total_rows=left_total_rows,
        left_distinct_keys=left_distinct_keys,
        left_null_key_rows=left_null_key_rows,
        left_key_unique=left_unique,
        fanout_detected=fanout_detected,
        matches_declared=matches_declared,
        duplicate_samples=tuple(duplicate_samples),
        message=msg,
    )


def evaluate_left_join_fanout_probe(
    *,
    join: JoinAsset,
    left_rows: int,
    joined_rows: int,
    partition_date: str | None,
    left_key_unique: bool | None = None,
) -> JoinProbeResult:
    """Evaluate 1-day LEFT JOIN row amplification against JoinAsset.cardinality."""
    fanout_detected = joined_rows > left_rows
    cardinality = join.cardinality
    date_label = f"分区 {partition_date}" if partition_date else "全表"

    if cardinality == "many_to_one":
        matches_declared = not fanout_detected
        if matches_declared:
            msg = (
                f"按 {date_label} 实测 LEFT JOIN 行数一致（{left_rows} -> {joined_rows}），"
                "无翻倍风险，符合 many_to_one"
            )
        else:
            msg = (
                f"按 {date_label} 实测 LEFT JOIN 行数被放大（{left_rows} -> {joined_rows}），"
                "与声明的 many_to_one 冲突；请检查跨表区间条件是否重叠或左右方向是否写反"
            )
    elif cardinality == "one_to_one":
        matches_declared = (not fanout_detected) and (left_key_unique is not False)
        if matches_declared:
            msg = (
                f"按 {date_label} 实测 LEFT JOIN 无翻倍（{left_rows} -> {joined_rows}）"
                "且左表键唯一，符合 one_to_one"
            )
        elif fanout_detected:
            msg = (
                f"按 {date_label} 实测 LEFT JOIN 行数被放大（{left_rows} -> {joined_rows}），"
                "与声明的 one_to_one 冲突；请检查跨表条件或基数声明"
            )
        else:
            msg = "左表关联键存在重复值，不符合 one_to_one 声明（可考虑改为 many_to_one）"
    else:
        matches_declared = True
        if fanout_detected:
            msg = (
                f"按 {date_label} 实测 LEFT JOIN 行数放大（{left_rows} -> {joined_rows}，"
                f"与声明 {cardinality} 一致），请勿直接未预聚合求和"
            )
        else:
            msg = (
                f"按 {date_label} 实测 LEFT JOIN 行数一致（{left_rows} -> {joined_rows}，"
                f"声明为 {cardinality}）"
            )

    return JoinProbeResult(
        join_key=compute_asset_key(join),
        left_table_ref=join.left_table_ref,
        right_table_ref=join.right_table_ref,
        declared_cardinality=cardinality,
        probe_mode="left_join_1d",
        left_total_rows=left_rows,
        left_key_unique=left_key_unique,
        joined_rows=joined_rows,
        partition_date=partition_date,
        fanout_detected=fanout_detected,
        matches_declared=matches_declared,
        message=msg,
    )


def _canonicalize_expr_sql(value: str | None) -> str:
    """Canonicalize an expression preserving string literal case sensitivity."""
    if value is None or not value.strip():
        return ""
    try:
        return parse_safe_expression(value).sql(dialect="doris", comments=False)
    except ValueError:
        return " ".join(value.strip().split())


def _canonicalize_query_sql(value: str | None) -> str:
    """Canonicalize a SELECT query preserving string literal case sensitivity."""
    if value is None or not value.strip():
        return ""
    try:
        return parse_safe_query(value).sql(dialect="doris", comments=False)
    except ValueError:
        return " ".join(value.strip().split())


def _route_calc_signature(route: MetricRoute) -> tuple[str, str, str]:
    return (
        route.table_ref,
        _canonicalize_expr_sql(route.expression),
        _canonicalize_expr_sql(route.filter),
    )


def metric_calc_signature(metric: MetricAsset) -> tuple[Any, ...]:
    """Canonical calculation signature ignoring pure display/synonym edits."""
    if isinstance(metric, SingleMetricAsset):
        return ("single", tuple(sorted(_route_calc_signature(r) for r in metric.routes)))
    return (
        "composite",
        tuple(sorted(metric.depends_on_tables)),
        tuple(sorted(metric.depends_on_metrics)),
        _canonicalize_query_sql(metric.reference_sql),
    )


def asset_definition_changed(
    asset_type: AssetType,
    asset_key: str,
    prev_package: ReleasePackage | None,
    new_package: ReleasePackage,
) -> bool:
    """Return True if a specific asset's SQL/calculation definition changed between two releases."""
    if prev_package is None:
        return True
    if asset_type is AssetType.METRIC:
        prev_m = {compute_asset_key(m): m for m in prev_package.metrics}.get(asset_key)
        new_m = {compute_asset_key(m): m for m in new_package.metrics}.get(asset_key)
        if prev_m is None or new_m is None:
            return True
        return metric_calc_signature(prev_m) != metric_calc_signature(new_m)
    if asset_type is AssetType.VERIFIED_QUERY:
        prev_v = {compute_asset_key(v): v for v in prev_package.verified_queries}.get(asset_key)
        new_v = {compute_asset_key(v): v for v in new_package.verified_queries}.get(asset_key)
        if prev_v is None or new_v is None:
            return True
        return _canonicalize_query_sql(prev_v.sql) != _canonicalize_query_sql(new_v.sql)
    if asset_type is AssetType.JOIN:
        prev_j = {compute_asset_key(j): j for j in prev_package.joins}.get(asset_key)
        new_j = {compute_asset_key(j): j for j in new_package.joins}.get(asset_key)
        if prev_j is None or new_j is None:
            return True
        return _canonicalize_expr_sql(prev_j.extra_condition) != _canonicalize_expr_sql(
            new_j.extra_condition
        )
    if asset_type is AssetType.TABLE:
        prev_t = {t.table_ref: t for t in prev_package.tables}.get(asset_key)
        new_t = {t.table_ref: t for t in new_package.tables}.get(asset_key)
        if prev_t is None or new_t is None:
            return True
        return _canonicalize_expr_sql(prev_t.default_filter) != _canonicalize_expr_sql(
            new_t.default_filter
        )
    if asset_type is AssetType.VALUE_ANCHOR:
        prev_a = {compute_asset_key(a): a for a in prev_package.value_anchors}.get(asset_key)
        new_a = {compute_asset_key(a): a for a in new_package.value_anchors}.get(asset_key)
        return prev_a is None or new_a is None or prev_a != new_a
    return False


def select_changed_metrics(
    edit_metrics: Sequence[MetricAsset],
    active_metrics: Sequence[MetricAsset] | None,
) -> tuple[list[tuple[MetricAsset, Literal["added", "modified"]]], int]:
    """Select only added or calculation-modified metrics compared to active_release."""
    sorted_edit = sorted(edit_metrics, key=lambda m: m.code)
    if active_metrics is None:
        return [(metric, "added") for metric in sorted_edit], 0

    active_by_code = {metric.code: metric for metric in active_metrics}
    changed: list[tuple[MetricAsset, Literal["added", "modified"]]] = []
    skipped = 0
    for metric in sorted_edit:
        previous = active_by_code.get(metric.code)
        if previous is None:
            changed.append((metric, "added"))
        elif metric_calc_signature(metric) != metric_calc_signature(previous):
            changed.append((metric, "modified"))
        else:
            skipped += 1
    return changed, skipped


def select_changed_routes(
    metric: SingleMetricAsset,
    active_metric: MetricAsset | None,
) -> list[MetricRoute]:
    """Return only added or modified routes for a single-table metric."""
    if not isinstance(active_metric, SingleMetricAsset):
        return list(metric.routes)
    old_sigs = {_route_calc_signature(route) for route in active_metric.routes}
    return [route for route in metric.routes if _route_calc_signature(route) not in old_sigs]


def build_metric_route_smoke_sql(
    table: TableAsset,
    route: MetricRoute,
    *,
    dialect: str = "doris",
    partition_date: str | None = None,
) -> tuple[str, tuple[Any, ...]]:
    """Build a 1-day partition smoke SQL query for a single-table metric route."""
    expr_sql = _rewrite_table_expression_sql(route.expression, table, "_dp_smoke", dialect=dialect)
    src = build_table_source_sql(table, dialect=dialect)
    where_parts: list[str] = []
    params: list[Any] = []
    if partition_date is not None and table.partition_column:
        q_part = quote_backtick(table.partition_column, "partition_column")
        where_parts.append(f"_dp_smoke.{q_part} = %s")
        params.append(partition_date)
    if table.default_filter:
        df_sql = _rewrite_table_expression_sql(
            table.default_filter, table, "_dp_smoke", dialect=dialect
        )
        where_parts.append(f"({df_sql})")
    if route.filter:
        where_parts.append(
            f"({_rewrite_table_expression_sql(route.filter, table, '_dp_smoke', dialect=dialect)})"
        )
    where_clause = f" WHERE {' AND '.join(where_parts)}" if where_parts else ""
    sql = (
        f"SELECT ({expr_sql}) AS metric_value, COUNT(*) AS row_count "
        f"FROM {src} AS _dp_smoke{where_clause}"
    )
    return sql, tuple(params)


def _split_top_level_comma(text: str) -> list[str]:
    parts: list[str] = []
    depth_paren = 0
    depth_angle = 0
    start = 0
    for idx, ch in enumerate(text):
        if ch == "(":
            depth_paren += 1
        elif ch == ")" and depth_paren > 0:
            depth_paren -= 1
        elif ch == "<":
            depth_angle += 1
        elif ch == ">" and depth_angle > 0:
            depth_angle -= 1
        elif ch == "," and depth_paren == 0 and depth_angle == 0:
            parts.append(text[start:idx].strip())
            start = idx + 1
    tail = text[start:].strip()
    if tail:
        parts.append(tail)
    return parts


def _parse_type_spec(raw_type: str) -> tuple[str, tuple[int, ...], str | None, bool]:
    cleaned = " ".join(raw_type.strip().casefold().split())
    is_unsigned = False
    if " unsigned" in cleaned:
        is_unsigned = True
        cleaned = cleaned.replace(" unsigned", "")
    for modifier in (" signed", " zerofill"):
        cleaned = cleaned.replace(modifier, "")
    match = _TYPE_SPEC_RE.match(cleaned)
    if not match:
        return cleaned, (), None, is_unsigned
    base = " ".join(match.group(1).split())
    base = _TYPE_ALIASES.get(base, base)
    dims: list[int] = []
    if match.group(2):
        for part in match.group(2).split(","):
            token = part.strip()
            if token.isdigit():
                dims.append(int(token))
    generic = match.group(3).strip() if match.group(3) else None
    return base, tuple(dims), generic, is_unsigned


def classify_physical_type(raw_type: str) -> str:
    """Map a SQL physical type string to one of numeric/string/temporal/boolean/complex/other."""
    base, _, _, _ = _parse_type_spec(raw_type)
    if base in _NUMERIC_TYPES:
        return "numeric"
    if base in _STRING_TYPES:
        return "string"
    if base in _TEMPORAL_TYPES:
        return "temporal"
    if base == "boolean":
        return "boolean"
    if base in _COMPLEX_TYPES:
        return "complex"
    return f"other:{base}"


def is_type_change_breaking(old_type: str, new_type: str) -> bool:
    """Return True if changing a physical column from old_type to new_type can break SQL/semantics.

    Cross-family changes and narrowing/precision loss return True; same-family safe widening
    (e.g. varchar(50)->varchar(255), int->bigint, decimal(18,2)->decimal(22,6), float->double)
    returns False.
    """
    old_base, old_dims, old_generic, old_unsigned = _parse_type_spec(old_type)
    new_base, new_dims, new_generic, new_unsigned = _parse_type_spec(new_type)
    if (old_base, old_dims, old_generic, old_unsigned) == (
        new_base,
        new_dims,
        new_generic,
        new_unsigned,
    ):
        return False

    old_family = classify_physical_type(old_type)
    new_family = classify_physical_type(new_type)
    if old_family != new_family:
        return True

    if old_family == "boolean":
        return False

    if old_family == "complex":
        if old_base != new_base:
            return True
        if bool(old_generic) != bool(new_generic):
            return True
        if old_generic and new_generic:
            old_parts = _split_top_level_comma(old_generic)
            new_parts = _split_top_level_comma(new_generic)
            if len(old_parts) != len(new_parts):
                return True
            for o_part, n_part in zip(old_parts, new_parts, strict=True):
                if old_base == "struct" and ":" in o_part and ":" in n_part:
                    o_name, o_sub = o_part.split(":", 1)
                    n_name, n_sub = n_part.split(":", 1)
                    if o_name.strip() != n_name.strip():
                        return True
                    if is_type_change_breaking(o_sub, n_sub):
                        return True
                elif is_type_change_breaking(o_part, n_part):
                    return True
        return False

    if old_family == "string":
        if new_base == "string":
            return False
        if old_base == "string":
            return True
        if old_dims and new_dims:
            return new_dims[0] < old_dims[0]
        return False

    if old_family == "temporal":
        if old_base == new_base:
            return False
        if old_base == "time" or new_base == "time":
            return True
        if old_base == "date" and new_base in ("datetime", "timestamp"):
            return False
        if old_base in ("datetime", "timestamp") and new_base in ("datetime", "timestamp"):
            return False
        return True

    if old_family == "numeric":
        if old_base in _INT_RANK and new_base in _INT_RANK:
            if _INT_RANK[new_base] < _INT_RANK[old_base]:
                return True
            if old_unsigned and not new_unsigned and _INT_RANK[new_base] == _INT_RANK[old_base]:
                return True
            return False
        if old_base in _INT_RANK and new_base == "decimal":
            if new_dims:
                new_scale = new_dims[1] if len(new_dims) >= 2 else 0
                new_int_digits = new_dims[0] - new_scale
                req_digits = _INT_MAX_DIGITS[(old_base, old_unsigned)]
                return new_int_digits < req_digits
            return False
        if old_base in _INT_RANK and new_base == "double":
            return False
        if old_base in _INT_RANK and new_base == "float":
            return _INT_RANK[old_base] > _INT_RANK["smallint"]
        if old_base == "float" and new_base in ("double", "decimal"):
            return False
        if old_base == "double" and new_base == "decimal":
            return False
        if old_base == "decimal" and new_base == "decimal":
            if old_dims and new_dims:
                old_scale = old_dims[1] if len(old_dims) >= 2 else 0
                new_scale = new_dims[1] if len(new_dims) >= 2 else 0
                old_int_digits = old_dims[0] - old_scale
                new_int_digits = new_dims[0] - new_scale
                return new_int_digits < old_int_digits or new_scale < old_scale
            return False
        return True

    return old_base != new_base


def extract_baseline_type_from_detail(detail: str) -> str | None:
    """Extract the pre-drift baseline type recorded in a column_type_changed issue detail."""
    match = _DRIFT_TYPE_DETAIL_RE.search(detail)
    return match.group(1).strip() if match else None


def is_schema_drift_db_error(
    *,
    error_code: int | None = None,
    error_message: str | None = None,
) -> bool:
    """Return True if a warehouse error code/message indicates Unknown column or missing table."""
    if error_code in _DRIFT_ERROR_CODES:
        return True
    if not error_message:
        return False
    lowered = error_message.casefold()
    return any(pattern in lowered for pattern in _DRIFT_ERROR_PATTERNS)


def detect_table_drifts(
    table_ref: str,
    baseline_columns: Sequence[PhysicalColumnInfo],
    live_columns: Sequence[PhysicalColumnInfo] | None,
) -> list[PhysicalColumnDrift]:
    """Compare baseline vs live physical columns and emit only breaking schema drift events."""
    if live_columns is None:
        return [PhysicalColumnDrift(table_ref=table_ref, drift_kind="table_missing")]

    live_by_name = {col.column_name.casefold(): col for col in live_columns}
    events: list[PhysicalColumnDrift] = []
    for old_col in baseline_columns:
        cf = old_col.column_name.casefold()
        live_col = live_by_name.get(cf)
        old_type = old_col.raw_type or old_col.data_type
        if live_col is None:
            events.append(
                PhysicalColumnDrift(
                    table_ref=table_ref,
                    drift_kind="column_dropped",
                    column_name=cf,
                    old_type=old_type,
                )
            )
            continue
        live_type = live_col.raw_type or live_col.data_type
        if is_type_change_breaking(old_type, live_type):
            events.append(
                PhysicalColumnDrift(
                    table_ref=table_ref,
                    drift_kind="column_type_changed",
                    column_name=cf,
                    old_type=old_type,
                    new_type=live_type,
                )
            )
    return events


def _table_node_matches_ref(table_node: exp.Table, table_ref: str) -> bool:
    _, target_db, target_short = split_table_ref_parts(table_ref)
    if table_node.name.casefold() != target_short.casefold():
        return False
    db_parts = [part.casefold() for part in (table_node.catalog, table_node.db) if part]
    if not db_parts:
        return True
    return target_db is not None and ".".join(db_parts) == target_db.casefold()


def query_references_table(sql: str, table_ref: str) -> bool:
    """Return True if a SQL query references table_ref (ignoring CTE names)."""
    _, target_db, target_short = split_table_ref_parts(table_ref)
    target_db_cf = target_db.casefold() if target_db else None
    target_short_cf = target_short.casefold()
    for ref_db, ref_name in extract_table_refs(sql):
        if ref_name != target_short_cf:
            continue
        if ref_db is None or ref_db == target_db_cf:
            return True
    return False


def _is_select_output_alias_ref(
    col: exp.Column,
    select_expr: object,
    output_aliases: frozenset[str],
) -> bool:
    if not col.name or col.table or col.name.casefold() not in output_aliases:
        return False
    ancestor = col.find_ancestor(exp.Order, exp.Group, exp.Having)
    if ancestor is None:
        return False
    return ancestor.parent is select_expr or ancestor.find_ancestor(exp.Select) is select_expr


def extract_query_columns_for_table(
    sql: str,
    table_ref: str,
    *,
    strict_only: bool = False,
) -> set[str]:
    """Scope-aware extraction of columns referenced on table_ref in a SQL query.

    Uses sqlglot Scope analysis so columns in unrelated CTEs, subqueries, and SELECT
    output aliases (ORDER BY / GROUP BY / HAVING) are never misattributed to table_ref.
    When `strict_only=True`, unqualified columns inside multi-source SELECT scopes are
    omitted to avoid false positives when inferring dropped columns.
    """
    try:
        root = parse_safe_query(sql)
    except ValueError:
        return set()

    root_scope = build_scope(root)
    if root_scope is None:
        return set()

    _, target_db, target_short = split_table_ref_parts(table_ref)
    target_db_cf = target_db.casefold() if target_db else None
    target_short_cf = target_short.casefold()

    found: set[str] = set()
    for scope in root_scope.traverse():
        target_aliases: set[str] = set()
        other_aliases: set[str] = set()
        for alias, (_node, source) in scope.selected_sources.items():
            alias_cf = alias.casefold()
            if isinstance(source, exp.Table) and _table_node_matches_ref(source, table_ref):
                target_aliases.add(alias_cf)
                target_aliases.add(source.name.casefold())
            else:
                other_aliases.add(alias_cf)
                if isinstance(source, exp.Table) and source.name:
                    other_aliases.add(source.name.casefold())

        if not target_aliases:
            continue

        output_aliases: frozenset[str] = frozenset()
        if isinstance(scope.expression, exp.Select):
            output_aliases = frozenset(
                expr.alias.casefold()
                for expr in scope.expression.expressions
                if isinstance(expr, exp.Alias) and expr.alias
            )

        for col in scope.columns:
            if not col.name:
                continue
            db_parts = [part.casefold() for part in (col.catalog, col.db) if part]
            if db_parts:
                if (
                    ".".join(db_parts) == target_db_cf
                    and col.table
                    and col.table.casefold() == target_short_cf
                ):
                    found.add(col.name.casefold())
                continue
            if col.table:
                if col.table.casefold() in target_aliases:
                    found.add(col.name.casefold())
                continue
            if _is_select_output_alias_ref(col, scope.expression, output_aliases):
                continue
            if not other_aliases or not strict_only:
                found.add(col.name.casefold())
    return found


def _format_drift_reason(event: PhysicalColumnDrift, *, suffix: str = "") -> str:
    if event.drift_kind == "table_missing":
        base = f"物理表 {event.table_ref} 在数仓中已不存在"
    elif event.drift_kind == "column_dropped":
        base = f"物理列 {event.table_ref}.{event.column_name} 已从数仓删除"
    else:
        base = (
            f"物理列 {event.table_ref}.{event.column_name} 类型发生不兼容变更 "
            f"({event.old_type} -> {event.new_type})"
        )
    return f"{base}（{suffix}）" if suffix else base


def _route_referenced_columns(route: MetricRoute) -> set[str]:
    cols = {dim.casefold() for dim in route.dimensions}
    try:
        cols.update(
            extract_single_table_columns(parse_safe_expression(route.expression), route.table_ref)
        )
    except ValueError:
        pass
    if route.filter:
        try:
            cols.update(
                extract_single_table_columns(parse_safe_expression(route.filter), route.table_ref)
            )
        except ValueError:
            pass
    return cols


def find_drifted_release_assets(
    package: ReleasePackage,
    drift_events: Sequence[PhysicalColumnDrift],
) -> list[DriftedAssetImpact]:
    """Trace column-level schema drift impacts across a published ReleasePackage.

    Healthy sibling metrics on the same table that do not reference the drifted column
    are never flagged.
    """
    if not drift_events:
        return []

    domain_code = package.domain.code
    pkg_tables = {table.table_ref: table for table in package.tables}
    events_by_table: dict[str, list[PhysicalColumnDrift]] = {}
    for event in drift_events:
        if event.table_ref in pkg_tables:
            norm_event = (
                PhysicalColumnDrift(
                    table_ref=event.table_ref,
                    drift_kind=event.drift_kind,
                    column_name=event.column_name.casefold() if event.column_name else None,
                    old_type=event.old_type,
                    new_type=event.new_type,
                )
                if event.column_name
                else event
            )
            events_by_table.setdefault(event.table_ref, []).append(norm_event)
    if not events_by_table:
        return []

    impacts: dict[tuple[AssetType, str, str, str | None], DriftedAssetImpact] = {}

    def _record(
        *,
        impact_domain: str | None,
        asset_type: AssetType,
        asset_key: str,
        event: PhysicalColumnDrift,
        suffix: str = "",
    ) -> None:
        norm_col = event.column_name.casefold() if event.column_name else None
        key = (asset_type, asset_key, event.table_ref, norm_col)
        if key not in impacts:
            impacts[key] = DriftedAssetImpact(
                domain_code=impact_domain,
                asset_type=asset_type,
                asset_key=asset_key,
                table_ref=event.table_ref,
                column_name=norm_col,
                drift_kind=event.drift_kind,
                detail=_format_drift_reason(event, suffix=suffix),
            )

    # 1. TableAsset itself (missing table, or dropped/changed column used in table default_filter).
    for table_ref, table_events in events_by_table.items():
        table = pkg_tables[table_ref]
        default_filter_cols: set[str] = set()
        if table.default_filter:
            try:
                default_filter_cols = extract_single_table_columns(
                    parse_safe_expression(table.default_filter), table_ref
                )
            except ValueError:
                default_filter_cols = set()
        for event in table_events:
            if event.drift_kind == "table_missing":
                _record(
                    impact_domain=None,
                    asset_type=AssetType.TABLE,
                    asset_key=table_ref,
                    event=event,
                )
            elif event.column_name and event.column_name in default_filter_cols:
                _record(
                    impact_domain=None,
                    asset_type=AssetType.TABLE,
                    asset_key=table_ref,
                    event=event,
                    suffix="表默认过滤条件引用了该列",
                )

    # 2. Single metrics & direct composite metric SQL/table dependencies.
    metric_events: dict[str, list[PhysicalColumnDrift]] = {}
    composite_metrics: list[CompositeMetricAsset] = []

    for metric in package.metrics:
        m_key = compute_asset_key(metric)
        if isinstance(metric, SingleMetricAsset):
            for route in metric.routes:
                route_events = events_by_table.get(route.table_ref)
                if not route_events:
                    continue
                route_cols = _route_referenced_columns(route)
                for event in route_events:
                    if event.drift_kind == "table_missing" or (
                        event.column_name is not None and event.column_name in route_cols
                    ):
                        _record(
                            impact_domain=domain_code,
                            asset_type=AssetType.METRIC,
                            asset_key=m_key,
                            event=event,
                            suffix=f"影响指标 {metric.code}",
                        )
                        metric_events.setdefault(metric.code, []).append(event)
        else:
            composite_metrics.append(metric)
            for table_ref, table_events in events_by_table.items():
                ref_cols = extract_query_columns_for_table(metric.reference_sql, table_ref)
                touches_table = table_ref in metric.depends_on_tables or query_references_table(
                    metric.reference_sql, table_ref
                )
                for event in table_events:
                    if event.drift_kind == "table_missing" and touches_table:
                        _record(
                            impact_domain=domain_code,
                            asset_type=AssetType.METRIC,
                            asset_key=m_key,
                            event=event,
                            suffix=f"影响复合指标 {metric.code}",
                        )
                        metric_events.setdefault(metric.code, []).append(event)
                    elif event.column_name is not None and event.column_name in ref_cols:
                        _record(
                            impact_domain=domain_code,
                            asset_type=AssetType.METRIC,
                            asset_key=m_key,
                            event=event,
                            suffix=f"影响复合指标 {metric.code} 参考 SQL",
                        )
                        metric_events.setdefault(metric.code, []).append(event)

    # 3. Propagate metric drift transitively to downstream composite metrics (cycle-safe BFS).
    dependents: dict[str, list[CompositeMetricAsset]] = {}
    for comp in composite_metrics:
        for upstream in comp.depends_on_metrics:
            dependents.setdefault(upstream, []).append(comp)

    queue: deque[tuple[str, PhysicalColumnDrift]] = deque(
        (code, ev) for code, evs in metric_events.items() for ev in evs
    )
    seen_prop: set[tuple[str, str, str | None, DriftKind]] = set()
    while queue:
        upstream_code, event = queue.popleft()
        for comp in dependents.get(upstream_code, ()):
            prop_key = (comp.code, event.table_ref, event.column_name, event.drift_kind)
            if prop_key in seen_prop:
                continue
            seen_prop.add(prop_key)
            _record(
                impact_domain=domain_code,
                asset_type=AssetType.METRIC,
                asset_key=compute_asset_key(comp),
                event=event,
                suffix=f"复合指标 {comp.code} 依赖受损指标 {upstream_code}",
            )
            queue.append((comp.code, event))

    # 4. JoinAsset edges.
    for join in package.joins:
        join_key = compute_asset_key(join)
        extra_left_cols: frozenset[str] = frozenset()
        extra_right_cols: frozenset[str] = frozenset()
        if join.extra_condition:
            try:
                analyzed = analyze_extra_condition(
                    join.extra_condition,
                    left_table_ref=join.left_table_ref,
                    right_table_ref=join.right_table_ref,
                )
                extra_left_cols = analyzed.left_columns
                extra_right_cols = analyzed.right_columns
            except ValueError:
                pass

        left_join_cols = {c.left_column.casefold() for c in join.on} | set(extra_left_cols)
        right_join_cols = {c.right_column.casefold() for c in join.on} | set(extra_right_cols)

        for event in events_by_table.get(join.left_table_ref, ()):
            if event.drift_kind == "table_missing" or (
                event.column_name is not None and event.column_name in left_join_cols
            ):
                _record(
                    impact_domain=join.scope,
                    asset_type=AssetType.JOIN,
                    asset_key=join_key,
                    event=event,
                    suffix="影响关联边左表条件",
                )
        for event in events_by_table.get(join.right_table_ref, ()):
            if event.drift_kind == "table_missing" or (
                event.column_name is not None and event.column_name in right_join_cols
            ):
                _record(
                    impact_domain=join.scope,
                    asset_type=AssetType.JOIN,
                    asset_key=join_key,
                    event=event,
                    suffix="影响关联边右表条件",
                )

    # 5. ValueAnchorAsset code dictionaries.
    for anchor in package.value_anchors:
        for event in events_by_table.get(anchor.table_ref, ()):
            if event.drift_kind == "table_missing" or (
                event.column_name is not None and event.column_name == anchor.column_name.casefold()
            ):
                _record(
                    impact_domain=None,
                    asset_type=AssetType.VALUE_ANCHOR,
                    asset_key=compute_asset_key(anchor),
                    event=event,
                    suffix="影响编码字典列",
                )

    # 6. VerifiedQueryAsset golden SQL cases.
    for vq in package.verified_queries:
        vq_key = compute_asset_key(vq)
        for table_ref, table_events in events_by_table.items():
            vq_cols = extract_query_columns_for_table(vq.sql, table_ref)
            touches_table = query_references_table(vq.sql, table_ref)
            for event in table_events:
                if event.drift_kind == "table_missing" and touches_table:
                    _record(
                        impact_domain=domain_code,
                        asset_type=AssetType.VERIFIED_QUERY,
                        asset_key=vq_key,
                        event=event,
                        suffix=f"影响黄金案例 {vq.code}",
                    )
                elif event.column_name is not None and event.column_name in vq_cols:
                    _record(
                        impact_domain=domain_code,
                        asset_type=AssetType.VERIFIED_QUERY,
                        asset_key=vq_key,
                        event=event,
                        suffix=f"影响黄金案例 {vq.code}",
                    )

    return sorted(
        impacts.values(),
        key=lambda item: (
            item.domain_code or "",
            item.asset_type.value,
            item.asset_key,
            item.table_ref,
            item.column_name or "",
        ),
    )


def detect_missing_release_columns(
    package: ReleasePackage,
    table_columns_map: Mapping[str, Sequence[PhysicalColumnInfo] | None],
) -> list[PhysicalColumnDrift]:
    """Derive missing-table / dropped-column drifts for a ReleasePackage against known tables.

    Only physical tables present in `table_columns_map` are evaluated (untracked tables are
    skipped), and only unambiguously bound column references are flagged to avoid false
    positives on CTEs, subqueries, output aliases, or unqualified multi-table expressions.
    """
    live_name_sets: dict[str, set[str] | None] = {
        ref: (
            None if cols is None or len(cols) == 0 else {col.column_name.casefold() for col in cols}
        )
        for ref, cols in table_columns_map.items()
    }
    events: dict[tuple[str, DriftKind, str | None], PhysicalColumnDrift] = {}

    for table in package.tables:
        if table.view_sql is not None:
            continue
        table_ref = table.table_ref
        if table_ref not in live_name_sets:
            continue
        live_names = live_name_sets[table_ref]
        if live_names is None:
            events[(table_ref, "table_missing", None)] = PhysicalColumnDrift(
                table_ref=table_ref, drift_kind="table_missing"
            )
            continue

        referenced: set[str] = set()
        if table.default_filter:
            try:
                referenced.update(
                    extract_single_table_columns(
                        parse_safe_expression(table.default_filter), table_ref
                    )
                )
            except ValueError:
                pass
        for metric in package.metrics:
            if isinstance(metric, SingleMetricAsset):
                for route in metric.routes:
                    if route.table_ref == table_ref:
                        referenced.update(_route_referenced_columns(route))
            else:
                referenced.update(
                    extract_query_columns_for_table(
                        metric.reference_sql, table_ref, strict_only=True
                    )
                )
        for join in package.joins:
            if join.left_table_ref == table_ref:
                referenced.update(c.left_column.casefold() for c in join.on)
            if join.right_table_ref == table_ref:
                referenced.update(c.right_column.casefold() for c in join.on)
            if join.extra_condition and table_ref in (join.left_table_ref, join.right_table_ref):
                try:
                    analyzed = analyze_extra_condition(
                        join.extra_condition,
                        left_table_ref=join.left_table_ref,
                        right_table_ref=join.right_table_ref,
                    )
                    if join.left_table_ref == table_ref:
                        referenced.update(analyzed.left_strict_columns)
                    if join.right_table_ref == table_ref:
                        referenced.update(analyzed.right_strict_columns)
                    if analyzed.ambiguous_columns:
                        other_ref = (
                            join.right_table_ref
                            if table_ref == join.left_table_ref
                            else join.left_table_ref
                        )
                        other_names = live_name_sets.get(other_ref)
                        if other_names is not None:
                            for amb in analyzed.ambiguous_columns:
                                if amb not in live_names and amb not in other_names:
                                    referenced.add(amb)
                except ValueError:
                    pass
        for anchor in package.value_anchors:
            if anchor.table_ref == table_ref:
                referenced.add(anchor.column_name.casefold())
        for vq in package.verified_queries:
            referenced.update(extract_query_columns_for_table(vq.sql, table_ref, strict_only=True))

        for col_cf in sorted(referenced):
            if col_cf not in live_names:
                events[(table_ref, "column_dropped", col_cf)] = PhysicalColumnDrift(
                    table_ref=table_ref,
                    drift_kind="column_dropped",
                    column_name=col_cf,
                )

    return list(events.values())
