"""Gate-3 post-execution masking and deterministic Chinese front-of-house translator."""

from __future__ import annotations

import difflib
import math
import re
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from datapilot.core.contracts import (
    Additivity,
    ColumnSemanticRole,
    ColumnSourceKind,
    ColumnValueType,
)
from datapilot.data.guardrails.models import (
    ColumnDisplayMeta,
    ColumnLineage,
    CostCheckSummary,
    EmptyResultSuggestion,
    FreshnessNotice,
    GuardedQueryResult,
    GuardrailConfig,
    GuardrailContext,
    GuardrailDecision,
    GuardrailLane,
)
from datapilot.semantic.assets import ValueAnchorAsset

__all__ = [
    "ResultTranslator",
    "build_empty_result_suggestions",
    "build_freshness_notices",
    "classify_column_meta",
    "format_cell_display",
    "mask_sensitive_value",
]

_HEADER_IMPLICIT_UNITS = frozenset({"ratio_0_1", "percent", "pct", "%", "count", "integer", "int"})
_STRICT_EMAIL_RE = re.compile(r"^[^@\s]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$")
_CURRENCY_SYMBOLS: Mapping[str, str] = {
    "usd": "$",
    "cny": "¥",
    "rmb": "¥",
    "eur": "€",
    "gbp": "£",
    "jpy": "¥",
}
_TINYINT_BOOL_RE = re.compile(r"^tinyint\s*\(\s*1\s*\)", re.IGNORECASE)
_SQL_TYPE_BASE_RE = re.compile(r"^([a-z0-9_]+)", re.IGNORECASE)
_BOOLEAN_SQL_TYPES = frozenset({"bool", "boolean"})
_TEMPORAL_SQL_TYPES = frozenset(
    {"date", "datev2", "datetime", "datetimev2", "timestamp", "timestamptz", "time", "timetz"}
)
_NUMERIC_SQL_TYPES = frozenset(
    {
        "tinyint",
        "smallint",
        "mediumint",
        "int",
        "integer",
        "bigint",
        "largeint",
        "hugeint",
        "int2",
        "int4",
        "int8",
        "float",
        "float4",
        "float8",
        "double",
        "real",
        "decimal",
        "decimalv3",
        "numeric",
        "number",
        "fixed",
    }
)
_CATEGORICAL_SQL_TYPES = frozenset(
    {
        "char",
        "varchar",
        "text",
        "tinytext",
        "mediumtext",
        "longtext",
        "string",
        "enum",
        "set",
        "json",
        "jsonb",
        "uuid",
    }
)
_TEMPORAL_NAME_EXACT = frozenset(
    {"date", "dt", "day", "month", "week", "year", "time", "timestamp"}
)
_TEMPORAL_NAME_SUFFIXES = (
    "_date",
    "_dt",
    "_time",
    "_at",
    "_day",
    "_month",
    "_week",
    "_timestamp",
)
_NUMERIC_UNITS = frozenset({*_CURRENCY_SYMBOLS.keys(), *_HEADER_IMPLICIT_UNITS})


