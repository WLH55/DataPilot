"""Offline unit tests for core visualization contracts and Chart Eligibility Matrix."""

from __future__ import annotations

from decimal import Decimal

import pytest
from pydantic import TypeAdapter, ValidationError

from datapilot.core import (
    AgentEvent,
    ChartEncodings,
    ChartReportBlock,
    ChartSort,
    ChartSpec,
    ChartType,
    ColumnDisplayMeta,
    DataObjectExpiredError,
    DataObjectMeta,
    DataPilotError,
    KpiMetricItem,
    KpiReportBlock,
    ReportBlock,
    SessionTurnRecord,
    TableReportBlock,
    deserialize_column_display_meta,
    validate_chart_eligibility,
    validate_report_blocks,
)

REPORT_BLOCK_ADAPTER: TypeAdapter[ReportBlock] = TypeAdapter(ReportBlock)


def _sample_meta(
    *,
    row_count: int = 5,
    is_truncated: bool = False,
) -> DataObjectMeta:
    return DataObjectMeta(
        obj_id="obj_1",
        sql="SELECT stat_date, country, cost, dau, roi_6, clicks FROM ads",
        row_count=row_count,
        is_truncated=is_truncated,
        columns=(
            ColumnDisplayMeta(
                key="stat_date",
                display_name="统计日期",
                source_kind="column",
                lane="green",
                value_type="temporal",
                semantic_role="temporal",
            ),
            ColumnDisplayMeta(
                key="country",
                display_name="国家",
                source_kind="column",
                lane="green",
                value_type="categorical",
                semantic_role="dimension",
            ),
            ColumnDisplayMeta(
                key="cost",
                display_name="花费 (USD)",
                source_kind="metric",
                lane="green",
                unit="USD",
                additivity="additive",
                value_type="numeric",
                semantic_role="measure",
            ),
            ColumnDisplayMeta(
                key="dau",
                display_name="日活用户",
                source_kind="column",
                lane="green",
                unit="count",
                additivity="semi_additive",
                value_type="numeric",
                semantic_role="measure",
            ),
            ColumnDisplayMeta(
                key="roi_6",
                display_name="D6 ROI",
                source_kind="metric",
                lane="green",
                unit="%",
                additivity="non_additive",
                value_type="numeric",
                semantic_role="measure",
            ),
            ColumnDisplayMeta(
                key="clicks",
                display_name="点击数",
                source_kind="column",
                lane="green",
                unit="count",
                additivity="additive",
                value_type="numeric",
                semantic_role="measure",
            ),
            ColumnDisplayMeta(
                key="custom_score",
                display_name="自定义分",
                source_kind="derived",
                lane="yellow",
                additivity=None,
                value_type="numeric",
                semantic_role="measure",
            ),
        ),
    )


def test_core_contract_extensions_and_backward_defaults() -> None:
    assert issubclass(DataObjectExpiredError, DataPilotError)

    default_col = ColumnDisplayMeta(
        key="country",
        display_name="国家",
        source_kind="column",
        lane="green",
    )
    assert default_col.value_type == "categorical"
    assert default_col.semantic_role == "dimension"

    legacy_turn = SessionTurnRecord(
        turn_index=1,
        user_question="昨日花费",
        assistant_answer="$100.00",
    )
    assert legacy_turn.report_blocks == ()
    assert legacy_turn.frozen_objects == {}

    ev_block = AgentEvent(kind="report_block", step=2, data={"block_id": "b1"})
    ev_err = AgentEvent(kind="error", step=2, message="timeout")
    assert ev_block.kind == "report_block"
    assert ev_err.kind == "error"


def test_kpi_block_rejects_static_values_and_accepts_column_binding() -> None:
    valid = REPORT_BLOCK_ADAPTER.validate_python(
        {
            "block_id": "kpi_1",
            "kind": "kpi",
            "title": "核心概览",
            "obj_id": "obj_1",
            "metrics": [
                {
                    "column_key": "cost",
                    "label": "总花费",
                    "row_index": 0,
                    "delta_column_key": "roi_6",
                    "delta_label": "D6 ROI",
                }
            ],
        }
    )
    assert isinstance(valid, KpiReportBlock)
    assert valid.metrics[0].column_key == "cost"
    assert valid.metrics[0].delta_column_key == "roi_6"

    # Reject LLM-authored static numeric string on KpiMetricItem
    with pytest.raises(ValidationError, match="value"):
        REPORT_BLOCK_ADAPTER.validate_python(
            {
                "block_id": "kpi_bad",
                "kind": "kpi",
                "title": "伪造卡片",
                "obj_id": "obj_1",
                "metrics": [
                    {
                        "column_key": "cost",
                        "label": "总花费",
                        "value": "$86,420",
                    }
                ],
            }
        )

    # Reject unused template_id / extra fields on ChartSpec
    with pytest.raises(ValidationError, match="template_id"):
        ChartSpec.model_validate({"chart_type": "bar", "template_id": "legacy_tpl"})

    # Reject empty KPI metrics list
    with pytest.raises(ValidationError):
        KpiReportBlock(block_id="kpi_empty", title="空卡片", obj_id="obj_1", metrics=[])


