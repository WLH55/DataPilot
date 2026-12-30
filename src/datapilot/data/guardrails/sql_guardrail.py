"""Gate-2 engine-agnostic SQL AST orchestrator and Fail-Closed RLS/view_sql rewriter.

Strict architectural invariant:
- Never import warehouse adapters or DB drivers.
- Never branch on engine names. Engine differences live solely in adapters.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date

from sqlglot import exp
from sqlglot.optimizer.scope import Scope, build_scope

from datapilot.core.contracts import Additivity
from datapilot.data.guardrails._ast_common import (
    _BoundSource,
    _collect_own_select_columns,
    _column_hits_restricted_physical,
    _compute_expr_lineage,
    _ExprLineage,
    _extract_int_literal,
    _is_in_output_alias_clause,
    _is_inside_window,
    _is_nested_subquery_node,
    _PreAggInfo,
    _projection_output_name,
    _resolve_column_to_source,
    _ScopeOutput,
    _TableLookupIndex,
)
from datapilot.data.guardrails._gate_partition import (
    _check_partition_pruning,
    _extract_where_literals,
)
from datapilot.data.guardrails._gate_readonly import (
    _validate_ast_readonly,
    has_executable_comment_or_hint,
)
from datapilot.data.guardrails._gate_semantics import (
    _check_additivity_in_scope,
    _check_joins_in_scope,
    _check_single_metric_routes,
    _extract_preagg_info,
)
from datapilot.data.guardrails.models import (
    ColumnLineage,
    ColumnSourceKind,
    GuardrailConfig,
    GuardrailContext,
    GuardrailDecision,
    GuardrailLane,
    GuardrailViolation,
    QueryDateRange,
    WhereLiteralCondition,
)
from datapilot.semantic.assets import ColumnAsset

__all__ = ["SqlGuardrail", "apply_top_level_limit_clamp", "has_executable_comment_or_hint"]

_MULTI_DAY = object()


def apply_top_level_limit_clamp(tree: exp.Expr, max_rows: int) -> tuple[exp.Expr, bool]:
    """Clamp top-level Select/Union LIMIT to max_rows+1 unless a smaller literal LIMIT exists.

    Returns (clamped_ast_copy, probe_applied). Preserves smaller literal LIMIT <= max_rows
    verbatim so intentional Top-N queries report is_truncated=False.
    """
    if max_rows < 1:
        raise ValueError("max_rows 必须 >= 1")
    clamped = tree.copy()
    target: exp.Expr = clamped
    while (
        isinstance(target, exp.Subquery)
        and target.this is not None
        and not target.args.get("order")
        and not target.args.get("limit")
        and not target.args.get("offset")
    ):
        target = target.this

    existing_limit = target.args.get("limit")
    limit_val = (
        _extract_int_literal(existing_limit.expression)
        if isinstance(existing_limit, exp.Limit)
        else None
    )
    if limit_val is not None and 0 <= limit_val <= max_rows:
        return clamped, False

    target.set("limit", exp.Limit(expression=exp.Literal.number(max_rows + 1)))
    return clamped, True


def _build_rls_predicate(
    table_ref: str,
    context: GuardrailContext,
) -> tuple[exp.Expr | None, list[GuardrailViolation]]:
    """Build bare-column RLS WHERE predicate under strict Fail-Closed semantics."""
    violations: list[GuardrailViolation] = []
    all_cols: dict[str, ColumnAsset] = {}
    all_cols.update(context.restricted_columns_by_table.get(table_ref, {}))
    all_cols.update(context.allowed_columns_by_table.get(table_ref, {}))

    rls_cols = sorted(
        (col for col in all_cols.values() if col.rls_dimension),
        key=lambda item: item.column_name,
    )
    if not rls_cols or context.access_scope.rls_bypass:
        return None, violations

    predicates: list[exp.Expr] = []
    for col in rls_cols:
        assert col.rls_dimension is not None
        values = context.access_scope.rls_values_for(col.rls_dimension)
        if not values:
            violations.append(
                GuardrailViolation(
                    code="rls_missing_permission",
                    gate="gate_2_2_rls",
                    message=(
                        f"表 {table_ref} 的列 {col.column_name} 受行权限维度 "
                        f"'{col.rls_dimension}' 管控，当前请求未提供有效授权范围（Fail-Closed）"
                    ),
                )
            )
            continue
        col_ident = exp.column(col.column_name, quoted=True)
        if len(values) == 1:
            predicates.append(exp.EQ(this=col_ident, expression=exp.Literal.string(values[0])))
        else:
            predicates.append(
                exp.In(
                    this=col_ident,
                    expressions=[exp.Literal.string(val) for val in values],
                )
            )

    if violations or not predicates:
        return None, violations
    combined = predicates[0]
    for pred in predicates[1:]:
        combined = exp.And(this=combined, expression=pred)
    return combined, violations


def _rewrite_tables_with_rls_and_views(
    tree: exp.Expr,
    context: GuardrailContext,
    table_index: _TableLookupIndex,
    *,
    dialect: str,
    forbid_external_catalog: bool,
    max_rows: int | None = None,
) -> tuple[str | None, str | None, list[GuardrailViolation], bool]:
    """Gate 2.2 final step: replace every physical/logical exp.Table with a pure safe subquery."""
    rewritten = tree.copy()
    root_scope = build_scope(rewritten)
    if root_scope is None:
        return (
            None,
            None,
            [
                GuardrailViolation(
                    code="scope_build_failed",
                    gate="gate_2_2_rls",
                    message="无法解析 SQL 作用域以执行安全子查询改写",
                )
            ],
            False,
        )

    violations: list[GuardrailViolation] = []
    replacements: list[tuple[exp.Table, exp.Subquery]] = []
    safe_inner_table_ids: set[int] = set()
    known_cte_names: set[str] = {
        cte.alias_or_name.casefold() for cte in rewritten.find_all(exp.CTE) if cte.alias_or_name
    }

    for scope in root_scope.traverse():
        wrapped_aliases_in_scope: set[str] = set()
        for alias_name, (_node, source) in scope.selected_sources.items():
            if not isinstance(source, exp.Table):
                continue
            table_ref, err = table_index.resolve(source, context)
            if err is not None or table_ref is None:
                if err is not None:
                    violations.append(err)
                continue

            table_asset = context.tables[table_ref]
            allowed_map = context.allowed_columns_by_table.get(table_ref, {})
            if not allowed_map:
                violations.append(
                    GuardrailViolation(
                        code="no_allowed_columns",
                        gate="gate_2_2_columns",
                        message=f"表 {table_ref} 在当前权限下没有可访问列",
                    )
                )
                continue

            rls_where, rls_violations = _build_rls_predicate(table_ref, context)
            if rls_violations:
                violations.extend(rls_violations)
                continue

            projected_cols = [
                exp.column(col.column_name, quoted=True)
                for col in sorted(allowed_map.values(), key=lambda c: c.column_name)
            ]

            inner_from: exp.Expr
            if table_asset.view_sql:
                view_ast, view_errors = _validate_ast_readonly(
                    table_asset.view_sql,
                    dialect=dialect,
                    forbid_external_catalog=forbid_external_catalog,
                    allow_star=True,
                )
                if view_errors or view_ast is None:
                    violations.append(
                        GuardrailViolation(
                            code="invalid_logical_view_sql",
                            gate="gate_2_2_view",
                            message=f"逻辑视图 {table_ref} 的 view_sql 未通过只读安全校验",
                        )
                    )
                    continue
                inner_from = exp.Subquery(
                    this=view_ast,
                    alias=exp.TableAlias(this=exp.to_identifier("_dp_v")),
                )
            else:
                parts = table_asset.table_fqn.split(".")
                if len(parts) == 2:
                    inner_from = exp.Table(
                        this=exp.to_identifier(parts[1], quoted=True),
                        db=exp.to_identifier(parts[0], quoted=True),
                    )
                else:
                    inner_from = exp.Table(this=exp.to_identifier(parts[0], quoted=True))

            inner_select = exp.select(*projected_cols).from_(inner_from)
            if rls_where is not None:
                inner_select = inner_select.where(rls_where)

            outer_alias = source.alias or alias_name or source.name
            wrapped_aliases_in_scope.add(outer_alias.casefold())
            wrapped = exp.Subquery(
                this=inner_select,
                alias=exp.TableAlias(this=exp.to_identifier(outer_alias)),
            )
            replacements.append((source, wrapped))

        if isinstance(scope.expression, exp.Select) and wrapped_aliases_in_scope:
            for col in _collect_own_select_columns(scope.expression):
                if col.db and col.table and col.table.casefold() in wrapped_aliases_in_scope:
                    col.set("db", None)

    if violations:
        return None, None, violations, False

    for old_table, wrapped_subquery in replacements:
        old_table.replace(wrapped_subquery)
        for safe_tbl in wrapped_subquery.find_all(exp.Table):
            safe_inner_table_ids.add(id(safe_tbl))

    # Final Fail-Closed invariant: verify zero unwrapped physical tables escaped scope traversal
    for tbl_node in rewritten.find_all(exp.Table):
        if id(tbl_node) in safe_inner_table_ids:
            continue
        if not tbl_node.db and tbl_node.name.casefold() in known_cte_names:
            continue
        tbl_sql = tbl_node.sql(dialect=dialect)
        return (
            None,
            None,
            [
                GuardrailViolation(
                    code="unwrapped_table_detected",
                    gate="gate_2_2_rls",
                    message=f"安全改写兜底拦截：检测到未经过权限包裹的表引用 '{tbl_sql}'",
                )
            ],
            False,
        )

    cost_check_sql = rewritten.sql(dialect=dialect, comments=False)
    limit_probe_applied = False
    if max_rows is not None:
        rewritten, limit_probe_applied = apply_top_level_limit_clamp(rewritten, max_rows)

    return rewritten.sql(dialect=dialect, comments=False), cost_check_sql, [], limit_probe_applied


class SqlGuardrail:
    """Engine-agnostic Gate-2 SQL AST validator and RLS/view_sql rewriter."""

    def __init__(self, config: GuardrailConfig | None = None) -> None:
        self._config = config or GuardrailConfig()

    @property
    def config(self) -> GuardrailConfig:
        return self._config

    def validate_and_rewrite(
        self,
        sql: str,
        context: GuardrailContext,
        *,
        dialect: str,
        max_rows: int | None = None,
    ) -> GuardrailDecision:
        """Run Gates 2.1–2.4 over AST and rewrite physical/logical tables with RLS subqueries."""
        root, readonly_violations = _validate_ast_readonly(
            sql,
            dialect=dialect,
            forbid_external_catalog=self._config.forbid_external_catalog,
        )
        if readonly_violations or root is None:
            return GuardrailDecision(
                passed=False,
                original_sql=sql,
                violations=tuple(readonly_violations),
            )

        root_scope = build_scope(root)
        if root_scope is None:
            return GuardrailDecision(
                passed=False,
                original_sql=sql,
                violations=(
                    GuardrailViolation(
                        code="scope_build_failed",
                        gate="gate_2_1_readonly",
                        message="无法构建 SQL 作用域树，请检查查询语法结构",
                    ),
                ),
            )

        table_index = _TableLookupIndex.build(context)
        metrics_by_code_cf = {k.casefold(): k for k in context.metrics_by_code}
        violations: list[GuardrailViolation] = []
        yellow_reasons: list[str] = []
        referenced_tables_ordered: list[str] = []
        referenced_tables_seen: set[str] = set()
        all_date_ranges: list[QueryDateRange] = []
        all_where_literals: list[WhereLiteralCondition] = []
        table_single_date: dict[str, date | object] = {}
        total_safe_cross_joins = 0

        scope_outputs: dict[int, _ScopeOutput] = {}
        expr_scope_outputs: dict[int, _ScopeOutput] = {}
        scope_bound_maps: dict[int, dict[str, _BoundSource]] = {}
        prebound_physical_maps: dict[int, dict[str, _BoundSource]] = {}

        for scope in root_scope.traverse():
            if not isinstance(scope.expression, exp.Select):
                continue
            phys_map: dict[str, _BoundSource] = {}
            for alias_name, (_node, source) in scope.selected_sources.items():
                if isinstance(source, exp.Table):
                    ref, err = table_index.resolve(source, context)
                    if err is None and ref is not None:
                        phys_map[alias_name.casefold()] = _BoundSource(
                            alias=alias_name, table_ref=ref, table_node=source
                        )
            prebound_physical_maps[id(scope)] = phys_map

        for scope in root_scope.traverse():
            expr = scope.expression
            if isinstance(expr, exp.Union):
                u_out = self._build_union_scope_output(scope, scope_outputs)
                scope_outputs[id(scope)] = u_out
                expr_scope_outputs[id(expr)] = u_out
                if isinstance(expr.parent, exp.Subquery):
                    expr_scope_outputs[id(expr.parent)] = u_out
                continue

            if isinstance(expr, exp.Subquery):
                sub_children = [*scope.derived_table_scopes, *scope.subquery_scopes]
                if sub_children and id(sub_children[0]) in scope_outputs:
                    s_out = scope_outputs[id(sub_children[0])]
                    scope_outputs[id(scope)] = s_out
                    expr_scope_outputs[id(expr)] = s_out
                continue

            if not isinstance(expr, exp.Select):
                continue

            bound_map: dict[str, _BoundSource] = {}
            fallback_ordered: list[_BoundSource] = []

            for alias_name, (_node, source) in scope.selected_sources.items():
                alias_cf = alias_name.casefold()
                if isinstance(source, exp.Table):
                    ref, err = table_index.resolve(source, context)
                    if err is not None or ref is None:
                        if err is not None:
                            violations.append(err)
                        continue
                    bs = _BoundSource(alias=alias_name, table_ref=ref, table_node=source)
                    bound_map[alias_cf] = bs
                    fallback_ordered.append(bs)
                    if ref not in referenced_tables_seen:
                        referenced_tables_seen.add(ref)
                        referenced_tables_ordered.append(ref)
                elif isinstance(source, Scope):
                    sub_out = scope_outputs.get(id(source))
                    if sub_out is None:
                        continue
                    bs = _BoundSource(alias=alias_name, scope_output=sub_out)
                    bound_map[alias_cf] = bs
                    fallback_ordered.append(bs)

            ordered_sources: list[_BoundSource] = []
            from_node = expr.args.get("from_")
            if isinstance(from_node, exp.From) and from_node.this is not None:
                from_alias = from_node.this.alias_or_name.casefold()
                if from_alias in bound_map:
                    ordered_sources.append(bound_map[from_alias])
            for j_node in expr.args.get("joins") or []:
                if j_node.this is not None:
                    j_alias = j_node.this.alias_or_name.casefold()
                    if j_alias in bound_map:
                        ordered_sources.append(bound_map[j_alias])
            if not ordered_sources:
                ordered_sources = fallback_ordered

            scope_bound_maps[id(scope)] = bound_map
            if violations:
                continue

            parent_chain: list[Mapping[str, _BoundSource]] = []
            p_scope = scope.parent
            while p_scope is not None:
                p_map = scope_bound_maps.get(id(p_scope)) or prebound_physical_maps.get(id(p_scope))
                if p_map is not None:
                    parent_chain.append(p_map)
                p_scope = p_scope.parent

            projections = [
                (_projection_output_name(p, idx), p) for idx, p in enumerate(expr.expressions)
            ]
            output_alias_set = {name.casefold() for name, _ in projections}

            if scope is root_scope:
                seen_out: set[str] = set()
                for out_name, _ in projections:
                    cf = out_name.casefold()
                    if cf in seen_out:
                        violations.append(
                            GuardrailViolation(
                                code="duplicate_output_column_name",
                                gate="gate_2_2_columns",
                                message=(
                                    f"最外层 SELECT 存在重复输出列名 '{out_name}'，"
                                    "请为各列指定唯一别名以防结果覆写或脱敏错位"
                                ),
                            )
                        )
                    seen_out.add(cf)
                if violations:
                    continue

            col_resolver: dict[int, tuple[_BoundSource, str]] = {}
            for col in _collect_own_select_columns(expr):
                if (
                    not col.table
                    and col.name.casefold() in output_alias_set
                    and _is_in_output_alias_clause(col, expr)
                ):
                    alias_restrict_err = _column_hits_restricted_physical(
                        col.name.casefold(), bound_map, context
                    )
                    if alias_restrict_err is not None:
                        violations.append(alias_restrict_err)
                    continue
                src, col_cf, col_err = _resolve_column_to_source(
                    col, bound_map, context, parent_chain
                )
                if col_err is not None or src is None:
                    if col_err is not None:
                        violations.append(col_err)
                    continue
                col_resolver[id(col)] = (src, col_cf)

            if violations:
                continue

            ranges, part_violations = _check_partition_pruning(
                expr, bound_map, col_resolver, context, self._config
            )
            if part_violations:
                violations.extend(part_violations)
                continue
            all_date_ranges.extend(ranges)
            for dr in ranges:
                cur_val: date | object = (
                    dr.start_date
                    if (dr.is_single_day and dr.start_date is not None)
                    else _MULTI_DAY
                )
                prev_val = table_single_date.get(dr.table_ref)
                if prev_val is None:
                    table_single_date[dr.table_ref] = cur_val
                elif prev_val is _MULTI_DAY or cur_val is _MULTI_DAY or prev_val != cur_val:
                    table_single_date[dr.table_ref] = _MULTI_DAY

            all_where_literals.extend(_extract_where_literals(expr, col_resolver, context))

            add_violations = _check_additivity_in_scope(
                expr,
                projections,
                col_resolver,
                context,
                table_single_date,
                expr_scope_outputs=expr_scope_outputs,
                metrics_by_code_cf=metrics_by_code_cf,
            )
            if add_violations:
                violations.extend(add_violations)
                continue

            join_violations, join_yellows, join_safe_cross = _check_joins_in_scope(
                expr, ordered_sources, bound_map, col_resolver, context, dialect=dialect
            )
            if join_violations:
                violations.extend(join_violations)
                continue
            yellow_reasons.extend(join_yellows)
            total_safe_cross_joins += join_safe_cross

            col_lineages_map: dict[str, _ExprLineage] = {}
            ordered_out_names: list[str] = []
            ordered_out_lineages: list[_ExprLineage] = []
            for out_name, proj in projections:
                out_cf = out_name.casefold()
                ordered_out_names.append(out_name)
                lin = _compute_expr_lineage(
                    proj,
                    col_resolver,
                    context,
                    expr_scope_outputs=expr_scope_outputs,
                    metrics_by_code_cf=metrics_by_code_cf,
                    output_alias=out_name,
                )
                ordered_out_lineages.append(lin)
                if out_cf in col_lineages_map:
                    prev_l = col_lineages_map[out_cf]
                    merged_add = (
                        prev_l.inferred_additivity
                        if prev_l.inferred_additivity == lin.inferred_additivity
                        else None
                    )
                    col_lineages_map[out_cf] = _ExprLineage(
                        referenced_columns=prev_l.referenced_columns | lin.referenced_columns,
                        direct_ref=None,
                        is_masked=prev_l.is_masked or lin.is_masked,
                        metric_codes=prev_l.metric_codes | lin.metric_codes,
                        inferred_additivity=merged_add,
                        reads_table_data=prev_l.reads_table_data or lin.reads_table_data,
                        is_count_agg=prev_l.is_count_agg and lin.is_count_agg,
                    )
                else:
                    col_lineages_map[out_cf] = lin

            preagg = _extract_preagg_info(expr, projections, bound_map, col_resolver)
            src_tables: set[str] = set()
            for bs in bound_map.values():
                if bs.table_ref is not None:
                    src_tables.add(bs.table_ref)
                elif bs.scope_output is not None:
                    src_tables.update(bs.scope_output.source_tables)
            s_out = _ScopeOutput(
                columns=col_lineages_map,
                ordered_names=tuple(ordered_out_names),
                ordered_lineages=tuple(ordered_out_lineages),
                preagg=preagg,
                source_tables=frozenset(src_tables),
            )
            scope_outputs[id(scope)] = s_out
            expr_scope_outputs[id(expr)] = s_out
            if isinstance(expr.parent, exp.Subquery):
                expr_scope_outputs[id(expr.parent)] = s_out

        if violations:
            return GuardrailDecision(
                passed=False,
                original_sql=sql,
                violations=tuple(violations),
                referenced_tables=tuple(referenced_tables_ordered),
            )

        root_output = scope_outputs.get(id(root_scope))
        outer_lineages: list[ColumnLineage] = []
        if root_output is not None:
            for idx, (out_name, lin) in enumerate(
                zip(root_output.ordered_names, root_output.ordered_lineages, strict=True)
            ):
                source_kind: ColumnSourceKind
                metric_code: str | None = None
                direct_table_ref: str | None = None
                direct_column_name: str | None = None
                canonical_metric = metrics_by_code_cf.get(out_name.casefold())
                if canonical_metric is not None:
                    source_kind = "metric"
                    metric_code = canonical_metric
                elif lin.direct_ref is not None:
                    source_kind = "column"
                    direct_table_ref, direct_column_name = lin.direct_ref
                else:
                    source_kind = "derived"
                outer_lineages.append(
                    ColumnLineage(
                        output_name=out_name,
                        output_index=idx,
                        source_kind=source_kind,
                        metric_code=metric_code,
                        direct_table_ref=direct_table_ref,
                        direct_column_name=direct_column_name,
                        referenced_columns=tuple(sorted(lin.referenced_columns)),
                        is_masked=lin.is_masked,
                        inferred_additivity=lin.inferred_additivity,
                        is_count_agg=lin.is_count_agg,
                    )
                )

        # Gate 2.1 anti-SELECT NULL / pure-constant fabrication block.
        if not referenced_tables_ordered or (
            root_output is not None
            and not any(lin.reads_table_data for lin in root_output.ordered_lineages)
        ):
            return GuardrailDecision(
                passed=False,
                original_sql=sql,
                violations=(
                    GuardrailViolation(
                        code="constant_only_query_forbidden",
                        gate="gate_2_1_readonly",
                        message=(
                            "禁止执行未读取业务表物理列或行计数的纯常量/SELECT NULL 查询，"
                            "请显式查询已授权业务列或 COUNT(*)"
                        ),
                    ),
                ),
                referenced_tables=tuple(referenced_tables_ordered),
            )

        route_violations = _check_single_metric_routes(
            outer_lineages, referenced_tables_ordered, context
        )
        if route_violations:
            return GuardrailDecision(
                passed=False,
                original_sql=sql,
                violations=tuple(route_violations),
                referenced_tables=tuple(referenced_tables_ordered),
            )

        has_top_level_group_by = isinstance(root, exp.Select) and root.args.get("group") is not None
        has_top_level_agg = isinstance(root, exp.Select) and any(
            isinstance(n, exp.AggFunc)
            and not _is_nested_subquery_node(n, proj)
            and not _is_inside_window(n, proj)
            for proj in root.expressions
            for n in proj.walk()
        )
        is_ungrouped_pure_agg = (
            isinstance(root, exp.Select) and not has_top_level_group_by and has_top_level_agg
        )
        effective_clamp_rows = None if is_ungrouped_pure_agg else max_rows

        rewritten_sql, cost_check_sql, rls_violations, limit_probe_applied = (
            _rewrite_tables_with_rls_and_views(
                root,
                context,
                table_index,
                dialect=dialect,
                forbid_external_catalog=self._config.forbid_external_catalog,
                max_rows=effective_clamp_rows,
            )
        )
        if rls_violations or rewritten_sql is None:
            return GuardrailDecision(
                passed=False,
                original_sql=sql,
                violations=tuple(rls_violations),
                referenced_tables=tuple(referenced_tables_ordered),
            )

        lane: GuardrailLane = "yellow" if yellow_reasons else "green"
        return GuardrailDecision(
            passed=True,
            original_sql=sql,
            rewritten_sql=rewritten_sql,
            cost_check_sql=cost_check_sql,
            lane=lane,
            yellow_reasons=tuple(dict.fromkeys(yellow_reasons)),
            referenced_tables=tuple(referenced_tables_ordered),
            date_ranges=tuple(all_date_ranges),
            column_lineages=tuple(outer_lineages),
            where_literals=tuple(all_where_literals),
            single_row_cross_join_safe=total_safe_cross_joins > 0,
            safe_cross_join_count=total_safe_cross_joins,
            has_top_level_group_by=has_top_level_group_by,
            has_top_level_agg=has_top_level_agg,
            limit_probe_applied=limit_probe_applied,
        )

    @staticmethod
    def _build_union_scope_output(
        scope: Scope,
        scope_outputs: Mapping[int, _ScopeOutput],
    ) -> _ScopeOutput:
        """Merge positional column lineages across UNION branches (propagating is_masked)."""
        branch_outputs = [
            scope_outputs[id(sub)] for sub in scope.set_operation_scopes if id(sub) in scope_outputs
        ]
        if not branch_outputs:
            return _ScopeOutput(
                columns={},
                ordered_names=(),
                ordered_lineages=(),
                preagg=_PreAggInfo(),
                source_tables=frozenset(),
            )
        first = branch_outputs[0]
        merged_cols: dict[str, _ExprLineage] = {}
        ordered_lineages: list[_ExprLineage] = []
        for idx, out_name in enumerate(first.ordered_names):
            refs: set[tuple[str, str]] = set()
            is_masked = False
            reads_table_data = False
            is_count_agg = True
            metric_codes: set[str] = set()
            direct_refs: set[tuple[str, str] | None] = set()
            additivities: set[Additivity | None] = set()
            for branch in branch_outputs:
                if idx < len(branch.ordered_lineages):
                    b_lin = branch.ordered_lineages[idx]
                    refs.update(b_lin.referenced_columns)
                    is_masked = is_masked or b_lin.is_masked
                    reads_table_data = reads_table_data or b_lin.reads_table_data
                    is_count_agg = is_count_agg and b_lin.is_count_agg
                    metric_codes.update(b_lin.metric_codes)
                    direct_refs.add(b_lin.direct_ref)
                    additivities.add(b_lin.inferred_additivity)
                else:
                    additivities.add(None)
                    is_count_agg = False
            unified_direct = next(iter(direct_refs)) if len(direct_refs) == 1 else None
            unified_add = next(iter(additivities)) if len(additivities) == 1 else None
            merged_lin = _ExprLineage(
                referenced_columns=frozenset(refs),
                direct_ref=unified_direct,
                is_masked=is_masked,
                metric_codes=frozenset(metric_codes),
                inferred_additivity=unified_add,
                reads_table_data=reads_table_data,
                is_count_agg=is_count_agg,
            )
            ordered_lineages.append(merged_lin)
            merged_cols[out_name.casefold()] = merged_lin
        all_tables: set[str] = set()
        for branch in branch_outputs:
            all_tables.update(branch.source_tables)
        return _ScopeOutput(
            columns=merged_cols,
            ordered_names=first.ordered_names,
            ordered_lineages=tuple(ordered_lineages),
            preagg=_PreAggInfo(),
            source_tables=frozenset(all_tables),
        )
