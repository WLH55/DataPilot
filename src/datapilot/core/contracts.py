"""Data lineage metadata, pure-data ChartSpec anti-XSS contracts, and chart eligibility."""

from __future__ import annotations

import re
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    NonNegativeInt,
    field_validator,
    model_validator,
)

from datapilot.core.errors import RecoverableToolError

_UNSAFE_SCRIPT_RE = re.compile(
    r"function\s*\(|=>|javascript\s*:|<\s*/?\s*script\b|\bon[a-z]+\s*=", re.IGNORECASE
)


def _check_safe_text(value: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("Text field must be non-empty.")
    if _UNSAFE_SCRIPT_RE.search(cleaned):
        raise ValueError("Unsafe script payload rejected.")
    return cleaned


def _check_safe_note(value: str) -> str:
    cleaned = value.strip()
    if _UNSAFE_SCRIPT_RE.search(cleaned):
        raise ValueError("Unsafe script payload rejected.")
    return cleaned


SafeText = Annotated[str, AfterValidator(_check_safe_text)]
SafeNote = Annotated[str, AfterValidator(_check_safe_note)]


class LogicalDataType(StrEnum):
    TEMPORAL = "temporal"
    DIMENSION = "dimension"
    NUMERIC = "numeric"
    BOOLEAN = "boolean"


class Additivity(StrEnum):
    ADDITIVE = "additive"
    SEMI_ADDITIVE = "semi_additive"
    NON_ADDITIVE = "non_additive"
    NONE = "none"


class ChartType(StrEnum):
    LINE = "line"
    BAR = "bar"
    STACKED_BAR = "stacked_bar"
    STACKED_AREA = "stacked_area"
    PIE = "pie"
    DUAL_AXIS = "dual_axis"
    FUNNEL = "funnel"
    WATERFALL = "waterfall"
    HEATMAP = "heatmap"
    SCATTER = "scatter"
    TABLE = "table"
    KPI_CARD = "kpi_card"


class ColumnMeta(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: SafeText
    data_type: LogicalDataType
    additivity: Additivity = Additivity.NONE

    @model_validator(mode="after")
    def _check_additivity(self) -> ColumnMeta:
        if self.data_type is not LogicalDataType.NUMERIC and self.additivity is not Additivity.NONE:
            raise ValueError("Only numeric columns may declare additivity.")
        return self


class DataObjectMeta(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    obj_id: SafeText
    source_kind: Literal["warehouse", "duckdb", "sandbox", "upload"]
    upstream_ids: tuple[str, ...] = ()
    filter_signature: str = ""
    parquet_uri: SafeText
    columns: tuple[ColumnMeta, ...] = Field(min_length=1)
    row_count: NonNegativeInt
    created_at: datetime

    @field_validator("columns")
    @classmethod
    def _validate_unique_columns(cls, value: tuple[ColumnMeta, ...]) -> tuple[ColumnMeta, ...]:
        if len({col.name for col in value}) != len(value):
            raise ValueError("Duplicate column names are not allowed in DataObjectMeta.")
        return value

    def column_map(self) -> dict[str, ColumnMeta]:
        return {col.name: col for col in self.columns}


class ChartEncodings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    x: SafeText | None = None
    y: tuple[SafeText, ...] = ()
    y2: tuple[SafeText, ...] = ()
    series: SafeText | None = None


class ChartSpec(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    chart_type: ChartType
    obj_id: SafeText
    title: SafeText
    encodings: ChartEncodings
    template_id: SafeText | None = None
    note: SafeNote | None = None


def eligible_chart_types(meta: DataObjectMeta, enc: ChartEncodings) -> tuple[ChartType, ...]:
    """Compute chart types legally switchable for the given data columns and additivity."""
    cols = meta.column_map()
    missing = [c for c in (enc.x, enc.series, *enc.y, *enc.y2) if c and c not in cols]
    if missing:
        raise RecoverableToolError(
            "MISSING_CHART_COLUMN",
            f"Unknown columns in '{meta.obj_id}': {', '.join(missing)}",
            details={"missing_columns": missing},
        )
    x_col = cols[enc.x] if enc.x is not None else None
    y_cols, y2_cols = [cols[c] for c in enc.y], [cols[c] for c in enc.y2]
    metrics = [*y_cols, *y2_cols]
    non_num = [c.name for c in metrics if c.data_type is not LogicalDataType.NUMERIC]
    if non_num:
        raise RecoverableToolError(
            "NON_NUMERIC_METRIC", f"Y-axis columns must be numeric: {', '.join(non_num)}"
        )

    x_temp = x_col is not None and x_col.data_type is LogicalDataType.TEMPORAL
    x_cat = x_col is not None and x_col.data_type in (
        LogicalDataType.DIMENSION,
        LogicalDataType.BOOLEAN,
    )
    x_num = x_col is not None and x_col.data_type is LogicalDataType.NUMERIC
    all_add = bool(metrics) and all(c.additivity is Additivity.ADDITIVE for c in metrics)
    can_stack = (
        bool(y_cols)
        and not y2_cols
        and all(
            c.additivity is Additivity.ADDITIVE
            or (c.additivity is Additivity.SEMI_ADDITIVE and x_temp)
            for c in y_cols
        )
    )
    has_stack_dim = len(y_cols) > 1 or enc.series is not None
    eligible: list[ChartType] = []
    if x_col is None and len(y_cols) == 1 and not y2_cols:
        eligible.append(ChartType.KPI_CARD)
    if (x_temp or x_cat) and y_cols and not y2_cols:
        eligible.extend((ChartType.LINE, ChartType.BAR))
    if (x_temp or x_cat) and can_stack and has_stack_dim:
        eligible.append(ChartType.STACKED_BAR)
    if x_temp and can_stack and has_stack_dim:
        eligible.append(ChartType.STACKED_AREA)
    if x_cat and len(y_cols) == 1 and not y2_cols and enc.series is None:
        if all_add:
            eligible.extend((ChartType.PIE, ChartType.WATERFALL))
        if y_cols[0].additivity is not Additivity.NON_ADDITIVE:
            eligible.append(ChartType.FUNNEL)
    if (x_temp or x_cat) and y_cols and y2_cols:
        eligible.append(ChartType.DUAL_AXIS)
    if x_col is not None and enc.series is not None and len(y_cols) == 1 and not y2_cols:
        eligible.append(ChartType.HEATMAP)
    if x_num and len(y_cols) == 1 and not y2_cols:
        eligible.append(ChartType.SCATTER)
    eligible.append(ChartType.TABLE)
    return tuple(eligible)


def validate_chart_eligibility(spec: ChartSpec, meta: DataObjectMeta) -> tuple[ChartType, ...]:
    """Validate ChartSpec against DataObjectMeta and return eligible switch targets."""
    if spec.obj_id != meta.obj_id:
        raise RecoverableToolError(
            "CHART_OBJECT_MISMATCH",
            f"ChartSpec obj_id '{spec.obj_id}' does not match dataset '{meta.obj_id}'.",
        )
    allowed = eligible_chart_types(meta, spec.encodings)
    if spec.chart_type not in allowed:
        raise RecoverableToolError(
            "INELIGIBLE_CHART_TYPE",
            f"Chart type '{spec.chart_type}' is not allowed for dataset '{meta.obj_id}'.",
            details={"eligible_chart_types": [chart.value for chart in allowed]},
        )
    return allowed
