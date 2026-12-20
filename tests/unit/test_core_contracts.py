"""Offline unit tests for DataObjectMeta lineage, ChartSpec anti-XSS, and chart eligibility."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from datapilot.core import (
    Additivity,
    ChartEncodings,
    ChartSpec,
    ChartType,
    ColumnMeta,
    DataObjectMeta,
    FailureDisposition,
    LogicalDataType,
    RecoverableToolError,
    eligible_chart_types,
    validate_chart_eligibility,
)


def _sample_meta(
    columns: tuple[ColumnMeta, ...],
    *,
    obj_id: str = "obj_3",
    upstream_ids: tuple[str, ...] = ("obj_1", "obj_2"),
) -> DataObjectMeta:
    return DataObjectMeta(
        obj_id=obj_id,
        source_kind="duckdb",
        upstream_ids=upstream_ids,
        filter_signature="dt>=2026-12-01;country=US",
        parquet_uri="/data/query_results/obj_3.parquet",
        columns=columns,
        row_count=42,
        created_at=datetime(2026, 12, 18, 10, 0, tzinfo=UTC),
    )


def test_data_object_meta_preserves_lineage_and_rejects_invalid_columns() -> None:
    """Lineage metadata records upstream IDs and rejects duplicate, empty, or invalid columns."""
    meta = _sample_meta(
        (
            ColumnMeta(name="dt", data_type=LogicalDataType.TEMPORAL),
            ColumnMeta(
                name="spend_usd", data_type=LogicalDataType.NUMERIC, additivity=Additivity.ADDITIVE
            ),
            ColumnMeta(
                name="roas", data_type=LogicalDataType.NUMERIC, additivity=Additivity.NON_ADDITIVE
            ),
        )
    )
    assert meta.upstream_ids == ("obj_1", "obj_2")
    assert meta.column_map()["roas"].additivity is Additivity.NON_ADDITIVE

    with pytest.raises(ValidationError):
        ColumnMeta(
            name="country",
            data_type=LogicalDataType.DIMENSION,
            additivity=Additivity.ADDITIVE,
        )
    with pytest.raises(ValidationError):
        _sample_meta(())
    with pytest.raises(ValidationError, match="Duplicate column names"):
        _sample_meta(
            (
                ColumnMeta(
                    name="spend_usd",
                    data_type=LogicalDataType.NUMERIC,
                    additivity=Additivity.ADDITIVE,
                ),
                ColumnMeta(
                    name="spend_usd",
                    data_type=LogicalDataType.NUMERIC,
                    additivity=Additivity.ADDITIVE,
                ),
            )
        )


@pytest.mark.parametrize(
    "payload",
    [
        "formatter: function(v) { return v; }",
        "() => alert(1)",
        "javascript:alert(1)",
        "<script>alert('xss')</script>",
        "img onerror=alert(1)",
    ],
)
def test_chart_spec_blocks_xss_script_payloads_and_extra_fields(payload: str) -> None:
    """Red-team XSS payloads in any string field and undeclared dict fields are rejected."""
    with pytest.raises(ValidationError, match="Unsafe script payload"):
        ChartSpec(
            chart_type=ChartType.BAR,
            obj_id="obj_1",
            title=payload,
            encodings=ChartEncodings(x="country", y=("spend_usd",)),
        )
    with pytest.raises(ValidationError, match="Unsafe script payload"):
        ChartSpec(
            chart_type=ChartType.BAR,
            obj_id="obj_1",
            title="正常中文标题 -> 对比趋势",
            encodings=ChartEncodings(x="country", y=("spend_usd",)),
            note=payload,
        )
    with pytest.raises(ValidationError, match="Unsafe script payload"):
        ChartEncodings(x=payload, y=("spend_usd",))

    with pytest.raises(ValidationError):
        ChartSpec.model_validate(
            {
                "chart_type": "bar",
                "obj_id": "obj_1",
                "title": "Spend by Country",
                "encodings": {"x": "country", "y": ["spend_usd"]},
                "raw_option": {"tooltip": {"formatter": "function(){}"}},
            }
        )


def test_chart_spec_allows_clean_text_and_empty_note() -> None:
    """Clean titles with Chinese text and arrows (-> / →) pass validation."""
    spec = ChartSpec(
        chart_type=ChartType.LINE,
        obj_id="obj_1",
        title="美区投放 ROAS 趋势 (D0 -> D7)",
        encodings=ChartEncodings(x="dt", y=("roas",)),
        template_id="dual_axis_spend_roas",
        note="",
    )
    assert spec.note == ""
    with pytest.raises(ValidationError):
        ChartSpec(
            chart_type=ChartType.LINE,
            obj_id="obj_1",
            title="   ",
            encodings=ChartEncodings(x="dt", y=("roas",)),
        )


def test_non_additive_ratio_blocks_pie_and_stacked_charts() -> None:
    """Non-additive ratios (e.g. ROAS) cannot render pie or stacked_bar."""
    meta = _sample_meta(
        (
            ColumnMeta(name="country", data_type=LogicalDataType.DIMENSION),
            ColumnMeta(name="channel", data_type=LogicalDataType.DIMENSION),
            ColumnMeta(
                name="roas", data_type=LogicalDataType.NUMERIC, additivity=Additivity.NON_ADDITIVE
            ),
        )
    )
    enc_single = ChartEncodings(x="country", y=("roas",))
    eligible_single = eligible_chart_types(meta, enc_single)
    assert ChartType.PIE not in eligible_single
    assert ChartType.STACKED_BAR not in eligible_single
    assert ChartType.BAR in eligible_single
    assert ChartType.LINE in eligible_single
    assert ChartType.TABLE in eligible_single

    enc_series = ChartEncodings(x="country", y=("roas",), series="channel")
    eligible_series = eligible_chart_types(meta, enc_series)
    assert ChartType.STACKED_BAR not in eligible_series
    assert ChartType.TABLE in eligible_series

    pie_spec = ChartSpec(
        chart_type=ChartType.PIE, obj_id="obj_3", title="ROAS占比", encodings=enc_single
    )
    with pytest.raises(RecoverableToolError) as exc_info:
        validate_chart_eligibility(pie_spec, meta)
    assert exc_info.value.disposition is FailureDisposition.RECOVERABLE_TOOL
    assert exc_info.value.code == "INELIGIBLE_CHART_TYPE"
    assert "bar" in exc_info.value.details["eligible_chart_types"]
    assert "pie" not in exc_info.value.details["eligible_chart_types"]


def test_semi_additive_metric_blocks_stacking_without_temporal_axis() -> None:
    """Semi-additive metrics forbid pie/stacking when not anchored on a temporal X axis."""
    meta = _sample_meta(
        (
            ColumnMeta(name="dt", data_type=LogicalDataType.TEMPORAL),
            ColumnMeta(name="country", data_type=LogicalDataType.DIMENSION),
            ColumnMeta(name="plan", data_type=LogicalDataType.DIMENSION),
            ColumnMeta(
                name="active_members",
                data_type=LogicalDataType.NUMERIC,
                additivity=Additivity.SEMI_ADDITIVE,
            ),
        )
    )
    no_time = eligible_chart_types(
        meta, ChartEncodings(x="country", y=("active_members",), series="plan")
    )
    assert ChartType.PIE not in no_time
    assert ChartType.STACKED_BAR not in no_time

    with_time = eligible_chart_types(
        meta, ChartEncodings(x="dt", y=("active_members",), series="plan")
    )
    assert ChartType.STACKED_BAR in with_time
    assert ChartType.PIE not in with_time


def test_additive_metric_and_specialized_chart_shapes_pass_eligibility() -> None:
    """Additive metrics enable pie/bar/table switching; dual-axis and KPI work."""
    meta = _sample_meta(
        (
            ColumnMeta(name="dt", data_type=LogicalDataType.TEMPORAL),
            ColumnMeta(name="country", data_type=LogicalDataType.DIMENSION),
            ColumnMeta(
                name="spend_usd", data_type=LogicalDataType.NUMERIC, additivity=Additivity.ADDITIVE
            ),
            ColumnMeta(
                name="roas", data_type=LogicalDataType.NUMERIC, additivity=Additivity.NON_ADDITIVE
            ),
        )
    )
    cat_enc = ChartEncodings(x="country", y=("spend_usd",))
    for chart_type in (ChartType.BAR, ChartType.PIE, ChartType.TABLE):
        allowed = validate_chart_eligibility(
            ChartSpec(chart_type=chart_type, obj_id="obj_3", title="Spend", encodings=cat_enc),
            meta,
        )
        assert {ChartType.BAR, ChartType.PIE, ChartType.TABLE}.issubset(set(allowed))

    dual = eligible_chart_types(meta, ChartEncodings(x="dt", y=("spend_usd",), y2=("roas",)))
    assert ChartType.DUAL_AXIS in dual

    kpi = eligible_chart_types(meta, ChartEncodings(y=("spend_usd",)))
    assert ChartType.KPI_CARD in kpi


@pytest.mark.parametrize(
    "removed_type",
    ["stacked_area", "funnel", "waterfall", "heatmap", "scatter"],
)
def test_chart_spec_rejects_removed_chart_types(removed_type: str) -> None:
    assert len(ChartType) == 7
    with pytest.raises(ValidationError):
        ChartSpec.model_validate(
            {
                "chart_type": removed_type,
                "obj_id": "obj_1",
                "title": "Removed",
                "encodings": {"x": "dt", "y": ["spend_usd"]},
            }
        )


def test_eligibility_rejects_missing_columns_mismatched_object_and_non_numeric_y() -> None:
    """Missing columns, wrong obj_id, or non-numeric Y columns raise RecoverableToolError."""
    meta = _sample_meta(
        (
            ColumnMeta(name="country", data_type=LogicalDataType.DIMENSION),
            ColumnMeta(
                name="spend_usd", data_type=LogicalDataType.NUMERIC, additivity=Additivity.ADDITIVE
            ),
        )
    )
    with pytest.raises(RecoverableToolError) as missing_exc:
        eligible_chart_types(meta, ChartEncodings(x="country", y=("revenue_usd",)))
    assert missing_exc.value.code == "MISSING_CHART_COLUMN"

    with pytest.raises(RecoverableToolError) as non_num_exc:
        eligible_chart_types(meta, ChartEncodings(x="country", y=("country",)))
    assert non_num_exc.value.code == "NON_NUMERIC_METRIC"

    with pytest.raises(RecoverableToolError) as mismatch_exc:
        validate_chart_eligibility(
            ChartSpec(
                chart_type=ChartType.BAR,
                obj_id="obj_other",
                title="Spend",
                encodings=ChartEncodings(x="country", y=("spend_usd",)),
            ),
            meta,
        )
    assert mismatch_exc.value.code == "CHART_OBJECT_MISMATCH"
