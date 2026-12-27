"""Gate 2.3: Top-level bare-column partition pruning, date-span evaluation, and WHERE literals."""

from __future__ import annotations

import calendar
from collections.abc import Iterable, Mapping
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlglot import exp

from datapilot.data.guardrails._ast_common import (
    _BoundSource,
    _extract_int_literal,
    _split_top_level_and,
    _unwrap_parens,
)
from datapilot.data.guardrails.models import (
    GuardrailConfig,
    GuardrailContext,
    GuardrailViolation,
    QueryDateRange,
    WhereLiteralCondition,
)
from datapilot.semantic.assets import TableAsset

_ISO_DATE_LENGTH = 10
_ANON_DATE_DELTA_FUNCS: dict[str, tuple[str, int]] = {
    "days_sub": ("day", -1),
    "days_add": ("day", 1),
    "weeks_sub": ("week", -1),
    "weeks_add": ("week", 1),
    "months_sub": ("month", -1),
    "months_add": ("month", 1),
    "years_sub": ("year", -1),
    "years_add": ("year", 1),
}


def _table_today(table: TableAsset, reference_now: datetime | None) -> date:
    tz = ZoneInfo(table.timezone)
    if reference_now is None:
        return datetime.now(tz).date()
    if reference_now.tzinfo is None:
        return reference_now.replace(tzinfo=tz).date()
    return reference_now.astimezone(tz).date()


def _parse_iso_date(raw: str) -> date | None:
    cleaned = raw.strip()
    if len(cleaned) < _ISO_DATE_LENGTH:
        return None
    try:
        return date.fromisoformat(cleaned[:_ISO_DATE_LENGTH])
    except ValueError:
        return None


