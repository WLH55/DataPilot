"""Zero-JS pure-data visualization contracts and Chart Eligibility Matrix validator."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from datapilot.core.contracts import ColumnDisplayMeta, DataObjectMeta

ChartType = Literal[
    "table",
    "kpi",
    "bar",
    "horizontal_bar",
    "line",
    "area",
    "stacked_bar",
    "stacked_area",
    "pie",
    "donut",
    "dual_axis",
    "scatter",
]

_PIE_TYPES: frozenset[str] = frozenset({"pie", "donut"})
_STACKED_TYPES: frozenset[str] = frozenset({"stacked_bar", "stacked_area"})
_TEMPORAL_LINE_TYPES: frozenset[str] = frozenset({"line", "area", "stacked_area"})
_CARTESIAN_XY_TYPES: frozenset[str] = frozenset(
    {"bar", "horizontal_bar", "line", "area", "stacked_bar", "stacked_area", "pie", "donut"}
)
_MAX_PIE_NON_ADDITIVE_ROWS = 12

_UNSAFE_JS_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("function(", re.compile(r"\bfunction\s*\(", re.IGNORECASE)),
    ("=>", re.compile(r"=>")),
    ("<script", re.compile(r"<\s*script\b", re.IGNORECASE)),
    ("javascript:", re.compile(r"javascript\s*:", re.IGNORECASE)),
    ("eval(", re.compile(r"\beval\s*\(", re.IGNORECASE)),
    ("new Function", re.compile(r"\bnew\s+Function\b", re.IGNORECASE)),
)


def _validate_safe_non_empty(value: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError("字段不能为空白字符串")
    for label, pattern in _UNSAFE_JS_PATTERNS:
        if pattern.search(stripped):
            raise ValueError(f"检测到禁止的脚本/HTML 片段: '{label}'")
    return stripped


SafeNonEmptyStr = Annotated[str, AfterValidator(_validate_safe_non_empty)]


class _StrictVizModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class KpiMetricItem(_StrictVizModel):
    """Single KPI metric bound strictly to a DataObject column and row index."""

    column_key: SafeNonEmptyStr
    label: SafeNonEmptyStr
    row_index: int = Field(default=0, ge=0)
    delta_column_key: SafeNonEmptyStr | None = None
    delta_label: SafeNonEmptyStr | None = None


class ChartEncodings(_StrictVizModel):
    """Pure column-key visual channel bindings (zero JS expressions)."""

    x: SafeNonEmptyStr | None = None
    y: list[SafeNonEmptyStr] = Field(default_factory=list)
    y2: list[SafeNonEmptyStr] = Field(default_factory=list)
    series: SafeNonEmptyStr | None = None


class ChartSort(_StrictVizModel):
    """Declarative chart series/axis sort specification."""

    field: SafeNonEmptyStr
    direction: Literal["asc", "desc"] = "asc"


class ChartSpec(_StrictVizModel):
    """Zero-JS declarative chart specification compiled locally on the frontend."""

    chart_type: ChartType
    encodings: ChartEncodings = Field(default_factory=ChartEncodings)
    sort_by: ChartSort | None = None
    top_n: int | None = Field(default=None, ge=1, le=200)
    stacked: bool = False
    smooth: bool = False


class KpiReportBlock(_StrictVizModel):
    """Report block rendering one or more column-bound KPI cards."""

    block_id: SafeNonEmptyStr
    kind: Literal["kpi"] = "kpi"
    title: SafeNonEmptyStr
    obj_id: SafeNonEmptyStr
    metrics: list[KpiMetricItem] = Field(min_length=1)


class ChartReportBlock(_StrictVizModel):
    """Report block rendering one pure-data ChartSpec bound to a DataObject."""

    block_id: SafeNonEmptyStr
    kind: Literal["chart"] = "chart"
    title: SafeNonEmptyStr
    obj_id: SafeNonEmptyStr
    chart_spec: ChartSpec


class TableReportBlock(_StrictVizModel):
    """Report block rendering an interactive paginated table for a DataObject."""

    block_id: SafeNonEmptyStr
    kind: Literal["table"] = "table"
    title: SafeNonEmptyStr
    obj_id: SafeNonEmptyStr
    columns: list[SafeNonEmptyStr] | None = None
    default_page_size: int = Field(default=50, ge=1, le=200)


ReportBlock = Annotated[
    KpiReportBlock | ChartReportBlock | TableReportBlock,
    Field(discriminator="kind"),
]

__all__ = [
    "ChartEncodings",
    "ChartReportBlock",
    "ChartSort",
    "ChartSpec",
    "ChartType",
    "KpiMetricItem",
    "KpiReportBlock",
    "ReportBlock",
    "TableReportBlock",
    "validate_chart_eligibility",
    "validate_report_blocks",
]


def _is_temporal(col: ColumnDisplayMeta) -> bool:
    return col.value_type == "temporal" or col.semantic_role == "temporal"


def _is_numeric(col: ColumnDisplayMeta) -> bool:
    if col.value_type is not None:
        return col.value_type == "numeric"
    return col.semantic_role == "measure" or col.additivity is not None


def _is_measure(col: ColumnDisplayMeta) -> bool:
    if col.semantic_role is not None:
        return col.semantic_role == "measure"
    if col.additivity is not None or col.source_kind == "metric":
        return True
    return col.value_type == "numeric"


def _is_negative_number(value: Any) -> bool:
    if isinstance(value, bool) or value is None:
        return False
    if isinstance(value, (int, float, Decimal)):
        return value < 0
    return False


def validate_chart_eligibility(
    chart_spec: ChartSpec,
    meta: DataObjectMeta,
    rows: Sequence[Mapping[str, Any]] = (),
) -> list[str]:
    """Validate one ChartSpec against DataObjectMeta and rows using the 5-rule matrix."""
    violations: list[str] = []
    col_map = {col.key: col for col in meta.columns}
    enc = chart_spec.encodings
    chart_type = chart_spec.chart_type

    # 1. Verify all referenced columns exist on the DataObject.
    referenced: list[str] = []
    if enc.x is not None:
        referenced.append(enc.x)
    referenced.extend(enc.y)
    referenced.extend(enc.y2)
    if enc.series is not None:
        referenced.append(enc.series)
    if chart_spec.sort_by is not None:
        referenced.append(chart_spec.sort_by.field)

    seen_missing: set[str] = set()
    for key in referenced:
        if key not in col_map and key not in seen_missing:
            seen_missing.add(key)
            violations.append(f"列 '{key}' 不存在于数据对象 {meta.obj_id} 中")

    measure_keys = [*enc.y, *enc.y2]
    resolved_measures = [col_map[k] for k in measure_keys if k in col_map]
    x_col = col_map.get(enc.x) if enc.x is not None else None
    effective_row_count = max(meta.row_count, len(rows))

    # 2. Structural prerequisites per chart_type.
    if chart_type == "kpi":
        has_measure = (
            any(_is_measure(col) for col in resolved_measures)
            if measure_keys
            else any(_is_measure(col) for col in meta.columns)
        )
        if not has_measure:
            violations.append("KPI 卡片 (kpi) 至少需要 1 个度量列 (measure)")
    elif chart_type == "dual_axis":
        if enc.x is None:
            violations.append("双轴图 (dual_axis) 必须指定 X 轴列")
        if len(measure_keys) < 2:
            violations.append("双轴图 (dual_axis) 至少需要 2 个度量列（y 与 y2 或至少 2 个 y 列）")
    elif chart_type == "scatter":
        scatter_keys = [enc.x, *enc.y] if enc.x is not None else list(enc.y)
        if enc.x is not None and len(enc.y) < 1:
            violations.append("散点图 (scatter) 指定 X 轴时至少需要 1 个 Y 轴数值列")
        elif len(scatter_keys) < 2:
            violations.append("散点图 (scatter) 至少需要 2 个数值列（x 与 y[0] 或至少 2 个 y 列）")
        else:
            non_numeric = [
                key for key in scatter_keys if key in col_map and not _is_numeric(col_map[key])
            ]
            if non_numeric:
                joined = ", ".join(non_numeric)
                violations.append(f"散点图 (scatter) 要求所选列均为数值列，非数值列: {joined}")
    elif chart_type in _CARTESIAN_XY_TYPES:
        if enc.x is None:
            violations.append(f"图表类型 {chart_type} 必须指定 X 轴列")
        if len(enc.y) < 1:
            violations.append(f"图表类型 {chart_type} 至少需要 1 个 Y 轴度量列")

    is_pie = chart_type in _PIE_TYPES
    is_part_of_whole = (
        is_pie
        or chart_type in _STACKED_TYPES
        or (chart_spec.stacked and chart_type in {"bar", "horizontal_bar", "area"})
    )

    # 3. Rule 1: non_additive forbids pie, donut, stacked_bar, stacked_area.
    if is_part_of_whole:
        for col in resolved_measures:
            if col.additivity == "non_additive":
                violations.append(
                    f"列 '{col.key}' 为不可加指标 (non_additive)，禁止使用 {chart_type} "
                    f"展示占比或堆叠，请改用 bar/line/dual_axis/table"
                )

    # 4. Rule 2: semi_additive with temporal X-axis forbids pie, donut, stacked_bar, stacked_area.
    if is_part_of_whole and x_col is not None and _is_temporal(x_col):
        for col in resolved_measures:
            if col.additivity == "semi_additive":
                violations.append(
                    f"列 '{col.key}' 为半可加指标 (semi_additive)，在时间轴 '{x_col.key}' 上"
                    f"禁止使用 {chart_type} 堆叠或饼图，请改用 line/bar/table"
                )

    # 5. Rule 3: pie/donut forbids truncated objects or negative measure values.
    if is_pie:
        if meta.is_truncated:
            violations.append(
                f"数据对象 {meta.obj_id} 已被截断 (is_truncated=True)，禁止使用 {chart_type} "
                f"展示不完整占比，请改用 horizontal_bar/bar/table"
            )
        for key in measure_keys:
            if any(_is_negative_number(row.get(key)) for row in rows):
                violations.append(
                    f"列 '{key}' 存在负值，禁止使用 {chart_type} 饼图/环图，"
                    f"请改用 bar/horizontal_bar/table"
                )

    # 6. Rule 4: line/area/stacked_area requires a temporal X-axis column.
    if chart_type in _TEMPORAL_LINE_TYPES and x_col is not None and not _is_temporal(x_col):
        violations.append(
            f"图表类型 {chart_type} 要求 X 轴为时间列 (temporal)，但列 '{x_col.key}' 不是时间列，"
            f"请改用 bar/horizontal_bar/table"
        )

    # 7. Rule 5: pie/donut with > 12 rows allowed ONLY when target measure is additive.
    if is_pie and effective_row_count > _MAX_PIE_NON_ADDITIVE_ROWS:
        for col in resolved_measures:
            if col.additivity != "additive":
                violations.append(
                    f"{chart_type} 分类行数 ({effective_row_count}) 超过 "
                    f"{_MAX_PIE_NON_ADDITIVE_ROWS} 行，仅严格可加指标 (additive) 允许前端合并 "
                    f"Top-10+其他，但列 '{col.key}' 可加性为 {col.additivity!r}，"
                    f"请改用 horizontal_bar/bar/table"
                )

    return violations


def validate_report_blocks(
    blocks: Sequence[ReportBlock],
    objects_by_id: Mapping[str, DataObjectMeta],
    rows_by_id: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
) -> list[str]:
    """Atomically validate a batch of ReportBlocks against active session DataObjects."""
    violations: list[str] = []
    seen_block_ids: set[str] = set()

    for idx, block in enumerate(blocks, start=1):
        prefix = f"第 {idx} 个块 ({block.block_id})"
        if block.block_id in seen_block_ids:
            violations.append(f"{prefix}: block_id 重复")
        else:
            seen_block_ids.add(block.block_id)

        meta = objects_by_id.get(block.obj_id)
        if meta is None:
            violations.append(f"{prefix}: 数据对象 '{block.obj_id}' 不存在或已失效")
            continue

        col_map = {col.key: col for col in meta.columns}
        rows = (rows_by_id or {}).get(block.obj_id, ())
        effective_row_count = max(meta.row_count, len(rows))

        if isinstance(block, KpiReportBlock):
            for metric in block.metrics:
                if metric.column_key not in col_map:
                    violations.append(
                        f"{prefix}: KPI 列 '{metric.column_key}' 不存在于数据对象 {meta.obj_id} 中"
                    )
                if effective_row_count <= 0 or metric.row_index >= effective_row_count:
                    violations.append(
                        f"{prefix}: KPI 指标 '{metric.label}' 的 row_index={metric.row_index} "
                        f"越界（数据对象 {meta.obj_id} 共 {effective_row_count} 行）"
                    )
                if metric.delta_column_key is not None and metric.delta_column_key not in col_map:
                    violations.append(
                        f"{prefix}: KPI 对比列 '{metric.delta_column_key}' "
                        f"不存在于数据对象 {meta.obj_id} 中"
                    )
        elif isinstance(block, ChartReportBlock):
            for err in validate_chart_eligibility(block.chart_spec, meta, rows):
                violations.append(f"{prefix}: {err}")
        elif isinstance(block, TableReportBlock) and block.columns is not None:
            for key in block.columns:
                if key not in col_map:
                    violations.append(f"{prefix}: 表格列 '{key}' 不存在于数据对象 {meta.obj_id} 中")

    return violations
