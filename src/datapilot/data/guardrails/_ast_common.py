"""Shared AST helpers, scope source models, column blocklist resolution, and lineage tracking."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from sqlglot import exp

from datapilot.core.contracts import Additivity
from datapilot.data.guardrails.models import (
    GuardrailContext,
    GuardrailViolation,
)


@dataclass(frozen=True, slots=True)
class _ExprLineage:
    """Provenance of a single SQL expression inside a scope."""

    referenced_columns: frozenset[tuple[str, str]] = frozenset()
    direct_ref: tuple[str, str] | None = None
    is_masked: bool = False
    metric_codes: frozenset[str] = frozenset()
    inferred_additivity: Additivity | None = None
    reads_table_data: bool = False
    is_count_agg: bool = False


@dataclass(frozen=True, slots=True)
class _PreAggInfo:
    """Static 1:1 pre-aggregation and single-row properties for a derived/CTE scope."""

    is_single_row: bool = False
    unique_key_sets: tuple[frozenset[str], ...] = ()


@dataclass(frozen=True, slots=True)
class _ScopeOutput:
    """Exported columns, lineages, and pre-aggregation summary of a CTE or derived scope."""

    columns: dict[str, _ExprLineage]
    ordered_names: tuple[str, ...]
    ordered_lineages: tuple[_ExprLineage, ...]
    preagg: _PreAggInfo
    source_tables: frozenset[str]


@dataclass(frozen=True, slots=True)
class _BoundSource:
    """Resolved FROM/JOIN source inside one query scope."""

    alias: str
    table_ref: str | None = None
    table_node: exp.Table | None = None
    scope_output: _ScopeOutput | None = None

    @property
    def is_physical(self) -> bool:
        return self.table_ref is not None


@dataclass(slots=True)
class _TableLookupIndex:
    """Case-insensitive mapping from db.table or short table name to table_ref."""

    fqn_to_refs: dict[str, list[str]] = field(default_factory=dict)
    short_to_refs: dict[str, list[str]] = field(default_factory=dict)
    blocked_fqn: dict[str, str] = field(default_factory=dict)
    blocked_short: dict[str, str] = field(default_factory=dict)

    @classmethod
    def build(cls, context: GuardrailContext) -> _TableLookupIndex:
        idx = cls()
        for ref, tbl in context.tables.items():
            fqn_cf = tbl.table_fqn.casefold()
            short_cf = tbl.table_fqn.split(".")[-1].casefold()
            idx.fqn_to_refs.setdefault(fqn_cf, []).append(ref)
            idx.short_to_refs.setdefault(short_cf, []).append(ref)
        for ref in context.blocked_tables:
            fqn = ref.split(":", 1)[-1].casefold()
            short = fqn.split(".")[-1]
            idx.blocked_fqn[fqn] = ref
            idx.blocked_short[short] = ref
        return idx

    def resolve(
        self,
        table_node: exp.Table,
        context: GuardrailContext,
    ) -> tuple[str | None, GuardrailViolation | None]:
        db = (table_node.db or "").strip().casefold()
        name = (table_node.name or "").strip().casefold()
        if not name:
            return None, GuardrailViolation(
                code="invalid_table_reference",
                gate="gate_2_2_view",
                message="检测到无效的空表名引用",
            )
        full_key = f"{db}.{name}" if db else name
        if db and full_key in self.blocked_fqn:
            ref = self.blocked_fqn[full_key]
            notice = context.blocked_tables[ref]
            return None, GuardrailViolation(
                code="table_drift_blocked",
                gate="gate_2_2_view",
                message=f"表 {ref} 因底层结构漂移暂停查询: {notice.detail}",
            )
        if not db and name in self.blocked_short:
            ref = self.blocked_short[name]
            notice = context.blocked_tables[ref]
            return None, GuardrailViolation(
                code="table_drift_blocked",
                gate="gate_2_2_view",
                message=f"表 {ref} 因底层结构漂移暂停查询: {notice.detail}",
            )

        candidates = self.fqn_to_refs.get(full_key, []) if db else self.short_to_refs.get(name, [])
        if not candidates and db:
            candidates = [
                ref
                for ref in self.short_to_refs.get(name, [])
                if "." not in context.tables[ref].table_fqn
                or context.tables[ref].table_fqn.casefold() == full_key
            ]
        if len(candidates) == 1:
            return candidates[0], None
        if len(candidates) > 1:
            joined = ", ".join(sorted(candidates))
            return None, GuardrailViolation(
                code="ambiguous_table_name",
                gate="gate_2_2_view",
                message=f"表名 '{full_key}' 存在多义性 ({joined})，请使用完整库名.表名限定",
            )
        return None, GuardrailViolation(
            code="table_not_in_view",
            gate="gate_2_2_view",
            message=f"表 '{full_key}' 不在当前查询授权视野白名单内（Not-in-View）",
        )


def _extract_int_literal(node: exp.Expr | None) -> int | None:
    if node is None:
        return None
    if isinstance(node, exp.Paren):
        return _extract_int_literal(node.this)
    if isinstance(node, exp.Neg):
        inner = _extract_int_literal(node.this)
        return -inner if inner is not None else None
    if isinstance(node, exp.Literal):
        try:
            return int(str(node.this).strip())
        except ValueError:
            return None
    return None


def _split_top_level_and(node: exp.Expr | None) -> list[exp.Expr]:
    if node is None:
        return []
    if isinstance(node, exp.Paren):
        return _split_top_level_and(node.this)
    if isinstance(node, exp.And):
        return _split_top_level_and(node.this) + _split_top_level_and(node.expression)
    return [node]


def _unwrap_parens(node: exp.Expr) -> exp.Expr:
    cur = node
    while isinstance(cur, exp.Paren):
        cur = cur.this
    return cur


def _strip_alias_and_parens(node: exp.Expr) -> exp.Expr:
    cur = node
    while isinstance(cur, (exp.Alias, exp.Paren)):
        cur = cur.this
    return cur


def _collect_own_select_columns(select_expr: exp.Select) -> list[exp.Column]:
    """Collect every exp.Column owned directly by select_expr (incl. HAVING/QUALIFY)."""
    cols: list[exp.Column] = []
    for node in select_expr.walk(
        prune=lambda n: (
            n is not select_expr and isinstance(n, (exp.Select, exp.Subquery, exp.Union))
        )
    ):
        if isinstance(node, exp.Column):
            cols.append(node)
    return cols


def _is_in_output_alias_clause(col: exp.Column, select_expr: exp.Select) -> bool:
    """Return True when col sits in GROUP BY/HAVING/ORDER BY/QUALIFY outside AggFunc."""
    cur: exp.Expr | None = col.parent
    in_clause = False
    while cur is not None and cur is not select_expr:
        if isinstance(cur, exp.AggFunc):
            return False
        if isinstance(cur, (exp.Group, exp.Having, exp.Order, exp.Qualify)):
            in_clause = True
        elif isinstance(cur, (exp.Select, exp.Subquery, exp.Where, exp.Join)):
            return False
        cur = cur.parent
    return in_clause


def _is_nested_subquery_node(node: exp.Expr, root: exp.Expr) -> bool:
    cur = node.parent
    while cur is not None and cur is not root:
        if isinstance(cur, (exp.Select, exp.Subquery, exp.Union)):
            return True
        cur = cur.parent
    return False


def _is_inside_window(node: exp.Expr, root: exp.Expr) -> bool:
    cur = node.parent
    while cur is not None and cur is not root:
        if isinstance(cur, exp.Window):
            return True
        cur = cur.parent
    return False


def _projection_output_name(expr: exp.Expr, index: int) -> str:
    if isinstance(expr, exp.Alias):
        return expr.alias
    inner = _unwrap_parens(expr)
    if isinstance(inner, exp.Column):
        return inner.name
    return f"col_{index + 1}"


def _column_hits_restricted_physical(
    col_cf: str,
    bound_sources: Mapping[str, _BoundSource],
    context: GuardrailContext,
) -> GuardrailViolation | None:
    """Fail-closed check preventing alias shadowing over restricted/blocked physical columns."""
    for src in bound_sources.values():
        if not src.is_physical or src.table_ref is None:
            continue
        ref = src.table_ref
        if (ref, col_cf) in context.blocked_columns:
            notice = context.blocked_columns[(ref, col_cf)]
            return GuardrailViolation(
                code="column_drift_blocked",
                gate="gate_2_2_columns",
                message=f"字段 {ref}.{col_cf} 因底层结构漂移暂停查询: {notice.detail}",
            )
        restricted = context.restricted_columns_by_table.get(ref, {}).get(col_cf)
        if restricted is not None:
            code_map = {
                "pii": "pii_column_forbidden",
                "confidential": "confidential_column_forbidden",
                "masked": "masked_column_forbidden",
            }
            return GuardrailViolation(
                code=code_map.get(restricted.privacy, "column_not_allowed"),
                gate="gate_2_2_columns",
                message=(
                    f"字段 {ref}.{restricted.column_name} 属于 {restricted.privacy} 受限隐私列，"
                    "禁止出现在 SQL 任何子句中"
                ),
            )
    return None


def _resolve_column_to_source(
    col: exp.Column,
    bound_sources: Mapping[str, _BoundSource],
    context: GuardrailContext,
    parent_chain: Sequence[Mapping[str, _BoundSource]],
) -> tuple[_BoundSource | None, str, GuardrailViolation | None]:
    """Bind an exp.Column to its source and validate against Gate-2.2 column blocklist."""
    col_cf = col.name.casefold()
    qualifier = (col.table or "").strip().casefold()
    col_db = (col.db or "").strip().casefold()

    def _validate_in_source(
        src: _BoundSource,
    ) -> tuple[_BoundSource | None, str, GuardrailViolation | None]:
        if src.is_physical:
            assert src.table_ref is not None
            ref = src.table_ref
            if col_db:
                fqn_parts = context.tables[ref].table_fqn.split(".")
                expected_db = fqn_parts[0].casefold() if len(fqn_parts) == 2 else ""
                if expected_db and col_db != expected_db:
                    return (
                        None,
                        col_cf,
                        GuardrailViolation(
                            code="unknown_table_alias",
                            gate="gate_2_2_columns",
                            message=f"列限定库名 '{col.db}' 与目标表 {ref} 不匹配",
                        ),
                    )
            if (ref, col_cf) in context.blocked_columns:
                notice = context.blocked_columns[(ref, col_cf)]
                return (
                    None,
                    col_cf,
                    GuardrailViolation(
                        code="column_drift_blocked",
                        gate="gate_2_2_columns",
                        message=f"字段 {ref}.{col.name} 因底层结构漂移暂停查询: {notice.detail}",
                    ),
                )
            if col_cf in context.allowed_columns_by_table.get(ref, {}):
                return src, col_cf, None
            restricted = context.restricted_columns_by_table.get(ref, {}).get(col_cf)
            if restricted is not None:
                code_map = {
                    "pii": "pii_column_forbidden",
                    "confidential": "confidential_column_forbidden",
                    "masked": "masked_column_forbidden",
                }
                return (
                    None,
                    col_cf,
                    GuardrailViolation(
                        code=code_map.get(restricted.privacy, "column_not_allowed"),
                        gate="gate_2_2_columns",
                        message=(
                            f"字段 {ref}.{col.name} 属于 {restricted.privacy} 受限隐私列，"
                            "禁止出现在 SQL 任何子句中"
                        ),
                    ),
                )
            return (
                None,
                col_cf,
                GuardrailViolation(
                    code="column_not_allowed",
                    gate="gate_2_2_columns",
                    message=f"字段 {ref}.{col.name} 不在当前授权允许列白名单中",
                ),
            )
        if col_db:
            return (
                None,
                col_cf,
                GuardrailViolation(
                    code="unknown_table_alias",
                    gate="gate_2_2_columns",
                    message=f"子查询/CTE '{src.alias}' 不支持库名限定 '{col.db}.{col.table}'",
                ),
            )
        assert src.scope_output is not None
        if col_cf in src.scope_output.columns:
            return src, col_cf, None
        return (
            None,
            col_cf,
            GuardrailViolation(
                code="column_not_allowed",
                gate="gate_2_2_columns",
                message=f"子查询/CTE '{src.alias}' 不包含输出列 '{col.name}'",
            ),
        )

    if qualifier:
        for scope_map in (bound_sources, *parent_chain):
            if qualifier in scope_map:
                return _validate_in_source(scope_map[qualifier])
            for src in scope_map.values():
                if src.is_physical and src.table_ref is not None:
                    short = context.tables[src.table_ref].table_fqn.split(".")[-1].casefold()
                    if short == qualifier:
                        return _validate_in_source(src)
        return (
            None,
            col_cf,
            GuardrailViolation(
                code="unknown_table_alias",
                gate="gate_2_2_columns",
                message=f"未知表别名或来源限定符 '{col.table}'（引用列 '{col.name}'）",
            ),
        )

    for scope_map in (bound_sources, *parent_chain):
        allowed_matches: list[_BoundSource] = []
        blocked_violation: GuardrailViolation | None = None
        for src in scope_map.values():
            if src.is_physical:
                assert src.table_ref is not None
                ref = src.table_ref
                if (ref, col_cf) in context.blocked_columns:
                    _, _, blocked_violation = _validate_in_source(src)
                    break
                if col_cf in context.restricted_columns_by_table.get(ref, {}):
                    _, _, blocked_violation = _validate_in_source(src)
                    break
                if col_cf in context.allowed_columns_by_table.get(ref, {}):
                    allowed_matches.append(src)
            elif src.scope_output is not None and col_cf in src.scope_output.columns:
                allowed_matches.append(src)
        if blocked_violation is not None:
            return None, col_cf, blocked_violation
        if len(allowed_matches) == 1:
            return allowed_matches[0], col_cf, None
        if len(allowed_matches) > 1:
            aliases = ", ".join(sorted(s.alias for s in allowed_matches))
            return (
                None,
                col_cf,
                GuardrailViolation(
                    code="ambiguous_column",
                    gate="gate_2_2_columns",
                    message=f"列 '{col.name}' 同时存在于多个来源 ({aliases})，请加表别名明确限定",
                ),
            )
        if scope_map is bound_sources and len(bound_sources) == 1 and not parent_chain:
            return _validate_in_source(next(iter(bound_sources.values())))

    return (
        None,
        col_cf,
        GuardrailViolation(
            code="column_not_allowed",
            gate="gate_2_2_columns",
            message=f"字段 '{col.name}' 不在当前查询任何可见表的允许列清单中",
        ),
    )


def _parse_numeric_literal(node: exp.Expr | None) -> float | None:
    if node is None:
        return None
    inner = _unwrap_parens(node)
    sign = 1.0
    if isinstance(inner, exp.Neg):
        sign = -1.0
        inner = _unwrap_parens(inner.this)
    if isinstance(inner, exp.Literal) and not inner.is_string:
        try:
            return sign * float(str(inner.this).strip())
        except ValueError:
            return None
    return None


def _infer_expr_additivity(
    expr: exp.Expr | None,
    col_resolver: Mapping[int, tuple[_BoundSource, str]],
    context: GuardrailContext,
    *,
    expr_scope_outputs: Mapping[int, _ScopeOutput],
) -> Additivity | None:
    """Conservatively infer three-state additivity from SQL AST without guessing column names."""
    if expr is None:
        return None
    node = _strip_alias_and_parens(expr)
    if isinstance(node, exp.Window):
        return None
    if isinstance(node, exp.Column) and id(node) in col_resolver:
        src, col_cf = col_resolver[id(node)]
        if src.is_physical:
            assert src.table_ref is not None
            return context.allowed_columns_by_table[src.table_ref][col_cf].additivity
        if src.scope_output is not None:
            return src.scope_output.columns[col_cf].inferred_additivity
        return None
    if id(node) in expr_scope_outputs:
        sub_out = expr_scope_outputs[id(node)]
        if len(sub_out.ordered_lineages) == 1:
            return sub_out.ordered_lineages[0].inferred_additivity
        return None
    if isinstance(node, (exp.Round, exp.Cast, exp.TryCast, exp.Neg, exp.Nullif)):
        return _infer_expr_additivity(
            node.this,
            col_resolver,
            context,
            expr_scope_outputs=expr_scope_outputs,
        )
    if isinstance(node, exp.Coalesce):
        args: list[exp.Expr] = []
        if node.this is not None:
            args.append(node.this)
        args.extend(node.expressions)
        inferred_values: set[Additivity | None] = set()
        has_nonzero_literal = False
        for arg in args:
            inner_arg = _unwrap_parens(arg)
            if isinstance(inner_arg, exp.Null):
                continue
            lit_val = _parse_numeric_literal(inner_arg)
            if lit_val is not None:
                if lit_val != 0.0:
                    has_nonzero_literal = True
                continue
            inferred_values.add(
                _infer_expr_additivity(
                    inner_arg,
                    col_resolver,
                    context,
                    expr_scope_outputs=expr_scope_outputs,
                )
            )
        if len(inferred_values) == 1:
            only = next(iter(inferred_values))
            if only == "additive" and has_nonzero_literal:
                return None
            return only
        return None
    if isinstance(node, exp.Avg):
        return "non_additive"
    if isinstance(node, exp.Count):
        if isinstance(node.this, exp.Distinct):
            return "non_additive"
        return "additive"
    if isinstance(node, exp.Sum):
        inner_add = _infer_expr_additivity(
            node.this,
            col_resolver,
            context,
            expr_scope_outputs=expr_scope_outputs,
        )
        return "additive" if inner_add == "additive" else None
    if isinstance(node, (exp.Div, exp.IntDiv)):
        denom_lit = _parse_numeric_literal(node.expression)
        if denom_lit is not None and denom_lit != 0.0:
            return _infer_expr_additivity(
                node.this,
                col_resolver,
                context,
                expr_scope_outputs=expr_scope_outputs,
            )
        return "non_additive"
    if isinstance(node, exp.Mul):
        left_lit = _parse_numeric_literal(node.this)
        right_lit = _parse_numeric_literal(node.expression)
        if left_lit is not None and right_lit is None:
            if left_lit == 0.0:
                return None
            return _infer_expr_additivity(
                node.expression,
                col_resolver,
                context,
                expr_scope_outputs=expr_scope_outputs,
            )
        if right_lit is not None and left_lit is None:
            if right_lit == 0.0:
                return None
            return _infer_expr_additivity(
                node.this,
                col_resolver,
                context,
                expr_scope_outputs=expr_scope_outputs,
            )
        return None
    if isinstance(node, (exp.Add, exp.Sub)):
        left_lit = _parse_numeric_literal(node.this)
        right_lit = _parse_numeric_literal(node.expression)
        left_add = (
            None
            if left_lit is not None
            else _infer_expr_additivity(
                node.this,
                col_resolver,
                context,
                expr_scope_outputs=expr_scope_outputs,
            )
        )
        right_add = (
            None
            if right_lit is not None
            else _infer_expr_additivity(
                node.expression,
                col_resolver,
                context,
                expr_scope_outputs=expr_scope_outputs,
            )
        )
        if left_lit is None and right_lit is None:
            if left_add == "additive" and right_add == "additive":
                return "additive"
            return None
        if left_lit is not None and right_lit is None:
            if right_add == "non_additive":
                return "non_additive"
            if left_lit == 0.0 and right_add == "additive":
                return "additive"
            return None
        if right_lit is not None and left_lit is None:
            if left_add == "non_additive":
                return "non_additive"
            if right_lit == 0.0 and left_add == "additive":
                return "additive"
            return None
        return None
    return None


def _is_count_agg_expr(expr: exp.Expr) -> bool:
    """Return True when expr is a top-level COUNT(...) or COALESCE(COUNT(...), 0)."""
    node = _strip_alias_and_parens(expr)
    while isinstance(node, (exp.Cast, exp.TryCast)):
        node = _strip_alias_and_parens(node.this)
    if isinstance(node, exp.Count):
        return True
    if isinstance(node, exp.Coalesce):
        args: list[exp.Expr] = []
        if node.this is not None:
            args.append(node.this)
        args.extend(node.expressions)
        has_count = False
        for arg in args:
            inner = _strip_alias_and_parens(arg)
            if isinstance(inner, exp.Count):
                has_count = True
            elif isinstance(inner, exp.Null):
                continue
            elif _parse_numeric_literal(inner) == 0.0:
                continue
            else:
                return False
        return has_count
    return False


def _compute_expr_lineage(
    expr: exp.Expr,
    col_resolver: Mapping[int, tuple[_BoundSource, str]],
    context: GuardrailContext,
    *,
    expr_scope_outputs: Mapping[int, _ScopeOutput] | None = None,
    metrics_by_code_cf: Mapping[str, str] | None = None,
    output_alias: str | None = None,
) -> _ExprLineage:
    """Compute column provenance, masked propagation, and inferred AST additivity."""
    inner = _strip_alias_and_parens(expr)
    if isinstance(inner, exp.Column) and id(inner) in col_resolver:
        src, col_cf = col_resolver[id(inner)]
        if src.is_physical:
            assert src.table_ref is not None
            col_asset = context.allowed_columns_by_table[src.table_ref][col_cf]
            ref_pair = (src.table_ref, col_asset.column_name)
            return _ExprLineage(
                referenced_columns=frozenset({ref_pair}),
                direct_ref=ref_pair,
                is_masked=(col_asset.privacy == "masked"),
                inferred_additivity=col_asset.additivity,
                reads_table_data=True,
                is_count_agg=False,
            )
        assert src.scope_output is not None
        return src.scope_output.columns[col_cf]

    refs: set[tuple[str, str]] = set()
    is_masked = False
    reads_table_data = False
    metric_codes: set[str] = set()
    sub_map = expr_scope_outputs or {}

    def _prune_subscope(node: exp.Expr) -> bool:
        return node is not inner and id(node) in sub_map

    for node in inner.walk(prune=_prune_subscope):
        if id(node) in sub_map:
            sub_out = sub_map[id(node)]
            for sub_lin in sub_out.ordered_lineages:
                refs.update(sub_lin.referenced_columns)
                if sub_lin.is_masked:
                    is_masked = True
                if sub_lin.reads_table_data:
                    reads_table_data = True
                metric_codes.update(sub_lin.metric_codes)
            continue
        if isinstance(node, exp.Count):
            reads_table_data = True
        if isinstance(node, exp.Column) and id(node) in col_resolver:
            src, col_cf = col_resolver[id(node)]
            if src.is_physical:
                assert src.table_ref is not None
                col_asset = context.allowed_columns_by_table[src.table_ref][col_cf]
                refs.add((src.table_ref, col_asset.column_name))
                reads_table_data = True
                if col_asset.privacy == "masked":
                    is_masked = True
            elif src.scope_output is not None:
                sub_lin = src.scope_output.columns[col_cf]
                refs.update(sub_lin.referenced_columns)
                if sub_lin.is_masked:
                    is_masked = True
                if sub_lin.reads_table_data:
                    reads_table_data = True
                metric_codes.update(sub_lin.metric_codes)
    if output_alias:
        if metrics_by_code_cf is not None:
            canonical = metrics_by_code_cf.get(output_alias.casefold())
            if canonical is not None:
                metric_codes.add(canonical)
        elif output_alias in context.metrics_by_code:
            metric_codes.add(output_alias)
    inferred_additivity = _infer_expr_additivity(
        inner,
        col_resolver,
        context,
        expr_scope_outputs=sub_map,
    )
    return _ExprLineage(
        referenced_columns=frozenset(refs),
        direct_ref=None,
        is_masked=is_masked,
        metric_codes=frozenset(metric_codes),
        inferred_additivity=inferred_additivity,
        reads_table_data=reads_table_data,
        is_count_agg=_is_count_agg_expr(inner),
    )