@pytest.mark.parametrize(
    "payload",
    [
        "function(v) { return v; }",
        "val => val * 100",
        "<script>alert(1)</script>",
        "javascript:alert(1)",
        "eval('1+1')",
        "new Function('return 1')",
    ],
)
def test_visualization_models_reject_js_and_html_snippets(payload: str) -> None:
    with pytest.raises(ValidationError, match="禁止的脚本/HTML"):
        ChartReportBlock(
            block_id="c1",
            title=payload,
            obj_id="obj_1",
            chart_spec=ChartSpec(
                chart_type="bar", encodings=ChartEncodings(x="country", y=["cost"])
            ),
        )
    with pytest.raises(ValidationError, match="禁止的脚本/HTML"):
        KpiMetricItem(column_key="cost", label=payload)


def test_chart_eligibility_rule_1_non_additive_forbids_pie_and_stacked() -> None:
    meta = _sample_meta()
    forbidden_types: tuple[ChartType, ...] = ("pie", "donut", "stacked_bar", "stacked_area")
    for bad_type in forbidden_types:
        spec = ChartSpec(
            chart_type=bad_type,
            encodings=ChartEncodings(x="stat_date", y=["roi_6"]),
        )
        errs = validate_chart_eligibility(spec, meta)
        assert any("non_additive" in e and "roi_6" in e for e in errs), (bad_type, errs)

    # Non-additive metric IS allowed on bar/line/dual_axis
    bar_spec = ChartSpec(chart_type="bar", encodings=ChartEncodings(x="country", y=["roi_6"]))
    assert validate_chart_eligibility(bar_spec, meta) == []
    line_spec = ChartSpec(chart_type="line", encodings=ChartEncodings(x="stat_date", y=["roi_6"]))
    assert validate_chart_eligibility(line_spec, meta) == []


def test_chart_eligibility_rule_2_semi_additive_on_temporal_axis() -> None:
    meta = _sample_meta()
    forbidden_types: tuple[ChartType, ...] = ("pie", "donut", "stacked_bar", "stacked_area")
    for bad_type in forbidden_types:
        spec = ChartSpec(
            chart_type=bad_type,
            encodings=ChartEncodings(x="stat_date", y=["dau"]),
        )
        errs = validate_chart_eligibility(spec, meta)
        assert any("semi_additive" in e and "dau" in e for e in errs), (bad_type, errs)

    # Semi-additive across non-temporal dimension IS allowed on stacked_bar / pie (<=12 rows)
    non_temporal = ChartSpec(
        chart_type="stacked_bar",
        encodings=ChartEncodings(x="country", y=["dau"]),
    )
    assert validate_chart_eligibility(non_temporal, meta) == []

    # Semi-additive on temporal axis IS allowed on line/bar
    temporal_line = ChartSpec(
        chart_type="line",
        encodings=ChartEncodings(x="stat_date", y=["dau"]),
    )
    assert validate_chart_eligibility(temporal_line, meta) == []


def test_chart_eligibility_rule_3_pie_forbids_truncated_or_negative() -> None:
    truncated_meta = _sample_meta(is_truncated=True)
    pie_types: tuple[ChartType, ...] = ("pie", "donut")
    for pie_type in pie_types:
        spec = ChartSpec(
            chart_type=pie_type,
            encodings=ChartEncodings(x="country", y=["cost"]),
        )
        errs = validate_chart_eligibility(spec, truncated_meta)
        assert any("is_truncated" in e for e in errs)

    normal_meta = _sample_meta(row_count=2, is_truncated=False)
    neg_rows = [
        {"country": "US", "cost": Decimal("120.5")},
        {"country": "JP", "cost": Decimal("-5.0")},
    ]
    for pie_type in pie_types:
        spec = ChartSpec(
            chart_type=pie_type,
            encodings=ChartEncodings(x="country", y=["cost"]),
        )
        errs = validate_chart_eligibility(spec, normal_meta, neg_rows)
        assert any("负值" in e and "cost" in e for e in errs)

    pos_rows = [
        {"country": "US", "cost": Decimal("120.5")},
        {"country": "JP", "cost": Decimal("0")},
    ]
    spec_ok = ChartSpec(chart_type="pie", encodings=ChartEncodings(x="country", y=["cost"]))
    assert validate_chart_eligibility(spec_ok, normal_meta, pos_rows) == []


def test_chart_eligibility_rule_4_line_and_area_require_temporal_x() -> None:
    meta = _sample_meta()
    temporal_types: tuple[ChartType, ...] = ("line", "area", "stacked_area")
    for bad_type in temporal_types:
        spec = ChartSpec(
            chart_type=bad_type,
            encodings=ChartEncodings(x="country", y=["cost"]),
        )
        errs = validate_chart_eligibility(spec, meta)
        assert any("temporal" in e and "country" in e for e in errs), (bad_type, errs)

    ok_area = ChartSpec(
        chart_type="stacked_area",
        encodings=ChartEncodings(x="stat_date", y=["cost"]),
    )
    assert validate_chart_eligibility(ok_area, meta) == []