def mask_sensitive_value(value: Any) -> Any:
    """In-place general masking for privacy='masked' values (phone, email, generic text)."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return ""
    if _STRICT_EMAIL_RE.match(text):
        local, _, domain = text.partition("@")
        return f"{local[0]}***@{domain}"
    digits_only = "".join(ch for ch in text if ch.isdigit())
    non_sep = text.replace("-", "").replace(" ", "").replace("+", "")
    if non_sep.isdigit() and len(digits_only) >= 7:
        return f"{digits_only[:3]}****{digits_only[-4:]}"
    if len(text) >= 4:
        return f"{text[0]}****{text[-1]}"
    if len(text) >= 2:
        return f"{text[0]}**"
    return "***"


def _format_header_name(base_name: str, unit: str | None) -> str:
    if not unit:
        return base_name
    unit_clean = unit.strip()
    if not unit_clean or unit_clean.casefold() in _HEADER_IMPLICIT_UNITS:
        return base_name
    if f"({unit_clean})" in base_name or f"（{unit_clean}）" in base_name:
        return base_name
    return f"{base_name} ({unit_clean})"


def _format_number_trimmed(val: Decimal | float | int, decimals: int = 2) -> str:
    if isinstance(val, int) and not isinstance(val, bool):
        return f"{val:,}"
    formatted = f"{val:,.{decimals}f}"
    if "." in formatted:
        formatted = formatted.rstrip("0").rstrip(".")
    if formatted == "-0":
        return "0"
    return formatted


def _format_currency(val: Decimal | float | int, symbol: str) -> str:
    negative = val < 0
    abs_val = -val if negative else val
    num_str = f"{abs_val:,.2f}"
    return f"-{symbol}{num_str}" if negative else f"{symbol}{num_str}"


def _lookup_anchor_label(
    value: Any,
    anchors: Sequence[ValueAnchorAsset],
) -> str | None:
    if not anchors or value is None:
        return None
    raw_str = str(value).strip()
    raw_cf = raw_str.casefold()
    # Normalize integer-like decimals/floats (e.g., Decimal("2.0") -> "2")
    num_norm: str | None = None
    if isinstance(value, (Decimal, float)) and not isinstance(value, bool):
        if float(value).is_integer():
            num_norm = str(int(value))

    for anchor in anchors:
        if anchor.raw_value == raw_str:
            return anchor.label
    for anchor in anchors:
        if anchor.raw_value.casefold() == raw_cf:
            return anchor.label
        if num_norm is not None and anchor.raw_value == num_norm:
            return anchor.label
    return None


def _parse_physical_value_type(data_type: str | None) -> ColumnValueType | None:
    if not data_type:
        return None
    cleaned = data_type.strip().casefold()
    if not cleaned:
        return None
    if _TINYINT_BOOL_RE.match(cleaned):
        return "boolean"
    match = _SQL_TYPE_BASE_RE.match(cleaned)
    if match is None:
        return None
    base = match.group(1)
    if base in _BOOLEAN_SQL_TYPES:
        return "boolean"
    if base in _TEMPORAL_SQL_TYPES:
        return "temporal"
    if base in _NUMERIC_SQL_TYPES:
        return "numeric"
    if base in _CATEGORICAL_SQL_TYPES:
        return "categorical"
    return None


def _is_id_name(name: str | None) -> bool:
    if not name:
        return False
    cf = name.strip().casefold()
    return cf == "id" or cf.endswith("_id")


def _is_temporal_name(name: str | None) -> bool:
    if not name:
        return False
    cf = name.strip().casefold()
    return cf in _TEMPORAL_NAME_EXACT or cf.endswith(_TEMPORAL_NAME_SUFFIXES)


def classify_column_meta(
    key: str,
    *,
    source_kind: ColumnSourceKind,
    data_type: str | None = None,
    is_partition_col: bool = False,
    has_value_anchors: bool = False,
    rls_dimension: str | None = None,
    additivity: Additivity | None = None,
    unit: str | None = None,
    sample_values: Sequence[Any] = (),
    column_name: str | None = None,
) -> tuple[ColumnValueType, ColumnSemanticRole]:
    """Deterministically derive (value_type, semantic_role) from SQL type and semantic clues."""
    value_type = _parse_physical_value_type(data_type)
    if value_type is None:
        if source_kind == "metric" or additivity is not None:
            value_type = "numeric"
        else:
            first_non_null = next((v for v in sample_values if v is not None), None)
            if isinstance(first_non_null, bool):
                value_type = "boolean"
            elif isinstance(first_non_null, (date, datetime)):
                value_type = "temporal"
            elif isinstance(first_non_null, (int, float, Decimal)):
                value_type = "numeric"
            elif is_partition_col or _is_temporal_name(column_name) or _is_temporal_name(key):
                value_type = "temporal"
            elif isinstance(first_non_null, str):
                value_type = "categorical"
            elif unit is not None and unit.strip().casefold() in _NUMERIC_UNITS:
                value_type = "numeric"
            else:
                value_type = "categorical"

    is_id = _is_id_name(key) or _is_id_name(column_name)
    if value_type == "temporal" or is_partition_col:
        semantic_role: ColumnSemanticRole = "temporal"
    elif has_value_anchors:
        semantic_role = "dimension"
    elif rls_dimension is not None:
        semantic_role = "id" if is_id else "dimension"
    elif source_kind == "metric" or additivity is not None:
        semantic_role = "measure"
    elif is_id and additivity is None and unit is None:
        semantic_role = "id"
    elif value_type == "numeric":
        semantic_role = "measure"
    else:
        semantic_role = "dimension"

    return value_type, semantic_role


def _first_non_null_sample(
    raw_rows: Sequence[Mapping[str, Any]],
    key: str,
    *,
    scan_limit: int = 100,
) -> tuple[Any, ...]:
    for row in raw_rows[:scan_limit]:
        val = row.get(key)
        if val is not None:
            return (val,)
    return ()


def format_cell_display(
    value: Any,
    *,
    unit: str | None = None,
    anchors: Sequence[ValueAnchorAsset] = (),
    is_masked: bool = False,
) -> str | None:
    """Format one post-masking cell value deterministically for front-of-house display."""
    if value is None:
        return None
    if is_masked:
        return str(value)

    anchor_label = _lookup_anchor_label(value, anchors)
    if anchor_label is not None:
        return anchor_label

    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, (int, float, Decimal)):
        if isinstance(value, (float, Decimal)) and not math.isfinite(value):
            return None
        unit_cf = (unit or "").strip().casefold()
        if unit_cf == "ratio_0_1":
            pct_val = value * 100
            return f"{_format_number_trimmed(pct_val, 2)}%"
        if unit_cf in ("percent", "pct", "%"):
            return f"{_format_number_trimmed(value, 2)}%"
        currency_symbol = _CURRENCY_SYMBOLS.get(unit_cf)
        if currency_symbol is not None:
            return _format_currency(value, currency_symbol)
        if unit_cf in ("count", "integer", "int"):
            return f"{round(value):,}"
        return _format_number_trimmed(value, 2)
    return str(value)


def _parse_watermark_date(raw: str | None) -> date | None:
    if not raw:
        return None
    cleaned = raw.strip()
    if len(cleaned) < 10:
        return None
    try:
        return date.fromisoformat(cleaned[:10])
    except ValueError:
        return None


def build_freshness_notices(
    decision: GuardrailDecision,
    context: GuardrailContext,
) -> tuple[FreshnessNotice, ...]:
    """Emit freshness warnings when queried dates pass watermark or enter lookback window."""
    notices: list[FreshnessNotice] = []
    seen_keys: set[tuple[str, str]] = set()
    for dr in decision.date_ranges:
        table = context.tables.get(dr.table_ref)
        if table is None:
            continue
        wm_raw = context.watermarks.get(dr.table_ref)
        wm_date = _parse_watermark_date(wm_raw)
        if wm_date is None:
            continue

        check_end = dr.end_date or dr.start_date
        if check_end is not None and check_end > wm_date:
            key = (dr.table_ref, "beyond_watermark")
            if key not in seen_keys:
                seen_keys.add(key)
                notices.append(
                    FreshnessNotice(
                        table_ref=dr.table_ref,
                        table_name=table.name,
                        kind="beyond_watermark",
                        watermark_date=wm_date.isoformat(),
                        lookback_days=table.lookback_days,
                        message=(
                            f"表「{table.name}」最新完整数据仅更新至 {wm_date.isoformat()}，"
                            f"当前查询区间覆盖至 {check_end.isoformat()}，超出日期数据可能尚未跑完"
                        ),
                    )
                )

        if table.lookback_days > 0 and check_end is not None:
            lookback_start = wm_date - timedelta(days=table.lookback_days - 1)
            overlaps_lookback = check_end >= lookback_start
            if overlaps_lookback:
                key = (dr.table_ref, "within_lookback")
                if key not in seen_keys:
                    seen_keys.add(key)
                    notices.append(
                        FreshnessNotice(
                            table_ref=dr.table_ref,
                            table_name=table.name,
                            kind="within_lookback",
                            watermark_date=wm_date.isoformat(),
                            lookback_days=table.lookback_days,
                            message=(
                                f"表「{table.name}」存在 {table.lookback_days} 天回溯稳定期"
                                f"（{lookback_start.isoformat()} 起），"
                                "近期数据可能因归因延迟或扣量变动"
                            ),
                        )
                    )
    return tuple(notices)


def build_empty_result_suggestions(
    decision: GuardrailDecision,
    context: GuardrailContext,
    config: GuardrailConfig,
) -> tuple[EmptyResultSuggestion, ...]:
    """Use stdlib difflib over registered value_anchors to suggest spelling fixes on 0 rows."""
    suggestions: list[EmptyResultSuggestion] = []
    for cond in decision.where_literals:
        anchors = context.value_anchors_by_col.get((cond.table_ref, cond.column_name.casefold()))
        if not anchors:
            continue

        exact_raw = {a.raw_value for a in anchors}
        lookup_keys: dict[str, list[ValueAnchorAsset]] = {}
        for anchor in anchors:
            for term in (anchor.raw_value, anchor.label, *anchor.synonyms):
                norm = term.strip().casefold()
                if norm:
                    lookup_keys.setdefault(norm, []).append(anchor)

        for entered in cond.raw_values:
            if entered in exact_raw:
                continue
            entered_cf = entered.strip().casefold()
            if not entered_cf:
                continue
            matched_keys = difflib.get_close_matches(
                entered_cf,
                list(lookup_keys.keys()),
                n=config.empty_suggestion_limit * 2,
                cutoff=config.empty_suggestion_cutoff,
            )
            # Also catch short prefix/substring relations (e.g., 'USA' <-> 'US')
            for k in lookup_keys:
                if (entered_cf in k or k in entered_cf) and k not in matched_keys:
                    matched_keys.append(k)

            candidates: list[tuple[str, str]] = []
            seen_raw: set[str] = set()
            for k in matched_keys:
                for anchor in lookup_keys[k]:
                    if anchor.raw_value not in seen_raw:
                        seen_raw.add(anchor.raw_value)
                        candidates.append((anchor.raw_value, anchor.label))
                    if len(candidates) >= config.empty_suggestion_limit:
                        break
                if len(candidates) >= config.empty_suggestion_limit:
                    break

            if candidates:
                cand_text = "、".join(f"'{raw}'（{label}）" for raw, label in candidates)
                suggestions.append(
                    EmptyResultSuggestion(
                        table_ref=cond.table_ref,
                        column_name=cond.column_name,
                        entered_value=entered,
                        candidates=tuple(candidates),
                        message=(
                            f"筛选条件 {cond.column_name} = '{entered}' 未命中数据，"
                            f"该列已登记相近编码有: {cand_text}"
                        ),
                    )
                )
    return tuple(suggestions)


def _match_row_key_to_lineage(
    row_keys: Sequence[str],
    lineages: Sequence[ColumnLineage],
) -> list[tuple[str, ColumnLineage | None, bool]]:
    """Align result columns to AST lineages position-first and OR is_masked on name collisions."""
    masked_by_cf: dict[str, bool] = {}
    by_exact: dict[str, ColumnLineage] = {}
    by_cf: dict[str, ColumnLineage] = {}
    for lin in lineages:
        cf = lin.output_name.casefold()
        masked_by_cf[cf] = masked_by_cf.get(cf, False) or lin.is_masked
        by_exact.setdefault(lin.output_name, lin)
        by_cf.setdefault(cf, lin)

    matched: list[tuple[str, ColumnLineage | None, bool]] = []
    same_len = len(row_keys) == len(lineages)
    for idx, key in enumerate(row_keys):
        key_cf = key.casefold()
        matched_lin: ColumnLineage | None = None
        if same_len:
            pos_lin = lineages[idx]
            if pos_lin.output_name.casefold() == key_cf or (
                key not in by_exact and key_cf not in by_cf
            ):
                matched_lin = pos_lin
        if matched_lin is None:
            matched_lin = by_exact.get(key) or by_cf.get(key_cf)
        if matched_lin is None and idx < len(lineages):
            matched_lin = lineages[idx]
        is_masked = (matched_lin.is_masked if matched_lin is not None else False) or (
            masked_by_cf.get(key_cf, False)
        )
        if same_len and idx < len(lineages):
            is_masked = is_masked or lineages[idx].is_masked
        matched.append((key, matched_lin, is_masked))
    return matched


def _is_effectively_empty(
    decision: GuardrailDecision,
    aligned: Sequence[tuple[str, ColumnLineage | None, bool]],
    safe_rows: Sequence[Mapping[str, Any]],
) -> bool:
    """Return True for 0-row results or ungrouped pure-aggregate all-NULL / COUNT=0 rows."""
    if not safe_rows:
        return True
    if decision.has_top_level_group_by or not decision.has_top_level_agg or len(safe_rows) != 1:
        return False
    row = safe_rows[0]
    for key, lin, _is_masked in aligned:
        val = row.get(key)
        if val is None:
            continue
        if lin is not None and lin.is_count_agg and isinstance(val, (int, float, Decimal)):
            if not isinstance(val, bool) and val == 0:
                continue
        return False
    return True


class ResultTranslator:
    """Gate-3 deterministic post-execution masker and front-of-house Chinese translator."""

    def __init__(self, config: GuardrailConfig | None = None) -> None:
        self._config = config or GuardrailConfig()

    def translate(
        self,
        decision: GuardrailDecision,
        context: GuardrailContext,
        raw_rows: Sequence[Mapping[str, Any]],
        *,
        cost_check: CostCheckSummary | None = None,
        preview_limit: int = 40,
        is_truncated: bool = False,
    ) -> GuardedQueryResult:
        """Mask sensitive columns in-place and produce dual rows/display_rows with metadata."""
        # Determine canonical result column keys
        if raw_rows:
            row_keys = list(raw_rows[0].keys())
        else:
            row_keys = [lin.output_name for lin in decision.column_lineages]

        aligned = _match_row_key_to_lineage(row_keys, decision.column_lineages)
        metrics_by_code_cf = {k.casefold(): v for k, v in context.metrics_by_code.items()}

        # Build ColumnDisplayMeta and per-column formatting specs
        columns_meta: list[ColumnDisplayMeta] = []
        col_anchors: dict[str, tuple[ValueAnchorAsset, ...]] = {}
        col_units: dict[str, str | None] = {}
        col_masked: dict[str, bool] = {}
        derived_names: list[str] = []

        for key, lin, is_masked in aligned:
            samples = _first_non_null_sample(raw_rows, key)
            if lin is None:
                val_type, sem_role = classify_column_meta(
                    key,
                    source_kind="derived",
                    sample_values=samples,
                )
                columns_meta.append(
                    ColumnDisplayMeta(
                        key=key,
                        display_name=key,
                        source_kind="derived",
                        lane="yellow",
                        is_masked=is_masked,
                        value_type=val_type,
                        semantic_role=sem_role,
                    )
                )
                col_anchors[key] = ()
                col_units[key] = None
                col_masked[key] = is_masked
                derived_names.append(key)
                continue

            col_masked[key] = is_masked

            metric = (
                metrics_by_code_cf.get(lin.metric_code.casefold())
                if lin.source_kind == "metric" and lin.metric_code is not None
                else None
            )
            if metric is not None:
                unit = metric.unit
                val_type, sem_role = classify_column_meta(
                    key,
                    source_kind="metric",
                    additivity=metric.additivity,
                    unit=unit,
                    sample_values=samples,
                )
                columns_meta.append(
                    ColumnDisplayMeta(
                        key=key,
                        display_name=_format_header_name(metric.name, unit),
                        source_kind="metric",
                        lane="green",
                        unit=unit,
                        metric_code=metric.code,
                        is_masked=is_masked,
                        additivity=metric.additivity,
                        value_type=val_type,
                        semantic_role=sem_role,
                    )
                )
                col_anchors[key] = ()
                col_units[key] = unit
            elif (
                lin.source_kind == "column"
                and lin.direct_table_ref is not None
                and lin.direct_column_name is not None
            ):
                ref = lin.direct_table_ref
                col_cf = lin.direct_column_name.casefold()
                col_asset = context.allowed_columns_by_table.get(ref, {}).get(col_cf)
                table_asset = context.tables.get(ref)
                is_partition_col = bool(
                    table_asset is not None
                    and table_asset.partition_column is not None
                    and table_asset.partition_column.casefold() == col_cf
                )
                anchors = context.value_anchors_by_col.get((ref, col_cf), ())
                unit = col_asset.unit if col_asset is not None else None
                base_name = col_asset.name if col_asset is not None else lin.direct_column_name
                col_add = col_asset.additivity if col_asset is not None else lin.inferred_additivity
                val_type, sem_role = classify_column_meta(
                    key,
                    source_kind="column",
                    data_type=col_asset.data_type if col_asset is not None else None,
                    is_partition_col=is_partition_col,
                    has_value_anchors=bool(anchors),
                    rls_dimension=col_asset.rls_dimension if col_asset is not None else None,
                    additivity=col_add,
                    unit=unit,
                    sample_values=samples,
                    column_name=lin.direct_column_name,
                )
                columns_meta.append(
                    ColumnDisplayMeta(
                        key=key,
                        display_name=_format_header_name(base_name, unit),
                        source_kind="column",
                        lane="green",
                        unit=unit,
                        table_ref=ref,
                        column_name=lin.direct_column_name,
                        is_masked=is_masked,
                        has_value_anchors=bool(anchors),
                        additivity=col_add,
                        value_type=val_type,
                        semantic_role=sem_role,
                    )
                )
                col_anchors[key] = anchors
                col_units[key] = unit
            else:
                # Derived / exploratory expression: allow Chinese names and English acronyms alike
                val_type, sem_role = classify_column_meta(
                    key,
                    source_kind="derived",
                    additivity=lin.inferred_additivity,
                    sample_values=samples,
                )
                columns_meta.append(
                    ColumnDisplayMeta(
                        key=key,
                        display_name=key,
                        source_kind="derived",
                        lane="yellow",
                        is_masked=is_masked,
                        additivity=lin.inferred_additivity,
                        value_type=val_type,
                        semantic_role=sem_role,
                    )
                )
                col_anchors[key] = ()
                col_units[key] = None
                derived_names.append(key)

        # Dual-track output: mask all rows in-place; lazily format display_rows for top preview.
        safe_rows: list[dict[str, Any]] = []
        display_rows: list[dict[str, str | None]] = []
        effective_preview = max(preview_limit, 0)
        for idx, raw_row in enumerate(raw_rows):
            masked_row: dict[str, Any] = {}
            should_format = idx < effective_preview
            disp_row: dict[str, str | None] = {}
            for key in row_keys:
                val = raw_row.get(key)
                if col_masked.get(key, False):
                    val = mask_sensitive_value(val)
                masked_row[key] = val
                if should_format:
                    disp_row[key] = format_cell_display(
                        val,
                        unit=col_units.get(key),
                        anchors=col_anchors.get(key, ()),
                        is_masked=col_masked.get(key, False),
                    )
            safe_rows.append(masked_row)
            if should_format:
                display_rows.append(disp_row)

        yellow_reasons = list(decision.yellow_reasons)
        if derived_names:
            joined = ", ".join(derived_names)
            yellow_reasons.append(f"包含未登记探索衍生列 ({joined})，结果属探索计算（未认证口径）")
        overall_lane: GuardrailLane = (
            "yellow" if (decision.lane == "yellow" or derived_names) else "green"
        )

        freshness_notices = build_freshness_notices(decision, context)
        empty_suggestions = (
            build_empty_result_suggestions(decision, context, self._config)
            if _is_effectively_empty(decision, aligned, safe_rows)
            else ()
        )

        return GuardedQueryResult(
            status="ok",
            original_sql=decision.original_sql,
            rewritten_sql=decision.rewritten_sql,
            lane=overall_lane,
            yellow_reasons=tuple(dict.fromkeys(yellow_reasons)),
            cost_check=cost_check,
            columns=tuple(columns_meta),
            rows=tuple(safe_rows),
            display_rows=tuple(display_rows),
            row_count=len(safe_rows),
            is_truncated=is_truncated,
            freshness_notices=freshness_notices,
            empty_result_suggestions=empty_suggestions,
            referenced_tables=decision.referenced_tables,
        )
