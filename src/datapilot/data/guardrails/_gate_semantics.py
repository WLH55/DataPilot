"""Gate 2.4: Three-state additivity, metric routes[], 1:1 pre-aggregation, and fan-out guards."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

from datapilot.data.guardrails._ast_common import (
    _BoundSource,
    _compute_expr_lineage,
    _ExprLineage,
    _extract_int_literal,
    _is_inside_window,
    _is_nested_subquery_node,
    _PreAggInfo,
    _projection_output_name,
    _ScopeOutput,
    _split_top_level_and,
    _strip_alias_and_parens,
    _unwrap_parens,
)
from datapilot.data.guardrails.models import (
    ColumnLineage,
    GuardrailContext,
    GuardrailViolation,
)
from datapilot.semantic.assets import JoinAsset, SingleMetricAsset


def _extract_preagg_info(
    select_expr: exp.Select,
    projections: Sequence[tuple[str, exp.Expr]],
    bound_sources: Mapping[str, _BoundSource],
    col_resolver: Mapping[int, tuple[_BoundSource, str]],
) -> _PreAggInfo:
    """Statically detect single-row scalar outputs and guaranteed 1:1 unique key sets."""
    has_group_by = select_expr.args.get("group") is not None
    has_agg = any(
        isinstance(node, exp.AggFunc)
        and not _is_nested_subquery_node(node, proj)
        and not _is_inside_window(node, proj)
        for _, proj in projections
        for node in proj.walk()
    )
    limit_expr = select_expr.args.get("limit")
    is_limit_one = False
    if isinstance(limit_expr, exp.Limit):
        limit_val = _extract_int_literal(limit_expr.expression)
        is_limit_one = limit_val == 1

    is_single_row = (not has_group_by and has_agg) or is_limit_one
    unique_sets: list[frozenset[str]] = []
    if is_single_row:
        unique_sets.append(frozenset())

    out_by_name: dict[str, str] = {}
    out_by_source_col: dict[tuple[str, str], str] = {}
    out_by_expr_sql: dict[str, str] = {}
    for out_name, proj in projections:
        out_cf = out_name.casefold()
        out_by_name[out_cf] = out_cf
        inner = _strip_alias_and_parens(proj)
        out_by_expr_sql[inner.sql().casefold()] = out_cf
        if isinstance(inner, exp.Column) and id(inner) in col_resolver:
            src, col_cf = col_resolver[id(inner)]
            out_by_source_col[(src.alias.casefold(), col_cf)] = out_cf

    group_node = select_expr.args.get("group")
    if isinstance(group_node, exp.Group) and not (
        group_node.args.get("rollup")
        or group_node.args.get("cube")
        or group_node.args.get("grouping_sets")
    ):
        gb_out_cols: set[str] = set()
        all_mapped = True
        for g_expr in group_node.expressions:
            g_inner = _unwrap_parens(g_expr)
            pos = _extract_int_literal(g_inner)
            if pos is not None and 1 <= pos <= len(projections):
                gb_out_cols.add(projections[pos - 1][0].casefold())
                continue
            if isinstance(g_inner, exp.Column):
                if id(g_inner) in col_resolver:
                    src, col_cf = col_resolver[id(g_inner)]
                    mapped = out_by_source_col.get((src.alias.casefold(), col_cf))
                    if mapped is not None:
                        gb_out_cols.add(mapped)
                        continue
                g_cf = g_inner.name.casefold()
                if g_cf in out_by_name:
                    gb_out_cols.add(g_cf)
                    continue
            mapped_expr = out_by_expr_sql.get(g_inner.sql().casefold())
            if mapped_expr is not None:
                gb_out_cols.add(mapped_expr)
                continue
            all_mapped = False
            break
        if all_mapped and gb_out_cols:
            unique_sets.append(frozenset(gb_out_cols))

    distinct_node = select_expr.args.get("distinct")
    if isinstance(distinct_node, exp.Distinct) and not distinct_node.args.get("on"):
        all_out = frozenset(name.casefold() for name, _ in projections)
        if all_out:
            unique_sets.append(all_out)

    if len(bound_sources) == 1:
        rn_partitions = _extract_row_number_one_partitions(select_expr, bound_sources)
        for pset in rn_partitions:
            mapped_p = {out_by_name[c] for c in pset if c in out_by_name}
            if len(mapped_p) == len(pset) and mapped_p:
                unique_sets.append(frozenset(mapped_p))

    return _PreAggInfo(is_single_row=is_single_row, unique_key_sets=tuple(unique_sets))


def _extract_row_number_one_partitions(
    select_expr: exp.Select,
    bound_sources: Mapping[str, _BoundSource],
) -> list[frozenset[str]]:
    """Detect outer `WHERE rn = 1` over inner `ROW_NUMBER() OVER (PARTITION BY ...) AS rn`."""
    where_node = select_expr.args.get("where")
    if not isinstance(where_node, exp.Where):
        return []
    rn_eq_one_cols: set[str] = set()
    for pred in _split_top_level_and(where_node.this):
        p = _unwrap_parens(pred)
        if not isinstance(p, exp.EQ):
            continue
        left, right = _unwrap_parens(p.this), _unwrap_parens(p.expression)
        if isinstance(left, exp.Column) and _extract_int_literal(right) == 1:
            rn_eq_one_cols.add(left.name.casefold())
        elif isinstance(right, exp.Column) and _extract_int_literal(left) == 1:
            rn_eq_one_cols.add(right.name.casefold())
    if not rn_eq_one_cols:
        return []

    from_node = select_expr.args.get("from_")
    if not isinstance(from_node, exp.From):
        return []
    src_node = from_node.this
    inner_select: exp.Select | None = None
    if isinstance(src_node, exp.Subquery) and isinstance(src_node.this, exp.Select):
        inner_select = src_node.this
    elif bound_sources:
        only_src = next(iter(bound_sources.values()))
        if not only_src.is_physical and isinstance(src_node, exp.Table):
            inner_select = _find_cte_select(select_expr, src_node.name)
    if inner_select is None:
        return []

    inner_direct_proj: dict[str, str] = {}
    for p_idx, p_expr in enumerate(inner_select.expressions):
        out_cf = _projection_output_name(p_expr, p_idx).casefold()
        inner_val = _strip_alias_and_parens(p_expr)
        if isinstance(inner_val, exp.Column):
            inner_direct_proj[inner_val.name.casefold()] = out_cf

    results: list[frozenset[str]] = []
    for expr in inner_select.expressions:
        if not isinstance(expr, exp.Alias):
            continue
        if expr.alias.casefold() not in rn_eq_one_cols:
            continue
        win = _unwrap_parens(expr.this)
        if not isinstance(win, exp.Window):
            continue
        func = win.this
        is_rn = isinstance(func, exp.RowNumber) or (
            isinstance(func, exp.Anonymous) and func.name.casefold() == "row_number"
        )
        if not is_rn:
            continue
        part_by = win.args.get("partition_by") or []
        projected_p_cols: set[str] = set()
        for part in part_by:
            p_inner = _unwrap_parens(part)
            if isinstance(p_inner, exp.Column):
                mapped = inner_direct_proj.get(p_inner.name.casefold())
                if mapped is None:
                    projected_p_cols.clear()
                    break
                projected_p_cols.add(mapped)
            else:
                projected_p_cols.clear()
                break
        if projected_p_cols:
            results.append(frozenset(projected_p_cols))
    return results


def _find_cte_select(node: exp.Expr, cte_name: str) -> exp.Select | None:
    target = cte_name.casefold()
    cur: exp.Expr | None = node
    while cur is not None:
        with_node = cur.args.get("with_")
        if isinstance(with_node, exp.With):
            for cte in with_node.expressions:
                if cte.alias_or_name.casefold() == target and isinstance(cte.this, exp.Select):
                    return cte.this
        cur = cur.parent
    return None


def _side_is_preaggregated(source: _BoundSource, key_cols: set[str]) -> bool:
    if source.scope_output is None:
        return False
    return any(uk <= key_cols for uk in source.scope_output.preagg.unique_key_sets)


def _side_is_single_row(source: _BoundSource) -> bool:
    return source.scope_output is not None and source.scope_output.preagg.is_single_row


def _check_additivity_in_scope(
    select_expr: exp.Select,
    projections: Sequence[tuple[str, exp.Expr]],
    col_resolver: Mapping[int, tuple[_BoundSource, str]],
    context: GuardrailContext,
    table_single_date: Mapping[str, date | object],
    *,
    expr_scope_outputs: Mapping[int, _ScopeOutput],
    metrics_by_code_cf: Mapping[str, str],
) -> list[GuardrailViolation]:
    """Gate 2.4a: enforce non_additive and semi_additive aggregation rules."""
    violations: list[GuardrailViolation] = []

    proj_lineages_by_alias: dict[str, _ExprLineage] = {}
    proj_lineages_by_pos: list[_ExprLineage] = []
    for out_name, proj in projections:
        p_lin = _compute_expr_lineage(
            proj,
            col_resolver,
            context,
            expr_scope_outputs=expr_scope_outputs,
            metrics_by_code_cf=metrics_by_code_cf,
            output_alias=out_name,
        )
        proj_lineages_by_alias[out_name.casefold()] = p_lin
        proj_lineages_by_pos.append(p_lin)

    grouped_direct_refs: set[tuple[str, str]] = set()
    group_node = select_expr.args.get("group")
    if isinstance(group_node, exp.Group):
        for g_expr in group_node.expressions:
            g_inner = _unwrap_parens(g_expr)
            pos = _extract_int_literal(g_inner)
            if pos is not None and 1 <= pos <= len(proj_lineages_by_pos):
                if proj_lineages_by_pos[pos - 1].direct_ref is not None:
                    grouped_direct_refs.add(proj_lineages_by_pos[pos - 1].direct_ref)  # type: ignore[arg-type]
                continue
            lin = _compute_expr_lineage(
                g_inner,
                col_resolver,
                context,
                expr_scope_outputs=expr_scope_outputs,
                metrics_by_code_cf=metrics_by_code_cf,
            )
            if lin.direct_ref is not None:
                grouped_direct_refs.add(lin.direct_ref)
            elif (
                not lin.referenced_columns
                and isinstance(g_inner, exp.Column)
                and not g_inner.table
                and g_inner.name.casefold() in proj_lineages_by_alias
            ):
                alias_direct = proj_lineages_by_alias[g_inner.name.casefold()].direct_ref
                if alias_direct is not None:
                    grouped_direct_refs.add(alias_direct)

    for node in select_expr.walk(
        prune=lambda n: (
            n is not select_expr and isinstance(n, (exp.Select, exp.Subquery, exp.Union))
        )
    ):
        if not isinstance(node, (exp.Avg, exp.Sum)):
            continue
        arg = node.this
        if arg is None:
            continue
        lin = _compute_expr_lineage(
            arg,
            col_resolver,
            context,
            expr_scope_outputs=expr_scope_outputs,
            metrics_by_code_cf=metrics_by_code_cf,
        )
        agg_name = "AVG" if isinstance(node, exp.Avg) else "SUM"

        for ref, col_name in sorted(lin.referenced_columns):
            col_asset = context.allowed_columns_by_table.get(ref, {}).get(col_name.casefold())
            if col_asset is None or col_asset.additivity is None:
                continue
            if col_asset.additivity == "non_additive":
                violations.append(
                    GuardrailViolation(
                        code="non_additive_aggregation_forbidden",
                        gate="gate_2_4_additivity",
                        message=(
                            f"字段 {ref}.{col_name} 为不可加比率（non_additive），"
                            f"禁止直接套用 {agg_name}() 聚合，请由分子与分母分别汇总后再相除"
                        ),
                    )
                )
            elif col_asset.additivity == "semi_additive" and isinstance(node, exp.Sum):
                tbl = context.tables.get(ref)
                part_col = tbl.partition_column if tbl is not None else None
                grouped_by_time = part_col is not None and any(
                    r == ref and c.casefold() == part_col.casefold() for r, c in grouped_direct_refs
                )
                is_single_day = isinstance(table_single_date.get(ref), date)
                if not is_single_day and not grouped_by_time:
                    violations.append(
                        GuardrailViolation(
                            code="semi_additive_sum_across_time",
                            gate="gate_2_4_additivity",
                            message=(
                                f"字段 {ref}.{col_name} 为半可加指标（semi_additive），"
                                "禁止跨多个日期直接 SUM() 累加，请限定单日或按裸日期列分组展示"
                            ),
                        )
                    )

        for m_code in sorted(lin.metric_codes):
            metric = context.metrics_by_code.get(m_code)
            if metric is None:
                continue
            if metric.additivity == "non_additive":
                violations.append(
                    GuardrailViolation(
                        code="non_additive_aggregation_forbidden",
                        gate="gate_2_4_additivity",
                        message=(
                            f"官方指标 '{metric.code}'（{metric.name}）为不可加比率，"
                            f"禁止在外层直接套用 {agg_name}()"
                        ),
                    )
                )
            elif metric.additivity == "semi_additive" and isinstance(node, exp.Sum):
                ref_tables = {ref for ref, _ in lin.referenced_columns}
                all_safe = bool(ref_tables) and all(
                    isinstance(table_single_date.get(ref), date)
                    or (
                        context.tables.get(ref) is not None
                        and context.tables[ref].partition_column is not None
                        and any(
                            r == ref
                            and c.casefold()
                            == (context.tables[ref].partition_column or "").casefold()
                            for r, c in grouped_direct_refs
                        )
                    )
                    for ref in ref_tables
                )
                if not all_safe:
                    violations.append(
                        GuardrailViolation(
                            code="semi_additive_sum_across_time",
                            gate="gate_2_4_additivity",
                            message=(
                                f"官方指标 '{metric.code}'（{metric.name}）为半可加指标，"
                                "禁止跨日期直接 SUM() 累加"
                            ),
                        )
                    )

    return violations


def _extract_equi_join_pairs(
    on_expr: exp.Expr | None,
    left_aliases: set[str],
    right_alias: str,
    col_resolver: Mapping[int, tuple[_BoundSource, str]],
) -> list[tuple[str, str, str]]:
    """Extract (left_alias_cf, left_col_cf, right_col_cf) equality pairs from ON."""
    pairs: list[tuple[str, str, str]] = []
    for pred in _split_top_level_and(on_expr):
        p = _unwrap_parens(pred)
        if not isinstance(p, exp.EQ):
            continue
        left, right = _unwrap_parens(p.this), _unwrap_parens(p.expression)
        if not (isinstance(left, exp.Column) and isinstance(right, exp.Column)):
            continue
        if id(left) not in col_resolver or id(right) not in col_resolver:
            continue
        l_src, l_col = col_resolver[id(left)]
        r_src, r_col = col_resolver[id(right)]
        la, ra = l_src.alias.casefold(), r_src.alias.casefold()
        if la in left_aliases and ra == right_alias:
            pairs.append((la, l_col, r_col))
        elif ra in left_aliases and la == right_alias:
            pairs.append((ra, r_col, l_col))
    return pairs


def _source_underlying_table(
    source: _BoundSource,
    col_cf: str,
) -> tuple[str | None, str | None]:
    if source.is_physical and source.table_ref is not None:
        return source.table_ref, col_cf
    if source.scope_output is not None:
        lin = source.scope_output.columns.get(col_cf)
        if lin is not None and lin.direct_ref is not None:
            return lin.direct_ref[0], lin.direct_ref[1].casefold()
    return None, None


def _normalize_predicate_signature(pred: exp.Expr) -> tuple[str, ...] | None:
    """Normalize atomic predicates (col=lit, col IS NULL, col1 op col2) for semantic matching."""
    p = _unwrap_parens(pred)
    if isinstance(p, exp.Is):
        left = _unwrap_parens(p.this)
        if isinstance(left, exp.Column):
            return ("IS", left.name.casefold(), p.expression.sql().casefold())
    if isinstance(p, exp.Not) and isinstance(_unwrap_parens(p.this), exp.Is):
        inner_is = _unwrap_parens(p.this)
        if isinstance(inner_is, exp.Is) and isinstance(_unwrap_parens(inner_is.this), exp.Column):
            col = _unwrap_parens(inner_is.this)
            assert isinstance(col, exp.Column)
            return ("NOT_IS", col.name.casefold(), inner_is.expression.sql().casefold())
    if isinstance(p, (exp.EQ, exp.NEQ, exp.GTE, exp.GT, exp.LTE, exp.LT)):
        l_node, r_node = _unwrap_parens(p.this), _unwrap_parens(p.expression)
        op = type(p).__name__
        if isinstance(l_node, exp.Column) and isinstance(r_node, exp.Literal):
            return (op, l_node.name.casefold(), str(r_node.this).casefold())
        if isinstance(r_node, exp.Column) and isinstance(l_node, exp.Literal):
            flip = {"EQ": "EQ", "NEQ": "NEQ", "GTE": "LTE", "GT": "LT", "LTE": "GTE", "LT": "GT"}
            return (flip[op], r_node.name.casefold(), str(l_node.this).casefold())
        if isinstance(l_node, exp.Column) and isinstance(r_node, exp.Column):
            if l_node.name.casefold() == r_node.name.casefold() and (
                (l_node.table or "").casefold() == (r_node.table or "").casefold()
            ):
                return None
            return (op, l_node.name.casefold(), r_node.name.casefold())
    if isinstance(p, exp.Between):
        target = _unwrap_parens(p.this)
        lo = _unwrap_parens(p.args["low"]) if isinstance(p.args.get("low"), exp.Expr) else None
        hi = _unwrap_parens(p.args["high"]) if isinstance(p.args.get("high"), exp.Expr) else None
        if (
            isinstance(target, exp.Column)
            and isinstance(lo, exp.Column)
            and isinstance(hi, exp.Column)
        ):
            return ("BETWEEN", target.name.casefold(), lo.name.casefold(), hi.name.casefold())
    return None


def _extra_condition_satisfied(
    join_asset: JoinAsset,
    on_expr: exp.Expr | None,
    where_expr: exp.Expr | None,
    *,
    is_inner: bool,
    dialect: str,
) -> bool:
    """Verify normalized predicates required by join_asset.extra_condition appear in SQL."""
    if not join_asset.extra_condition:
        return True
    try:
        extra_ast = sqlglot.parse_one(join_asset.extra_condition, read=dialect)
    except SqlglotError:
        return True

    req_preds = _split_top_level_and(extra_ast)
    present_preds: list[exp.Expr] = []
    if on_expr is not None:
        present_preds.extend(_split_top_level_and(on_expr))
    if is_inner and where_expr is not None:
        present_preds.extend(_split_top_level_and(where_expr))

    present_sigs = {
        sig for p in present_preds if (sig := _normalize_predicate_signature(p)) is not None
    }
    expanded_sigs = set(present_sigs)
    for sig in list(present_sigs):
        if sig[0] == "BETWEEN" and len(sig) == 4:
            expanded_sigs.add(("GTE", sig[1], sig[2]))
            expanded_sigs.add(("LTE", sig[1], sig[3]))
            expanded_sigs.add(("LTE", sig[2], sig[1]))
            expanded_sigs.add(("GTE", sig[3], sig[1]))
        elif sig[0] in ("GTE", "LTE", "GT", "LT") and len(sig) == 3:
            flip = {"GTE": "LTE", "LTE": "GTE", "GT": "LT", "LT": "GT"}
            expanded_sigs.add((flip[sig[0]], sig[2], sig[1]))

    present_cols: set[str] = {
        c.name.casefold() for p in present_preds for c in p.find_all(exp.Column) if c.name
    }

    for req in req_preds:
        req_sig = _normalize_predicate_signature(req)
        if req_sig is not None:
            if req_sig[0] == "BETWEEN" and len(req_sig) == 4:
                has_pair = ("GTE", req_sig[1], req_sig[2]) in expanded_sigs and (
                    "LTE",
                    req_sig[1],
                    req_sig[3],
                ) in expanded_sigs
                if req_sig not in expanded_sigs and not has_pair:
                    return False
            elif req_sig not in expanded_sigs:
                return False
        else:
            req_cols = {c.name.casefold() for c in req.find_all(exp.Column) if c.name}
            if req_cols and not (req_cols <= present_cols):
                return False
    return True


def _match_registered_join(
    left_table_ref: str,
    right_table_ref: str,
    key_pairs: set[tuple[str, str]],
    context: GuardrailContext,
    on_expr: exp.Expr | None,
    where_expr: exp.Expr | None,
    *,
    is_inner: bool,
    dialect: str,
) -> tuple[JoinAsset | None, bool, bool]:
    """Find matching JoinAsset. Returns (join_asset, is_reversed, extra_ok)."""
    for join in context.joins.values():
        reg_pairs = {(c.left_column.casefold(), c.right_column.casefold()) for c in join.on}
        if (
            join.left_table_ref == left_table_ref
            and join.right_table_ref == right_table_ref
            and reg_pairs <= key_pairs
        ):
            extra_ok = _extra_condition_satisfied(
                join, on_expr, where_expr, is_inner=is_inner, dialect=dialect
            )
            return join, False, extra_ok
        rev_pairs = {(c.right_column.casefold(), c.left_column.casefold()) for c in join.on}
        if (
            join.left_table_ref == right_table_ref
            and join.right_table_ref == left_table_ref
            and rev_pairs <= key_pairs
        ):
            extra_ok = _extra_condition_satisfied(
                join, on_expr, where_expr, is_inner=is_inner, dialect=dialect
            )
            return join, True, extra_ok
    return None, False, True


def _check_joins_in_scope(
    select_expr: exp.Select,
    ordered_sources: Sequence[_BoundSource],
    bound_sources: Mapping[str, _BoundSource],
    col_resolver: Mapping[int, tuple[_BoundSource, str]],
    context: GuardrailContext,
    *,
    dialect: str,
) -> tuple[list[GuardrailViolation], list[str], int]:
    """Gate 2.4b: enforce join fan-out protection and yellow-lane 1:1 pre-aggregation."""
    violations: list[GuardrailViolation] = []
    yellow_reasons: list[str] = []
    safe_cross_count = 0

    joins = list(select_expr.args.get("joins") or [])
    if not joins or not ordered_sources:
        return violations, yellow_reasons, safe_cross_count

    where_node = select_expr.args.get("where")
    where_expr = where_node.this if isinstance(where_node, exp.Where) else None
    left_aliases: set[str] = {ordered_sources[0].alias.casefold()}

    for idx, join in enumerate(joins):
        if idx + 1 >= len(ordered_sources):
            break
        right_src = ordered_sources[idx + 1]
        right_alias = right_src.alias.casefold()
        join_kind = (join.kind or "").upper()
        join_side = (join.side or "").upper()
        on_expr = join.args.get("on")
        using_cols = [c.name.casefold() for c in (join.args.get("using") or []) if c.name]

        if join_kind == "CROSS" or (on_expr is None and not using_cols):
            left_single = len(left_aliases) == 1 and _side_is_single_row(
                bound_sources[next(iter(left_aliases))]
            )
            right_single = _side_is_single_row(right_src)
            if left_single or right_single:
                safe_cross_count += 1
                left_aliases.add(right_alias)
                continue
            violations.append(
                GuardrailViolation(
                    code="cartesian_join_forbidden",
                    gate="gate_2_4_join",
                    message=(
                        f"禁止对多行表执行无条件 CROSS JOIN / 笛卡尔积"
                        f"（关联右侧 '{right_src.alias}'），"
                        "请添加等值 ON 关联条件或确保其中一侧为单行汇总"
                    ),
                )
            )
            left_aliases.add(right_alias)
            continue

        equi_pairs = _extract_equi_join_pairs(on_expr, left_aliases, right_alias, col_resolver)
        if using_cols:
            for u_col in using_cols:
                for la in sorted(left_aliases):
                    l_src = bound_sources[la]
                    if (
                        l_src.is_physical
                        and l_src.table_ref is not None
                        and u_col in context.allowed_columns_by_table.get(l_src.table_ref, {})
                    ) or (l_src.scope_output is not None and u_col in l_src.scope_output.columns):
                        equi_pairs.append((la, u_col, u_col))
                        break

        if not equi_pairs:
            violations.append(
                GuardrailViolation(
                    code="join_missing_equi_condition",
                    gate="gate_2_4_join",
                    message=(
                        f"JOIN '{right_src.alias}' 缺少有效的等值关联键（ON l.key = r.key），"
                        "为防止笛卡尔积翻倍已拦截"
                    ),
                )
            )
            left_aliases.add(right_alias)
            continue

        left_keys_by_alias: dict[str, set[str]] = {}
        right_keys: set[str] = set()
        for la, l_col, r_col in equi_pairs:
            left_keys_by_alias.setdefault(la, set()).add(l_col)
            right_keys.add(r_col)

        is_inner = join_side in ("", "INNER")
        matched_join: JoinAsset | None = None
        matched_reversed = False
        matched_extra_ok = True
        matched_left_ref: str | None = None
        matched_right_ref: str | None = None

        for la in left_keys_by_alias:
            l_src = bound_sources[la]
            pair_map: dict[tuple[str, str], set[tuple[str, str]]] = {}
            for pair_la, l_col, r_col in equi_pairs:
                if pair_la != la:
                    continue
                lt_ref, lt_col = _source_underlying_table(l_src, l_col)
                rt_ref, rt_col = _source_underlying_table(right_src, r_col)
                if lt_ref and lt_col and rt_ref and rt_col:
                    pair_map.setdefault((lt_ref, rt_ref), set()).add((lt_col, rt_col))
            for (lt_ref, rt_ref), kpairs in pair_map.items():
                j_asset, is_rev, extra_ok = _match_registered_join(
                    lt_ref,
                    rt_ref,
                    kpairs,
                    context,
                    on_expr,
                    where_expr,
                    is_inner=is_inner,
                    dialect=dialect,
                )
                if j_asset is not None:
                    matched_join = j_asset
                    matched_reversed = is_rev
                    matched_extra_ok = extra_ok
                    matched_left_ref = lt_ref
                    matched_right_ref = rt_ref
                    break
            if matched_join is not None:
                break

        right_preagg = _side_is_preaggregated(right_src, right_keys)
        left_preagg = bool(left_keys_by_alias) and all(
            _side_is_preaggregated(bound_sources[la], l_keys)
            for la, l_keys in left_keys_by_alias.items()
        )

        if matched_join is not None:
            if not matched_extra_ok:
                violations.append(
                    GuardrailViolation(
                        code="join_missing_extra_condition",
                        gate="gate_2_4_join",
                        message=(
                            f"已登记关联边 {matched_left_ref} -> {matched_right_ref} "
                            f"要求附带业务条件 ({matched_join.extra_condition})，"
                            "当前 SQL 缺失或语义不匹配"
                        ),
                    )
                )
                left_aliases.add(right_alias)
                continue

            card = matched_join.cardinality
            if card == "one_to_one":
                left_aliases.add(right_alias)
                continue

            if card == "many_to_many":
                if left_preagg and right_preagg:
                    left_aliases.add(right_alias)
                    continue
                violations.append(
                    GuardrailViolation(
                        code="join_fanout_risk",
                        gate="gate_2_4_join",
                        message=(
                            f"关联边 {matched_left_ref} <-> {matched_right_ref} "
                            "为多对多（many_to_many），"
                            "两侧必须先各自在 CTE/子查询中按连接键预聚合到 1:1 后再连"
                        ),
                    )
                )
                left_aliases.add(right_alias)
                continue

            right_is_unique = (card == "many_to_one" and not matched_reversed) or (
                card == "one_to_many" and matched_reversed
            )
            left_is_unique = not right_is_unique

            if join_side == "RIGHT":
                if left_is_unique or left_preagg:
                    left_aliases.add(right_alias)
                    continue
                violations.append(
                    GuardrailViolation(
                        code="join_fanout_risk",
                        gate="gate_2_4_join",
                        message=(
                            f"RIGHT JOIN 关联 {matched_left_ref} -> {matched_right_ref} "
                            "左侧为多行侧存在放大风险，请先在 CTE 中将左侧按连接键预聚合到 1:1"
                        ),
                    )
                )
                left_aliases.add(right_alias)
                continue

            if join_side == "FULL":
                if left_preagg and right_preagg:
                    left_aliases.add(right_alias)
                    continue
                violations.append(
                    GuardrailViolation(
                        code="join_fanout_risk",
                        gate="gate_2_4_join",
                        message=(
                            f"FULL OUTER JOIN {matched_left_ref} <-> {matched_right_ref} "
                            "要求两侧先按连接键预聚合到 1:1 防翻倍"
                        ),
                    )
                )
                left_aliases.add(right_alias)
                continue

            if right_is_unique or right_preagg:
                left_aliases.add(right_alias)
                continue
            violations.append(
                GuardrailViolation(
                    code="join_fanout_risk",
                    gate="gate_2_4_join",
                    message=(
                        f"关联 {matched_left_ref} -> {matched_right_ref} 右侧存在一对多放大风险，"
                        "请先在 CTE/子查询中将右侧按连接键预聚合到 1:1，或调整为合法方向"
                    ),
                )
            )
            left_aliases.add(right_alias)
            continue

        if left_preagg and right_preagg:
            left_label = ", ".join(sorted(left_keys_by_alias))
            keys_label = ", ".join(sorted(right_keys))
            yellow_reasons.append(
                f"未登记探索连表 ({left_label} JOIN {right_src.alias})：两侧已按连接键 "
                f"({keys_label}) 预聚合到 1:1，结果属未认证探索口径"
            )
            left_aliases.add(right_alias)
            continue

        missing_sides: list[str] = []
        if not left_preagg:
            missing_sides.append(f"左侧 ({', '.join(sorted(left_keys_by_alias))})")
        if not right_preagg:
            missing_sides.append(f"右侧 ({right_src.alias})")
        violations.append(
            GuardrailViolation(
                code="unregistered_join_requires_preagg",
                gate="gate_2_4_join",
                message=(
                    "未登记关联边的黄标探索连表要求两侧先按连接键 "
                    f"({', '.join(sorted(right_keys))}) "
                    "各自在 CTE/子查询中 GROUP BY 或 DISTINCT 预聚合到 1:1；"
                    f"当前未满足预聚合: {'、'.join(missing_sides)}"
                ),
            )
        )
        left_aliases.add(right_alias)

    return violations, yellow_reasons, safe_cross_count


def _check_single_metric_routes(
    outer_lineages: Sequence[ColumnLineage],
    referenced_tables: Sequence[str],
    context: GuardrailContext,
) -> list[GuardrailViolation]:
    """Gate 2.4c: validate SingleMetricAsset routes[] membership and mutual exclusivity."""
    violations: list[GuardrailViolation] = []
    all_ref_set = set(referenced_tables)
    for col_lin in outer_lineages:
        if col_lin.source_kind != "metric" or col_lin.metric_code is None:
            continue
        metric = context.metrics_by_code.get(col_lin.metric_code)
        if not isinstance(metric, SingleMetricAsset):
            continue
        route_tables = {route.table_ref for route in metric.routes}
        used_tables = {ref for ref, _ in col_lin.referenced_columns}
        if not used_tables:
            continue
        invalid_tables = used_tables - route_tables
        if invalid_tables:
            violations.append(
                GuardrailViolation(
                    code="metric_route_mismatch",
                    gate="gate_2_4_routes",
                    message=(
                        f"官方单表指标 '{metric.code}'（{metric.name}）仅允许从认证路线表 "
                        f"{sorted(route_tables)} 计算，当前使用了未授权表 {sorted(invalid_tables)}"
                    ),
                )
            )
        mixed_routes = all_ref_set & route_tables
        if len(mixed_routes) > 1:
            violations.append(
                GuardrailViolation(
                    code="metric_multiple_routes_mixed",
                    gate="gate_2_4_routes",
                    message=(
                        f"官方单表指标 '{metric.code}'（{metric.name}）"
                        "的多条 routes[] 为严格多选一，"
                        f"禁止在单条 SQL 中混用多张路线表 {sorted(mixed_routes)}"
                    ),
                )
            )
    return violations