def test_chart_eligibility_rule_5_over_12_rows_pie_requires_additive() -> None:
    many_meta = _sample_meta(row_count=20, is_truncated=False)
    rows = [
        {"country": f"C{i}", "cost": 10 + i, "dau": 5 + i, "custom_score": i} for i in range(20)
    ]

    # Strict additive -> ALLOWED (>12 rows triggers frontend Top-10+其他 aggregation)
    ok_pie = ChartSpec(chart_type="pie", encodings=ChartEncodings(x="country", y=["cost"]))
    assert validate_chart_eligibility(ok_pie, many_meta, rows) == []

    # semi_additive or additivity=None -> FORBIDDEN when row_count > 12
    for col_key in ("dau", "custom_score"):
        bad_pie = ChartSpec(
            chart_type="donut",
            encodings=ChartEncodings(x="country", y=[col_key]),
        )
        errs = validate_chart_eligibility(bad_pie, many_meta, rows)
        assert any("超过 12 行" in e and col_key in e for e in errs), (col_key, errs)


def test_chart_eligibility_structural_prerequisites_and_report_blocks_batch() -> None:
    meta = _sample_meta(row_count=3)

    # dual_axis requires >= 2 measures
    bad_dual = ChartSpec(
        chart_type="dual_axis", encodings=ChartEncodings(x="stat_date", y=["cost"])
    )
    assert any("至少需要 2 个度量列" in e for e in validate_chart_eligibility(bad_dual, meta))
    ok_dual = ChartSpec(
        chart_type="dual_axis",
        encodings=ChartEncodings(x="stat_date", y=["cost"], y2=["roi_6"]),
    )
    assert validate_chart_eligibility(ok_dual, meta) == []

    # scatter requires >= 2 numeric columns
    bad_scatter = ChartSpec(
        chart_type="scatter",
        encodings=ChartEncodings(x="country", y=["cost"]),
    )
    assert any("数值列" in e for e in validate_chart_eligibility(bad_scatter, meta))
    ok_scatter = ChartSpec(
        chart_type="scatter",
        encodings=ChartEncodings(x="cost", y=["clicks"]),
    )
    assert validate_chart_eligibility(ok_scatter, meta) == []

    # Missing x/y on cartesian chart & unknown sort_by field
    missing_xy = ChartSpec(
        chart_type="bar",
        encodings=ChartEncodings(),
        sort_by=ChartSort(field="nonexistent", direction="desc"),
    )
    errs = validate_chart_eligibility(missing_xy, meta)
    assert any("nonexistent" in e for e in errs)
    assert any("X 轴" in e for e in errs)
    assert any("Y 轴" in e for e in errs)

    # validate_report_blocks happy path (batch of KPI + Chart + Table)
    valid_batch: list[ReportBlock] = [
        KpiReportBlock(
            block_id="b1",
            title="概览",
            obj_id="obj_1",
            metrics=[KpiMetricItem(column_key="cost", label="花费", row_index=0)],
        ),
        ChartReportBlock(
            block_id="b2",
            title="趋势",
            obj_id="obj_1",
            chart_spec=ok_dual,
        ),
        TableReportBlock(
            block_id="b3",
            title="明细",
            obj_id="obj_1",
            columns=["stat_date", "country", "cost"],
        ),
    ]
    assert validate_report_blocks(valid_batch, {"obj_1": meta}) == []

    # validate_report_blocks catches missing obj_id, KPI row_index OOB, bad table column, bad chart
    invalid_batch: list[ReportBlock] = [
        KpiReportBlock(
            block_id="k_oob",
            title="越界",
            obj_id="obj_1",
            metrics=[
                KpiMetricItem(
                    column_key="cost",
                    label="花费",
                    row_index=5,
                    delta_column_key="missing_delta",
                )
            ],
        ),
        TableReportBlock(
            block_id="t_missing_obj",
            title="未知对象",
            obj_id="obj_999",
        ),
        TableReportBlock(
            block_id="t_bad_col",
            title="坏列",
            obj_id="obj_1",
            columns=["cost", "ghost_col"],
        ),
    ]
    batch_errs = validate_report_blocks(invalid_batch, {"obj_1": meta})
    assert any("row_index=5" in e for e in batch_errs)
    assert any("missing_delta" in e for e in batch_errs)
    assert any("obj_999" in e for e in batch_errs)
    assert any("ghost_col" in e for e in batch_errs)


def test_deserialize_column_display_meta_handles_null_and_rejects_invalid() -> None:
    meta = deserialize_column_display_meta(
        {
            "key": "country",
            "display_name": "国家",
            "value_type": None,
            "semantic_role": None,
        }
    )
    assert meta.value_type == "categorical"
    assert meta.semantic_role == "dimension"

    with pytest.raises(ValueError, match="value_type"):
        deserialize_column_display_meta(
            {"key": "country", "display_name": "国家", "value_type": "bogus"}
        )

    with pytest.raises(ValueError, match="semantic_role"):
        deserialize_column_display_meta(
            {"key": "country", "display_name": "国家", "semantic_role": "bogus"}
        )