def _shift_months(base: date, months: int) -> date:
    total = (base.year * 12 + (base.month - 1)) + months
    year, month_idx = divmod(total, 12)
    month = month_idx + 1
    day = min(base.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def _extract_interval_delta(node: exp.Expr) -> tuple[str, int] | None:
    if isinstance(node, exp.Paren):
        return _extract_interval_delta(node.this)
    if isinstance(node, exp.Interval):
        raw_val = _extract_int_literal(node.this)
        if raw_val is None:
            return None
        unit = node.unit.name.casefold() if isinstance(node.unit, exp.Expr) else ""
        if not unit and isinstance(node.args.get("unit"), exp.Expr):
            unit = node.args["unit"].sql().casefold()
        return (unit, raw_val)
    return None


def _apply_date_delta(base: date, unit: str, amount: int) -> date | None:
    norm = unit.rstrip("s").casefold()
    if norm in ("day", "d"):
        return base + timedelta(days=amount)
    if norm in ("week", "wk"):
        return base + timedelta(days=amount * 7)
    if norm in ("month", "mon"):
        return _shift_months(base, amount)
    if norm in ("quarter", "qtr"):
        return _shift_months(base, amount * 3)
    if norm in ("year", "yr"):
        return _shift_months(base, amount * 12)
    base_dt = datetime(base.year, base.month, base.day)
    if norm in ("hour", "hr"):
        return (base_dt + timedelta(hours=amount)).date()
    if norm in ("minute", "min"):
        return (base_dt + timedelta(minutes=amount)).date()
    if norm in ("second", "sec"):
        return (base_dt + timedelta(seconds=amount)).date()
    return None


def _eval_date_expr(node: exp.Expr | None, today: date) -> date | None:
    """Statically evaluate date literals and standard relative date expressions."""
    if node is None:
        return None
    if isinstance(node, exp.Paren):
        return _eval_date_expr(node.this, today)
    if isinstance(node, exp.Literal):
        if node.is_string:
            return _parse_iso_date(str(node.this))
        raw_num = str(node.this).strip()
        if len(raw_num) == 8 and raw_num.isdigit():
            return _parse_iso_date(f"{raw_num[:4]}-{raw_num[4:6]}-{raw_num[6:8]}")
        return None
    if isinstance(node, (exp.CurrentDate, exp.CurrentTimestamp)):
        return today
    if isinstance(node, exp.Anonymous):
        fn_cf = node.name.casefold()
        if fn_cf in {"curdate", "current_date", "now", "current_timestamp", "today"}:
            return today
        if fn_cf in {"to_date", "date"} and node.expressions:
            return _eval_date_expr(node.expressions[0], today)
        if fn_cf in _ANON_DATE_DELTA_FUNCS and len(node.expressions) == 2:
            unit, sign = _ANON_DATE_DELTA_FUNCS[fn_cf]
            base = _eval_date_expr(node.expressions[0], today)
            amount = _extract_int_literal(node.expressions[1])
            if base is not None and amount is not None:
                return _apply_date_delta(base, unit, sign * amount)
        return None
    if isinstance(node, exp.Cast):
        return _eval_date_expr(node.this, today)
    if isinstance(node, (exp.Date, exp.DateStrToDate, exp.StrToDate, exp.TsOrDsToDate)):
        return _eval_date_expr(node.this, today)
    if isinstance(node, (exp.DateSub, exp.DateAdd)):
        base = _eval_date_expr(node.this, today)
        if base is None:
            return None
        sign = -1 if isinstance(node, exp.DateSub) else 1
        interval = _extract_interval_delta(node.expression)
        if interval is not None:
            return _apply_date_delta(base, interval[0], sign * interval[1])
        amount = _extract_int_literal(node.expression)
        if amount is not None:
            unit_arg = node.args.get("unit")
            unit = unit_arg.sql().casefold() if isinstance(unit_arg, exp.Expr) else "day"
            return _apply_date_delta(base, unit, sign * amount)
        return None
    if isinstance(node, (exp.Sub, exp.Add)):
        base = _eval_date_expr(node.this, today)
        interval = _extract_interval_delta(node.expression)
        if base is not None and interval is not None:
            sign = -1 if isinstance(node, exp.Sub) else 1
            return _apply_date_delta(base, interval[0], sign * interval[1])
    return None


def _is_scalar_subquery(node: exp.Expr) -> bool:
    inner = _unwrap_parens(node)
    return isinstance(inner, exp.Subquery) and isinstance(inner.this, (exp.Select, exp.Union))


def _has_same_scope_column(node: exp.Expr) -> bool:
    for sub in node.walk(prune=lambda n: isinstance(n, (exp.Select, exp.Subquery, exp.Union))):
        if isinstance(sub, exp.Column):
            return True
    return False


def _check_partition_pruning(
    select_expr: exp.Select,
    bound_sources: Mapping[str, _BoundSource],
    col_resolver: Mapping[int, tuple[_BoundSource, str]],
    context: GuardrailContext,
    config: GuardrailConfig,
) -> tuple[list[QueryDateRange], list[GuardrailViolation]]:
    """Gate 2.3: enforce top-level bare-column partition filter and max span."""
    violations: list[GuardrailViolation] = []
    date_ranges: list[QueryDateRange] = []

    partitioned_sources: list[tuple[str, _BoundSource, TableAsset, str]] = []
    for alias_cf, src in bound_sources.items():
        if not src.is_physical or src.table_ref is None:
            continue
        tbl = context.tables[src.table_ref]
        if tbl.partition_column:
            partitioned_sources.append((alias_cf, src, tbl, tbl.partition_column.casefold()))

    if not partitioned_sources:
        return date_ranges, violations

    shared_predicates: list[exp.Expr] = []
    left_join_right_predicates: dict[str, list[exp.Expr]] = {}
    where_node = select_expr.args.get("where")
    if isinstance(where_node, exp.Where):
        shared_predicates.extend(_split_top_level_and(where_node.this))
    for join in select_expr.args.get("joins") or []:
        side = (join.side or "").upper()
        on_node = join.args.get("on")
        if on_node is None:
            continue
        if side in ("", "INNER"):
            shared_predicates.extend(_split_top_level_and(on_node))
        elif side == "LEFT" and join.this is not None:
            r_alias = join.this.alias_or_name.casefold()
            left_join_right_predicates.setdefault(r_alias, []).extend(_split_top_level_and(on_node))

    def _is_bare_target_col(node: exp.Expr, target_alias_cf: str, part_col_cf: str) -> bool:
        inner = _unwrap_parens(node)
        if not isinstance(inner, exp.Column) or id(inner) not in col_resolver:
            return False
        src, col_cf = col_resolver[id(inner)]
        return src.alias.casefold() == target_alias_cf and col_cf == part_col_cf

    def _mentions_target_col(node: exp.Expr, target_alias_cf: str, part_col_cf: str) -> bool:
        for sub in node.walk():
            if isinstance(sub, exp.Column) and id(sub) in col_resolver:
                src, col_cf = col_resolver[id(sub)]
                if src.alias.casefold() == target_alias_cf and col_cf == part_col_cf:
                    return True
        return False

    for alias_cf, _src, tbl, part_col_cf in partitioned_sources:
        today = _table_today(tbl, context.reference_now)
        predicates = [*shared_predicates, *left_join_right_predicates.get(alias_cf, ())]

        has_lower = False
        has_upper = False
        has_bare_predicate = False
        invalid_bound_found = False
        lower_dates: list[date] = []
        upper_dates: list[date] = []
        dynamic_lower = False
        dynamic_upper = False

        for pred in predicates:
            p = _unwrap_parens(pred)
            if isinstance(p, exp.EQ):
                val_node: exp.Expr | None = None
                if _is_bare_target_col(p.this, alias_cf, part_col_cf):
                    val_node = p.expression
                elif _is_bare_target_col(p.expression, alias_cf, part_col_cf):
                    val_node = p.this
                if val_node is not None and not _has_same_scope_column(val_node):
                    d = _eval_date_expr(val_node, today)
                    if d is not None:
                        has_bare_predicate = True
                        has_lower = True
                        has_upper = True
                        lower_dates.append(d)
                        upper_dates.append(d)
                    elif _is_scalar_subquery(val_node):
                        has_bare_predicate = True
                        has_lower = True
                        has_upper = True
                        dynamic_lower = True
                        dynamic_upper = True
                    else:
                        invalid_bound_found = True
            elif isinstance(p, exp.In) and _is_bare_target_col(p.this, alias_cf, part_col_cf):
                if p.expressions and not any(_has_same_scope_column(e) for e in p.expressions):
                    parsed_vals = [_eval_date_expr(item, today) for item in p.expressions]
                    if all(item is not None for item in parsed_vals):
                        non_null = [item for item in parsed_vals if item is not None]
                        has_bare_predicate = True
                        has_lower = True
                        has_upper = True
                        lower_dates.append(min(non_null))
                        upper_dates.append(max(non_null))
                    elif all(
                        item is not None or _is_scalar_subquery(expr_i)
                        for item, expr_i in zip(parsed_vals, p.expressions, strict=True)
                    ):
                        has_bare_predicate = True
                        has_lower = True
                        has_upper = True
                        dynamic_lower = True
                        dynamic_upper = True
                    else:
                        invalid_bound_found = True
            elif isinstance(p, exp.Between) and _is_bare_target_col(p.this, alias_cf, part_col_cf):
                lo_node = p.args.get("low")
                hi_node = p.args.get("high")
                if (
                    isinstance(lo_node, exp.Expr)
                    and isinstance(hi_node, exp.Expr)
                    and not _has_same_scope_column(lo_node)
                    and not _has_same_scope_column(hi_node)
                ):
                    d_lo = _eval_date_expr(lo_node, today)
                    d_hi = _eval_date_expr(hi_node, today)
                    lo_ok = d_lo is not None or _is_scalar_subquery(lo_node)
                    hi_ok = d_hi is not None or _is_scalar_subquery(hi_node)
                    if lo_ok and hi_ok:
                        has_bare_predicate = True
                        has_lower = True
                        has_upper = True
                        if d_lo is not None:
                            lower_dates.append(d_lo)
                        else:
                            dynamic_lower = True
                        if d_hi is not None:
                            upper_dates.append(d_hi)
                        else:
                            dynamic_upper = True
                    else:
                        invalid_bound_found = True
            elif isinstance(p, (exp.GTE, exp.GT, exp.LTE, exp.LT)):
                op_kind: str | None = None
                val_node = None
                if _is_bare_target_col(p.this, alias_cf, part_col_cf):
                    val_node = p.expression
                    op_kind = type(p).__name__
                elif _is_bare_target_col(p.expression, alias_cf, part_col_cf):
                    val_node = p.this
                    flip = {"GTE": "LTE", "GT": "LT", "LTE": "GTE", "LT": "GT"}
                    op_kind = flip[type(p).__name__]
                if (
                    op_kind is not None
                    and val_node is not None
                    and not _has_same_scope_column(val_node)
                ):
                    d = _eval_date_expr(val_node, today)
                    if d is None and not _is_scalar_subquery(val_node):
                        invalid_bound_found = True
                        continue
                    has_bare_predicate = True
                    if op_kind in ("GTE", "GT"):
                        has_lower = True
                        if d is not None:
                            lower_dates.append(d + timedelta(days=1) if op_kind == "GT" else d)
                        else:
                            dynamic_lower = True
                    else:
                        has_upper = True
                        if d is not None:
                            upper_dates.append(d - timedelta(days=1) if op_kind == "LT" else d)
                        else:
                            dynamic_upper = True

        if not has_bare_predicate:
            if invalid_bound_found:
                violations.append(
                    GuardrailViolation(
                        code="invalid_partition_bound",
                        gate="gate_2_3_partition",
                        message=(
                            f"大表 {tbl.table_ref} 的分区列 {tbl.partition_column} "
                            "过滤值必须为合法日期字面量或标准相对日期表达式"
                        ),
                    )
                )
                continue
            in_or = False
            wrapped_in_func = False
            if isinstance(where_node, exp.Where):
                for sub in where_node.find_all(exp.Or):
                    if _mentions_target_col(sub, alias_cf, part_col_cf):
                        in_or = True
                        break
                for pred in shared_predicates:
                    if _mentions_target_col(pred, alias_cf, part_col_cf):
                        wrapped_in_func = True
                        break
            if in_or:
                violations.append(
                    GuardrailViolation(
                        code="partition_filter_in_or",
                        gate="gate_2_3_partition",
                        message=(
                            f"大表 {tbl.table_ref} 的分区列 {tbl.partition_column} 过滤条件"
                            "严禁放入 OR 分支，请放在顶层 AND 合取条件中"
                        ),
                    )
                )
            elif wrapped_in_func:
                violations.append(
                    GuardrailViolation(
                        code="partition_column_wrapped_in_function",
                        gate="gate_2_3_partition",
                        message=(
                            f"大表 {tbl.table_ref} 的分区列 {tbl.partition_column} "
                            "严禁套用函数或算术表达式，请使用裸列直接比较（如 "
                            f"{tbl.partition_column} >= '2026-12-01'）"
                        ),
                    )
                )
            else:
                violations.append(
                    GuardrailViolation(
                        code="partition_filter_missing",
                        gate="gate_2_3_partition",
                        message=(
                            f"大表 {tbl.table_ref} 缺少分区列 {tbl.partition_column} "
                            "的顶层 AND 过滤条件，禁止全表扫描"
                        ),
                    )
                )
            continue

        if not has_lower:
            violations.append(
                GuardrailViolation(
                    code="partition_missing_lower_bound",
                    gate="gate_2_3_partition",
                    message=(
                        f"大表 {tbl.table_ref} 的分区列 {tbl.partition_column} "
                        "不能只写上界而不写下界，请补充起始日期过滤"
                    ),
                )
            )
            continue

        start_date = max(lower_dates) if lower_dates else None
        end_date = min(upper_dates) if upper_dates else None
        effective_end = end_date if (upper_dates or dynamic_upper) else today
        if start_date is not None and effective_end is not None:
            span_days = (effective_end - start_date).days + 1
            if span_days > config.max_partition_span_days:
                violations.append(
                    GuardrailViolation(
                        code="partition_span_exceeded",
                        gate="gate_2_3_partition",
                        message=(
                            f"大表 {tbl.table_ref} 查询日期跨度为 {span_days} 天"
                            f"（{start_date.isoformat()} ~ {effective_end.isoformat()}），"
                            f"超过上限 {config.max_partition_span_days} 天"
                        ),
                    )
                )
                continue

        resolved_start = start_date if not dynamic_lower else None
        resolved_end = (end_date if has_upper else today) if not dynamic_upper else None
        date_ranges.append(
            QueryDateRange(
                table_ref=tbl.table_ref,
                partition_column=tbl.partition_column or "",
                start_date=resolved_start,
                end_date=resolved_end,
                is_single_day=(
                    resolved_start is not None
                    and resolved_end is not None
                    and resolved_start == resolved_end
                ),
            )
        )

    return date_ranges, violations


def _extract_where_literals(
    select_expr: exp.Select,
    col_resolver: Mapping[int, tuple[_BoundSource, str]],
    context: GuardrailContext,
) -> list[WhereLiteralCondition]:
    """Extract column = 'literal' / IN (...) conditions for Gate-3 empty-result suggestions."""
    where_node = select_expr.args.get("where")
    if not isinstance(where_node, exp.Where):
        return []
    collected: dict[tuple[str, str], list[str]] = {}

    def _record(col_node: exp.Expr, values: Iterable[str]) -> None:
        inner = _unwrap_parens(col_node)
        if not isinstance(inner, exp.Column) or id(inner) not in col_resolver:
            return
        src, col_cf = col_resolver[id(inner)]
        target_pair: tuple[str, str] | None = None
        if src.is_physical and src.table_ref is not None:
            col_asset = context.allowed_columns_by_table[src.table_ref][col_cf]
            target_pair = (src.table_ref, col_asset.column_name)
        elif src.scope_output is not None:
            target_pair = src.scope_output.columns[col_cf].direct_ref
        if target_pair is None:
            return
        bucket = collected.setdefault(target_pair, [])
        for val in values:
            if val not in bucket:
                bucket.append(val)

    for pred in _split_top_level_and(where_node.this):
        p = _unwrap_parens(pred)
        if isinstance(p, exp.EQ):
            left, right = _unwrap_parens(p.this), _unwrap_parens(p.expression)
            if isinstance(left, exp.Column) and isinstance(right, exp.Literal):
                _record(left, (str(right.this),))
            elif isinstance(right, exp.Column) and isinstance(left, exp.Literal):
                _record(right, (str(left.this),))
        elif isinstance(p, exp.In) and p.expressions:
            vals = [str(item.this) for item in p.expressions if isinstance(item, exp.Literal)]
            if vals:
                _record(p.this, vals)

    return [
        WhereLiteralCondition(table_ref=ref, column_name=col_name, raw_values=tuple(vals))
        for (ref, col_name), vals in collected.items()
    ]
