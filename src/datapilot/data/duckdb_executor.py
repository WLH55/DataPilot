"""Ephemeral :memory: DuckDB physical sandbox with 4 guardrails and 3-layer column lineage.

Strict architectural invariant:
- Lives exclusively inside `src/datapilot/data/`; never imported by `src/datapilot/agent/`.
- Every call opens a fresh `:memory:` connection, registers ONLY whitelisted PyArrow tables,
  locks down external I/O and configuration, enforces a watchdog `conn.interrupt()` timeout,
  and closes the connection in `finally`.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import duckdb
import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import Scope, build_scope

from datapilot.core.contracts import (
    DUCKDB_MEMORY_LIMIT_RE,
    Additivity,
    ColumnDisplayMeta,
    DataObjectMeta,
    GuardrailLane,
    check_object_invalidation_reason,
)
from datapilot.data.guardrails._ast_common import (
    _collect_own_select_columns,
    _parse_numeric_literal,
    _projection_output_name,
    _strip_alias_and_parens,
    _unwrap_parens,
)
from datapilot.data.guardrails._gate_readonly import has_executable_comment_or_hint
from datapilot.data.guardrails.models import (
    GuardedQueryResult,
    GuardrailContext,
    GuardrailViolation,
)
from datapilot.data.guardrails.sql_guardrail import apply_top_level_limit_clamp
from datapilot.data.guardrails.translator import (
    _format_header_name,
    classify_column_meta,
    format_cell_display,
)
from datapilot.data.parquet_store import ParquetStore
from datapilot.observability import get_logger

__all__ = ["DuckDbExecutor"]

logger = get_logger(__name__)

_ALLOWED_ROOT_NODES = (exp.Select, exp.Union, exp.Subquery)
_FORBIDDEN_NODE_NAMES = (
    "Alter",
    "Attach",
    "Cache",
    "Call",
    "Command",
    "Commit",
    "Copy",
    "Create",
    "Delete",
    "Describe",
    "Detach",
    "Drop",
    "Export",
    "Grant",
    "Hint",
    "Import",
    "Insert",
    "Install",
    "Into",
    "LoadData",
    "Lock",
    "Merge",
    "Parameter",
    "Placeholder",
    "Pragma",
    "PropertyEQ",
    "ReadCSV",
    "ReadParquet",
    "Revoke",
    "Rollback",
    "SessionParameter",
    "Set",
    "SetItem",
    "Show",
    "Transaction",
    "TruncateTable",
    "Update",
    "Use",
)
_FORBIDDEN_AST_NODES: tuple[type[exp.Expr], ...] = tuple(
    cls for name in _FORBIDDEN_NODE_NAMES if (cls := getattr(exp, name, None)) is not None
)
_FORBIDDEN_FUNCTIONS = frozenset(
    {
        "current_setting",
        "delta_scan",
        "duckdb_databases",
        "duckdb_extensions",
        "duckdb_secrets",
        "duckdb_settings",
        "getenv",
        "glob",
        "httpfs",
        "iceberg_scan",
        "load_file",
        "mysql_attach",
        "mysql_scan",
        "parquet_file_metadata",
        "parquet_metadata",
        "parquet_scan",
        "parquet_schema",
        "pg_read_file",
        "postgres_attach",
        "postgres_scan",
        "read_blob",
        "read_csv",
        "read_csv_auto",
        "read_json",
        "read_json_auto",
        "read_ndjson",
        "read_ndjson_auto",
        "read_parquet",
        "read_text",
        "shell",
        "sqlite_attach",
        "sqlite_scan",
        "system",
    }
)


@dataclass(frozen=True, slots=True)
class _DuckColInfo:
    name: str
    upstream_meta: ColumnDisplayMeta | None = None
    referenced_metas: tuple[ColumnDisplayMeta, ...] = ()
    is_masked: bool = False
    additivity: Additivity | None = None
    inferred_data_type: str | None = None


@dataclass(frozen=True, slots=True)
class _DuckScopeOut:
    columns: dict[str, _DuckColInfo]
    ordered_cols: tuple[_DuckColInfo, ...]


def _validate_duckdb_readonly_ast(
    sql: str,
) -> tuple[exp.Expr | None, list[GuardrailViolation]]:
    cleaned = sql.strip().rstrip(";").strip()
    if not cleaned:
        return None, [
            GuardrailViolation(
                code="duckdb_empty_sql",
                gate="duckdb_gate_1_readonly",
                message="DuckDB SQL 不能为空",
            )
        ]
    if has_executable_comment_or_hint(cleaned):
        return None, [
            GuardrailViolation(
                code="duckdb_comment_or_hint_forbidden",
                gate="duckdb_gate_1_readonly",
                message="DuckDB SQL 禁止可执行注释或优化器 Hint",
            )
        ]
    try:
        statements = [stmt for stmt in sqlglot.parse(cleaned, read="duckdb") if stmt is not None]
    except SqlglotError as exc:
        return None, [
            GuardrailViolation(
                code="duckdb_syntax_error",
                gate="duckdb_gate_1_readonly",
                message=f"DuckDB SQL 语法解析失败: {exc}",
            )
        ]
    if len(statements) != 1:
        return None, [
            GuardrailViolation(
                code="duckdb_multiple_statements_forbidden",
                gate="duckdb_gate_1_readonly",
                message="DuckDB 仅允许单条只读 SELECT / WITH / UNION 查询，禁止多语句拼接",
            )
        ]
    root = statements[0]
    while (
        isinstance(root, exp.Subquery)
        and root.this is not None
        and not root.args.get("order")
        and not root.args.get("limit")
        and not root.args.get("offset")
    ):
        root = root.this
    if not isinstance(root, _ALLOWED_ROOT_NODES):
        return None, [
            GuardrailViolation(
                code="duckdb_non_readonly_statement",
                gate="duckdb_gate_1_readonly",
                message=f"DuckDB 仅允许只读 SELECT/UNION 查询，禁止语句类型: {type(root).__name__}",
            )
        ]

    for node in root.walk():
        if isinstance(node, _FORBIDDEN_AST_NODES):
            return None, [
                GuardrailViolation(
                    code="duckdb_forbidden_construct",
                    gate="duckdb_gate_1_readonly",
                    message=f"DuckDB 沙箱禁止语句或语法节点: {type(node).__name__}",
                )
            ]
        if isinstance(node, exp.With) and node.args.get("recursive"):
            return None, [
                GuardrailViolation(
                    code="duckdb_recursive_cte_forbidden",
                    gate="duckdb_gate_1_readonly",
                    message="DuckDB 沙箱禁止 WITH RECURSIVE 递归查询",
                )
            ]
        if isinstance(node, exp.Table):
            if isinstance(node.this, (exp.Func, exp.Anonymous, exp.Literal)):
                return None, [
                    GuardrailViolation(
                        code="duckdb_external_table_source_forbidden",
                        gate="duckdb_gate_1_readonly",
                        message="DuckDB 沙箱禁止通过表值函数或文件路径字符串读取外部数据源",
                    )
                ]
        if isinstance(node, exp.Anonymous) and node.name.casefold() in _FORBIDDEN_FUNCTIONS:
            return None, [
                GuardrailViolation(
                    code="duckdb_forbidden_function",
                    gate="duckdb_gate_1_readonly",
                    message=f"DuckDB 沙箱禁止调用外部 I/O 或系统函数: {node.name}",
                )
            ]
        if isinstance(node, exp.Func) and node.sql_name().casefold() in _FORBIDDEN_FUNCTIONS:
            return None, [
                GuardrailViolation(
                    code="duckdb_forbidden_function",
                    gate="duckdb_gate_1_readonly",
                    message=f"DuckDB 沙箱禁止调用外部 I/O 或系统函数: {node.sql_name()}",
                )
            ]
    return root, []


def _infer_duck_additivity(
    expr: exp.Expr | None,
    col_resolver: Mapping[int, _DuckColInfo],
) -> Additivity | None:
    if expr is None:
        return None
    node = _strip_alias_and_parens(expr)
    if isinstance(node, exp.Window):
        return None
    if isinstance(node, exp.Column) and id(node) in col_resolver:
        return col_resolver[id(node)].additivity
    if isinstance(node, (exp.Round, exp.Cast, exp.TryCast, exp.Neg, exp.Nullif)):
        return _infer_duck_additivity(node.this, col_resolver)
    if isinstance(node, exp.Coalesce):
        args: list[exp.Expr] = []
        if node.this is not None:
            args.append(node.this)
        args.extend(node.expressions)
        inferred: set[Additivity | None] = set()
        has_nonzero_lit = False
        for arg in args:
            inner_a = _unwrap_parens(arg)
            if isinstance(inner_a, exp.Null):
                continue
            lit = _parse_numeric_literal(inner_a)
            if lit is not None:
                if lit != 0.0:
                    has_nonzero_lit = True
                continue
            inferred.add(_infer_duck_additivity(inner_a, col_resolver))
        if len(inferred) == 1:
            only = next(iter(inferred))
            if only == "additive" and has_nonzero_lit:
                return None
            return only
        return None
    if isinstance(node, exp.Avg):
        return "non_additive"
    if isinstance(node, exp.Count):
        return "non_additive" if isinstance(node.this, exp.Distinct) else "additive"
    if isinstance(node, exp.Sum):
        return "additive" if _infer_duck_additivity(node.this, col_resolver) == "additive" else None
    if isinstance(node, (exp.Div, exp.IntDiv)):
        denom_lit = _parse_numeric_literal(node.expression)
        if denom_lit is not None and denom_lit != 0.0:
            return _infer_duck_additivity(node.this, col_resolver)
        return "non_additive"
    if isinstance(node, exp.Mul):
        l_lit = _parse_numeric_literal(node.this)
        r_lit = _parse_numeric_literal(node.expression)
        if l_lit is not None and r_lit is None and l_lit != 0.0:
            return _infer_duck_additivity(node.expression, col_resolver)
        if r_lit is not None and l_lit is None and r_lit != 0.0:
            return _infer_duck_additivity(node.this, col_resolver)
        return None
    if isinstance(node, (exp.Add, exp.Sub)):
        l_lit = _parse_numeric_literal(node.this)
        r_lit = _parse_numeric_literal(node.expression)
        l_add = None if l_lit is not None else _infer_duck_additivity(node.this, col_resolver)
        r_add = None if r_lit is not None else _infer_duck_additivity(node.expression, col_resolver)
        if l_lit is None and r_lit is None:
            return "additive" if (l_add == "additive" and r_add == "additive") else None
        if l_lit is not None and r_lit is None:
            if r_add == "non_additive":
                return "non_additive"
            return "additive" if (l_lit == 0.0 and r_add == "additive") else None
        if r_lit is not None and l_lit is None:
            if l_add == "non_additive":
                return "non_additive"
            return "additive" if (r_lit == 0.0 and l_add == "additive") else None
    return None


def _infer_duck_sql_data_type(expr: exp.Expr | None) -> str | None:
    if expr is None:
        return None
    node = _strip_alias_and_parens(expr)
    if isinstance(node, (exp.Cast, exp.TryCast)) and node.to is not None:
        return node.to.sql(dialect="duckdb")
    if isinstance(node, (exp.Round, exp.Abs, exp.Neg, exp.Nullif)):
        inner = _infer_duck_sql_data_type(node.this)
        return inner or ("double" if isinstance(node, (exp.Round, exp.Abs, exp.Neg)) else None)
    if isinstance(node, (exp.Div, exp.IntDiv, exp.Mul, exp.Add, exp.Sub, exp.Sum, exp.Avg)):
        return "double"
    if isinstance(node, exp.Count):
        return "bigint"
    if isinstance(
        node,
        (
            exp.DateTrunc,
            exp.DateAdd,
            exp.DateSub,
            exp.Date,
            exp.StrToDate,
            exp.CurrentDate,
            exp.CurrentTimestamp,
        ),
    ):
        return "date"
    if isinstance(node, (exp.Concat, exp.Lower, exp.Upper, exp.Substring, exp.Trim)):
        return "varchar"
    if isinstance(
        node,
        (exp.Boolean, exp.And, exp.Or, exp.Not, exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE),
    ):
        return "boolean"
    return None


def _resolve_duck_col(
    col: exp.Column,
    bound_sources: Mapping[str, dict[str, _DuckColInfo]],
    parent_chain: Sequence[Mapping[str, dict[str, _DuckColInfo]]],
) -> _DuckColInfo | None:
    col_cf = col.name.casefold()
    qual = (col.table or "").strip().casefold()
    if qual:
        for smap in (bound_sources, *parent_chain):
            if qual in smap and col_cf in smap[qual]:
                return smap[qual][col_cf]
        return None
    for smap in (bound_sources, *parent_chain):
        matches = [cols[col_cf] for cols in smap.values() if col_cf in cols]
        if len(matches) == 1:
            return matches[0]
    return None


def _collect_referenced_duck_cols(
    expr: exp.Expr,
    col_resolver: Mapping[int, _DuckColInfo],
) -> list[_DuckColInfo]:
    out: list[_DuckColInfo] = []
    for node in expr.walk(
        prune=lambda n: n is not expr and isinstance(n, (exp.Select, exp.Subquery, exp.Union))
    ):
        if isinstance(node, exp.Column) and id(node) in col_resolver:
            out.append(col_resolver[id(node)])
    return out


def _unwrap_single_col_passthrough(
    expr: exp.Expr,
    col_resolver: Mapping[int, _DuckColInfo],
) -> tuple[_DuckColInfo | None, bool]:
    """Return (col_info, is_agg_passthrough) for direct col or single-col SUM/MIN/MAX."""
    inner = _strip_alias_and_parens(expr)
    if isinstance(inner, exp.Column) and id(inner) in col_resolver:
        return col_resolver[id(inner)], False
    if isinstance(inner, (exp.Sum, exp.Min, exp.Max)):
        arg = _strip_alias_and_parens(inner.this) if inner.this is not None else None
        if isinstance(arg, exp.Column) and id(arg) in col_resolver:
            return col_resolver[id(arg)], True
    if isinstance(inner, exp.Coalesce):
        args: list[exp.Expr] = []
        if inner.this is not None:
            args.append(inner.this)
        args.extend(inner.expressions)
        col_candidates: list[tuple[_DuckColInfo, bool]] = []
        for a in args:
            ua = _unwrap_parens(a)
            if isinstance(ua, exp.Null) or _parse_numeric_literal(ua) == 0.0:
                continue
            cand, is_agg = _unwrap_single_col_passthrough(ua, col_resolver)
            if cand is None:
                return None, False
            col_candidates.append((cand, is_agg))
        if len(col_candidates) == 1:
            return col_candidates[0]
    return None, False


def _prune_nested_select(root_expr: exp.Expr) -> Any:
    def _prune(node: exp.Expr) -> bool:
        return node is not root_expr and isinstance(node, (exp.Select, exp.Subquery, exp.Union))

    return _prune


class DuckDbExecutor:
    """Ephemeral :memory: DuckDB executor enforcing 4 guardrails and 3-layer lineage."""

    def __init__(
        self,
        *,
        memory_limit: str = "512MB",
        threads: int = 2,
        timeout_seconds: float = 10.0,
    ) -> None:
        cleaned_mem = memory_limit.strip()
        if not DUCKDB_MEMORY_LIMIT_RE.match(cleaned_mem):
            raise ValueError(f"非法 DuckDB memory_limit 配置: {memory_limit!r}")
        if threads < 1 or threads > 16:
            raise ValueError("DuckDB threads 必须在 1 到 16 之间")
        if timeout_seconds <= 0.0:
            raise ValueError("DuckDB timeout_seconds 必须大于 0")
        self._memory_limit = cleaned_mem
        self._threads = threads
        self._timeout_seconds = timeout_seconds

    async def execute(
        self,
        sql: str,
        *,
        session_id: str,
        available_objects: Mapping[str, DataObjectMeta],
        parquet_store: ParquetStore,
        current_access_scope_hash: str,
        current_watermarks: Mapping[str, str | None],
        guardrail_context: GuardrailContext,
        column_labels: Mapping[str, str] | None = None,
        max_rows: int = 10_000,
        preview_limit: int = 40,
        now_utc: datetime | None = None,
    ) -> GuardedQueryResult:
        """Validate, execute in locked :memory: DuckDB sandbox, and return lineage-rich result."""
        started = time.perf_counter()

        def _blocked(viols: Sequence[GuardrailViolation]) -> GuardedQueryResult:
            err_msg = "; ".join(v.message for v in viols)
            logger.warning(
                "duckdb.blocked",
                violations=[v.code for v in viols],
                error=err_msg,
                sql=sql,
                duration_ms=round((time.perf_counter() - started) * 1000.0, 2),
            )
            return GuardedQueryResult(
                status="blocked",
                original_sql=sql,
                violations=tuple(viols),
                error_message=err_msg,
            )

        now = now_utc if now_utc is not None else datetime.now(UTC)
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)

        # Guardrail 1: Read-only DuckDB AST validation.
        root, readonly_violations = _validate_duckdb_readonly_ast(sql)
        if readonly_violations or root is None:
            return _blocked(readonly_violations)

        root_scope = build_scope(root)
        if root_scope is None:
            v = GuardrailViolation(
                code="duckdb_scope_build_failed",
                gate="duckdb_gate_1_readonly",
                message="无法解析 DuckDB SQL 作用域，请检查语法结构",
            )
            return _blocked((v,))

        # Guardrail 2 + Guardrail 4 + Bottom-up AST column lineage.
        available_by_cf: dict[str, tuple[str, DataObjectMeta]] = {
            k.casefold(): (k, v) for k, v in available_objects.items()
        }
        violations: list[GuardrailViolation] = []
        referenced_obj_ids: list[str] = []
        referenced_obj_seen: set[str] = set()
        scope_outputs: dict[int, _DuckScopeOut] = {}
        scope_bound_maps: dict[int, dict[str, dict[str, _DuckColInfo]]] = {}

        for scope in root_scope.traverse():
            expr = scope.expression
            if isinstance(expr, exp.Union):
                branch_outs = [
                    scope_outputs[id(sub)]
                    for sub in scope.set_operation_scopes
                    if id(sub) in scope_outputs
                ]
                if not branch_outs:
                    scope_outputs[id(scope)] = _DuckScopeOut(columns={}, ordered_cols=())
                    continue
                first = branch_outs[0]
                merged_ordered: list[_DuckColInfo] = []
                merged_map: dict[str, _DuckColInfo] = {}
                for idx, base_col in enumerate(first.ordered_cols):
                    is_masked = False
                    ref_metas: list[ColumnDisplayMeta] = []
                    up_metas: set[ColumnDisplayMeta | None] = set()
                    adds: set[Additivity | None] = set()
                    for bo in branch_outs:
                        if idx < len(bo.ordered_cols):
                            bc = bo.ordered_cols[idx]
                            is_masked = is_masked or bc.is_masked
                            ref_metas.extend(bc.referenced_metas)
                            up_metas.add(bc.upstream_meta)
                            adds.add(bc.additivity)
                        else:
                            up_metas.add(None)
                            adds.add(None)
                    unified_up = next(iter(up_metas)) if len(up_metas) == 1 else None
                    unified_add = next(iter(adds)) if len(adds) == 1 else None
                    info = _DuckColInfo(
                        name=base_col.name,
                        upstream_meta=unified_up,
                        referenced_metas=tuple(ref_metas),
                        is_masked=is_masked,
                        additivity=unified_add,
                    )
                    merged_ordered.append(info)
                    merged_map[base_col.name.casefold()] = info
                scope_outputs[id(scope)] = _DuckScopeOut(
                    columns=merged_map, ordered_cols=tuple(merged_ordered)
                )
                continue

            if isinstance(expr, exp.Subquery):
                sub_children = [*scope.derived_table_scopes, *scope.subquery_scopes]
                if sub_children and id(sub_children[0]) in scope_outputs:
                    scope_outputs[id(scope)] = scope_outputs[id(sub_children[0])]
                continue

            if not isinstance(expr, exp.Select):
                continue

            bound_sources: dict[str, dict[str, _DuckColInfo]] = {}
            ordered_bound: list[tuple[str, tuple[_DuckColInfo, ...]]] = []

            for alias_name, (_node, source) in scope.selected_sources.items():
                alias_cf = alias_name.casefold()
                if isinstance(source, exp.Table):
                    if source.db or source.catalog:
                        violations.append(
                            GuardrailViolation(
                                code="duckdb_qualified_table_forbidden",
                                gate="duckdb_gate_2_whitelist",
                                message=(
                                    f"DuckDB 仅允许直接引用当前会话 obj_id，禁止库/目录限定表名: "
                                    f"{source.sql(dialect='duckdb')}"
                                ),
                            )
                        )
                        continue
                    t_cf = (source.name or "").strip().casefold()
                    matched = available_by_cf.get(t_cf)
                    if matched is None:
                        violations.append(
                            GuardrailViolation(
                                code="duckdb_object_not_in_whitelist",
                                gate="duckdb_gate_2_whitelist",
                                message=(
                                    f"对象 '{source.name}' 不在当前会话有效 DataObject 白名单中，"
                                    "请先用 run_warehouse_sql 查询产出或检查 obj_id"
                                ),
                            )
                        )
                        continue
                    canonical_oid, meta = matched
                    inv_reason = check_object_invalidation_reason(
                        meta,
                        current_watermarks=current_watermarks,
                        now_utc=now,
                    )
                    if inv_reason is not None:
                        violations.append(
                            GuardrailViolation(
                                code="duckdb_object_invalidated",
                                gate="duckdb_gate_2_whitelist",
                                message=(
                                    f"对象 '{canonical_oid}' 已失效（原因: {inv_reason}），"
                                    "禁止继续复用旧 Parquet，请调用 run_warehouse_sql 重查最新数据"
                                ),
                            )
                        )
                        continue
                    if (
                        not meta.access_scope_hash
                        or not current_access_scope_hash
                        or meta.access_scope_hash != current_access_scope_hash
                    ):
                        violations.append(
                            GuardrailViolation(
                                code="duckdb_access_scope_mismatch",
                                gate="duckdb_gate_2_whitelist",
                                message=(
                                    f"对象 '{canonical_oid}' 产出时的权限范围与当前请求不一致，"
                                    "已按安全策略禁止复用，请调用 run_warehouse_sql 按当前权限重查"
                                ),
                            )
                        )
                        continue
                    if meta.is_truncated:
                        violations.append(
                            GuardrailViolation(
                                code="duckdb_truncated_upstream_forbidden",
                                gate="duckdb_gate_2_whitelist",
                                message=(
                                    f"上游对象 '{canonical_oid}' 已达拉数上限并被截断"
                                    "（is_truncated=True），禁止基于残缺表做二次计算；"
                                    "请先在 run_warehouse_sql 中按目标维度 GROUP BY 预聚合"
                                ),
                            )
                        )
                        continue
                    if not parquet_store.exists(session_id, canonical_oid):
                        violations.append(
                            GuardrailViolation(
                                code="duckdb_parquet_missing",
                                gate="duckdb_gate_2_whitelist",
                                message=(
                                    f"对象 '{canonical_oid}' 的本地 Parquet 文件已不存在，"
                                    "请调用 run_warehouse_sql 重新查询"
                                ),
                            )
                        )
                        continue

                    if canonical_oid not in referenced_obj_seen:
                        referenced_obj_seen.add(canonical_oid)
                        referenced_obj_ids.append(canonical_oid)

                    col_infos = tuple(
                        _DuckColInfo(
                            name=c.key,
                            upstream_meta=c,
                            referenced_metas=(c,),
                            is_masked=c.is_masked,
                            additivity=c.additivity,
                        )
                        for c in meta.columns
                    )
                    bound_sources[alias_cf] = {ci.name.casefold(): ci for ci in col_infos}
                    ordered_bound.append((alias_cf, col_infos))
                elif isinstance(source, Scope):
                    sub_out = scope_outputs.get(id(source))
                    if sub_out is not None:
                        bound_sources[alias_cf] = dict(sub_out.columns)
                        ordered_bound.append((alias_cf, sub_out.ordered_cols))

            scope_bound_maps[id(scope)] = bound_sources
            if violations:
                continue

            parent_chain: list[Mapping[str, dict[str, _DuckColInfo]]] = []
            p_scope = scope.parent
            while p_scope is not None:
                pm = scope_bound_maps.get(id(p_scope))
                if pm is not None:
                    parent_chain.append(pm)
                p_scope = p_scope.parent

            col_resolver: dict[int, _DuckColInfo] = {}
            for col in _collect_own_select_columns(expr):
                resolved = _resolve_duck_col(col, bound_sources, parent_chain)
                if resolved is not None:
                    col_resolver[id(col)] = resolved

            # Guardrail 4: Cross-object additivity check on SUM() and AVG().
            for node in expr.walk(prune=_prune_nested_select(expr)):
                if not isinstance(node, (exp.Sum, exp.Avg)) or node.this is None:
                    continue
                agg_name = "AVG" if isinstance(node, exp.Avg) else "SUM"
                ref_cols = _collect_referenced_duck_cols(node.this, col_resolver)
                for rc in ref_cols:
                    if rc.additivity == "non_additive":
                        violations.append(
                            GuardrailViolation(
                                code="duckdb_non_additive_aggregation_forbidden",
                                gate="duckdb_gate_4_additivity",
                                message=(
                                    f"上游列 '{rc.name}' 为不可加比率（non_additive），"
                                    f"禁止在 DuckDB 中直接套用 {agg_name}()；"
                                    "请改用分子与分母分别 SUM 后再相除"
                                ),
                            )
                        )
                    elif rc.additivity == "semi_additive" and isinstance(node, exp.Sum):
                        violations.append(
                            GuardrailViolation(
                                code="duckdb_semi_additive_sum_forbidden",
                                gate="duckdb_gate_4_additivity",
                                message=(
                                    f"上游列 '{rc.name}' 为半可加指标（semi_additive），"
                                    "禁止在 DuckDB 中直接 SUM() 跨维度/跨日累加"
                                ),
                            )
                        )

            if violations:
                continue

            # Compute scope output columns (supporting Star expansion on whitelisted objects).
            out_cols: list[_DuckColInfo] = []
            out_map: dict[str, _DuckColInfo] = {}
            for idx, proj in enumerate(expr.expressions):
                if isinstance(proj, exp.Star):
                    for _al, cols_tuple in ordered_bound:
                        for ci in cols_tuple:
                            out_cols.append(ci)
                            out_map[ci.name.casefold()] = ci
                    continue
                if isinstance(proj, exp.Column) and isinstance(proj.this, exp.Star):
                    qual = (proj.table or "").strip().casefold()
                    for al, cols_tuple in ordered_bound:
                        if al == qual:
                            for ci in cols_tuple:
                                out_cols.append(ci)
                                out_map[ci.name.casefold()] = ci
                            break
                    continue

                out_name = _projection_output_name(proj, idx)
                passthrough, is_agg_pt = _unwrap_single_col_passthrough(proj, col_resolver)
                if passthrough is not None and passthrough.upstream_meta is not None:
                    eff_add = (
                        _infer_duck_additivity(proj, col_resolver)
                        if is_agg_pt
                        else passthrough.additivity
                    )
                    if eff_add is None and not is_agg_pt:
                        eff_add = passthrough.upstream_meta.additivity
                    ci = _DuckColInfo(
                        name=out_name,
                        upstream_meta=passthrough.upstream_meta,
                        referenced_metas=passthrough.referenced_metas,
                        is_masked=passthrough.is_masked,
                        additivity=eff_add,
                    )
                else:
                    refs = _collect_referenced_duck_cols(proj, col_resolver)
                    is_masked = any(r.is_masked for r in refs)
                    derived_ref_metas = tuple(m for r in refs for m in r.referenced_metas)
                    inferred_add = _infer_duck_additivity(proj, col_resolver)
                    inferred_dt = _infer_duck_sql_data_type(proj)
                    ci = _DuckColInfo(
                        name=out_name,
                        upstream_meta=None,
                        referenced_metas=derived_ref_metas,
                        is_masked=is_masked,
                        additivity=inferred_add,
                        inferred_data_type=inferred_dt,
                    )
                out_cols.append(ci)
                out_map[out_name.casefold()] = ci

            scope_outputs[id(scope)] = _DuckScopeOut(columns=out_map, ordered_cols=tuple(out_cols))

        if violations:
            return _blocked(violations)

        if not referenced_obj_ids:
            v = GuardrailViolation(
                code="duckdb_no_object_referenced",
                gate="duckdb_gate_2_whitelist",
                message="DuckDB 查询必须至少引用一个当前会话的有效 DataObject（如 obj_1）",
            )
            return _blocked((v,))

        # Guardrail 3: Clamp top-level LIMIT max_rows+1 and execute inside locked :memory: sandbox.
        clamped_tree, probe_applied = apply_top_level_limit_clamp(root, max_rows)
        exec_sql = clamped_tree.sql(dialect="duckdb", comments=False)

        try:
            col_names, raw_tuples = await asyncio.to_thread(
                self._run_sandbox_sync,
                exec_sql,
                session_id,
                tuple(referenced_obj_ids),
                parquet_store,
            )
        except TimeoutError as exc:
            logger.warning(
                "duckdb.failed",
                parent_obj_ids=referenced_obj_ids,
                error=str(exc),
                sql=sql,
                duration_ms=round((time.perf_counter() - started) * 1000.0, 2),
            )
            return GuardedQueryResult(
                status="execution_error",
                original_sql=sql,
                rewritten_sql=exec_sql,
                parent_obj_ids=tuple(referenced_obj_ids),
                error_message=str(exc),
            )
        except (duckdb.Error, OSError, ValueError) as exc:
            err_msg = f"DuckDB 执行失败: {exc}"
            logger.warning(
                "duckdb.failed",
                parent_obj_ids=referenced_obj_ids,
                error=err_msg,
                sql=sql,
                duration_ms=round((time.perf_counter() - started) * 1000.0, 2),
            )
            return GuardedQueryResult(
                status="execution_error",
                original_sql=sql,
                rewritten_sql=exec_sql,
                parent_obj_ids=tuple(referenced_obj_ids),
                error_message=err_msg,
            )

        is_truncated = False
        if probe_applied and len(raw_tuples) > max_rows:
            raw_tuples = raw_tuples[:max_rows]
            is_truncated = True

        rows = [dict(zip(col_names, tup, strict=False)) for tup in raw_tuples]

        # Build 3-layer ColumnDisplayMeta aligned with actual DuckDB output columns.
        root_out = scope_outputs.get(id(root_scope))
        ast_cols = root_out.ordered_cols if root_out is not None else ()
        ast_by_cf = {c.name.casefold(): c for c in ast_cols}
        metrics_by_code_cf = {k.casefold(): v for k, v in guardrail_context.metrics_by_code.items()}
        labels = column_labels or {}
        labels_cf = {k.casefold(): v.strip() for k, v in labels.items() if v and v.strip()}

        columns_meta: list[ColumnDisplayMeta] = []
        derived_names: list[str] = []
        for idx, key in enumerate(col_names):
            col_info: _DuckColInfo | None = (
                ast_cols[idx] if len(ast_cols) == len(col_names) else ast_by_cf.get(key.casefold())
            )
            custom_label = labels.get(key) or labels_cf.get(key.casefold())
            is_masked = col_info.is_masked if col_info is not None else False
            official_metric = metrics_by_code_cf.get(key.casefold())
            col_samples = tuple(val for r in rows[:100] if (val := r.get(key)) is not None)[:1]

            # Layer 1: Pass-through / single-col agg inherits upstream ColumnDisplayMeta.
            if col_info is not None and col_info.upstream_meta is not None:
                up = col_info.upstream_meta
                disp_name = custom_label.strip() if custom_label else up.display_name
                eff_add = col_info.additivity if col_info.additivity is not None else up.additivity
                col_meta = ColumnDisplayMeta(
                    key=key,
                    display_name=disp_name,
                    source_kind=up.source_kind,
                    lane=up.lane,
                    unit=up.unit,
                    metric_code=up.metric_code,
                    table_ref=up.table_ref,
                    column_name=up.column_name,
                    is_masked=up.is_masked or is_masked,
                    has_value_anchors=up.has_value_anchors,
                    additivity=eff_add,
                    value_type=up.value_type,
                    semantic_role=up.semantic_role,
                )
                columns_meta.append(col_meta)
                if col_meta.lane == "yellow":
                    derived_names.append(key)
            # Layer 2: Output alias hits official MetricAsset.code in GuardrailContext.
            # Borrow official display name, unit, and additivity for UX & downstream guardrails,
            # while staying source_kind="derived", lane="yellow" to block alias-spoofing laundering.
            elif official_metric is not None:
                columns_meta.append(
                    ColumnDisplayMeta(
                        key=key,
                        display_name=_format_header_name(
                            official_metric.name, official_metric.unit
                        ),
                        source_kind="derived",
                        lane="yellow",
                        unit=official_metric.unit,
                        metric_code=official_metric.code,
                        is_masked=is_masked,
                        additivity=official_metric.additivity,
                        value_type="numeric",
                        semantic_role="measure",
                    )
                )
                derived_names.append(key)
            # Layer 3: New derived expression -> forced source_kind="derived", lane="yellow".
            else:
                disp_name = custom_label.strip() if custom_label else key
                derived_add = col_info.additivity if col_info is not None else None
                val_type, sem_role = classify_column_meta(
                    key,
                    source_kind="derived",
                    data_type=col_info.inferred_data_type if col_info is not None else None,
                    additivity=derived_add,
                    sample_values=col_samples,
                )
                columns_meta.append(
                    ColumnDisplayMeta(
                        key=key,
                        display_name=disp_name,
                        source_kind="derived",
                        lane="yellow",
                        is_masked=is_masked,
                        additivity=derived_add,
                        value_type=val_type,
                        semantic_role=sem_role,
                    )
                )
                derived_names.append(key)

        # Lazy top-N display_rows formatting (never double-mask upstream masked strings).
        effective_preview = max(preview_limit, 0)
        display_rows: list[dict[str, str | None]] = []
        for row in rows[:effective_preview]:
            disp_row: dict[str, str | None] = {}
            for col_meta in columns_meta:
                anchors = (
                    guardrail_context.value_anchors_by_col.get(
                        (col_meta.table_ref, col_meta.column_name.casefold()), ()
                    )
                    if col_meta.table_ref and col_meta.column_name
                    else ()
                )
                disp_row[col_meta.key] = format_cell_display(
                    row.get(col_meta.key),
                    unit=col_meta.unit,
                    anchors=anchors,
                    is_masked=col_meta.is_masked,
                )
            display_rows.append(disp_row)

        # Union ancestor lineage: referenced_tables, watermark_snapshot, yellow lane/reasons.
        ancestor_tables: list[str] = []
        ancestor_tables_seen: set[str] = set()
        ancestor_watermarks: dict[str, str] = {}
        yellow_reasons: list[str] = []
        any_parent_yellow = False

        for oid in referenced_obj_ids:
            parent_meta = available_objects[oid]
            if parent_meta.lane == "yellow":
                any_parent_yellow = True
                yellow_reasons.extend(parent_meta.yellow_reasons)
            for ref in parent_meta.referenced_tables:
                if ref not in ancestor_tables_seen:
                    ancestor_tables_seen.add(ref)
                    ancestor_tables.append(ref)
            for ref, wm in parent_meta.watermark_snapshot.items():
                if ref not in ancestor_watermarks and wm:
                    ancestor_watermarks[ref] = wm

        if derived_names:
            joined = ", ".join(dict.fromkeys(derived_names))
            yellow_reasons.append(f"DuckDB 二次计算包含衍生列 ({joined})，结果属探索计算口径")

        overall_lane: GuardrailLane = (
            "yellow"
            if (any_parent_yellow or any(c.lane == "yellow" for c in columns_meta))
            else "green"
        )

        logger.info(
            "duckdb.executed",
            parent_obj_ids=referenced_obj_ids,
            lane=overall_lane,
            row_count=len(rows),
            is_truncated=is_truncated,
            sql=sql,
            duration_ms=round((time.perf_counter() - started) * 1000.0, 2),
        )
        return GuardedQueryResult(
            status="ok",
            original_sql=sql,
            rewritten_sql=exec_sql,
            lane=overall_lane,
            yellow_reasons=tuple(dict.fromkeys(yellow_reasons)),
            columns=tuple(columns_meta),
            rows=tuple(rows),
            display_rows=tuple(display_rows),
            row_count=len(rows),
            is_truncated=is_truncated,
            referenced_tables=tuple(ancestor_tables),
            parent_obj_ids=tuple(referenced_obj_ids),
            watermark_snapshot=ancestor_watermarks,
        )

    def _run_sandbox_sync(
        self,
        exec_sql: str,
        session_id: str,
        referenced_obj_ids: tuple[str, ...],
        parquet_store: ParquetStore,
    ) -> tuple[list[str], list[tuple[Any, ...]]]:
        conn = duckdb.connect(":memory:")
        timer: threading.Timer | None = None
        timed_out = threading.Event()
        try:
            # 1. Load whitelisted Parquets via PyArrow and register BEFORE locking external I/O.
            for oid in referenced_obj_ids:
                arrow_tbl = parquet_store.read_table(session_id, oid)
                conn.register(oid, arrow_tbl)

            # 2. Lock down physical sandbox: zero external I/O, bounded RAM/CPU, zero temp spill.
            conn.execute("SET enable_external_access = false")
            conn.execute(f"SET memory_limit = '{self._memory_limit}'")
            conn.execute(f"SET threads = {self._threads}")
            conn.execute("SET max_temp_directory_size = '0B'")
            conn.execute("SET lock_configuration = true")

            # 3. Start watchdog timer calling conn.interrupt() on timeout.
            def _on_timeout() -> None:
                timed_out.set()
                try:
                    conn.interrupt()
                except Exception:
                    pass

            timer = threading.Timer(self._timeout_seconds, _on_timeout)
            timer.daemon = True
            timer.start()

            rel = conn.execute(exec_sql)
            col_names = [desc[0] for desc in (rel.description or ())]
            raw_tuples = rel.fetchall()
            return col_names, raw_tuples
        except duckdb.Error as exc:
            if timed_out.is_set():
                raise TimeoutError(
                    f"DuckDB 查询执行超过 {self._timeout_seconds:g} 秒上限，已被看门狗强制中断"
                ) from None
            raise exc
        finally:
            if timer is not None:
                timer.cancel()
            conn.close()
