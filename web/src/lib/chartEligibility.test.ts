import { describe, expect, it } from "vitest";
import {
  ALL_CHART_TYPES,
  evaluateChartEligibility,
  validateChartSpecEligibility,
} from "./chartEligibility";
import type { ColumnDisplayMeta } from "./types";

function col(partial: Partial<ColumnDisplayMeta> & { key: string }): ColumnDisplayMeta {
  return {
    display_name: partial.key,
    source_kind: "column",
    lane: "green",
    unit: null,
    metric_code: null,
    table_ref: null,
    column_name: partial.key,
    is_masked: false,
    value_type: "categorical",
    semantic_role: "dimension",
    ...partial,
  };
}

describe("Chart Eligibility Matrix (5 hard red lines + structural prerequisites)", () => {
  it("Rule 1: forbids pie, donut, stacked_bar, stacked_area for non_additive measures", () => {
    const columns = [
      col({ key: "stat_date", value_type: "temporal", semantic_role: "temporal" }),
      col({
        key: "roi_6",
        display_name: "6日ROI",
        source_kind: "metric",
        value_type: "numeric",
        semantic_role: "measure",
        additivity: "non_additive",
      }),
    ];
    const rows = [
      { stat_date: "2026-04-01", roi_6: 1.2 },
      { stat_date: "2026-04-02", roi_6: 1.5 },
    ];

    const matrix = evaluateChartEligibility(columns, rows, { obj_id: "obj_1", row_count: 2 });
    expect(matrix.pie.eligible).toBe(false);
    expect(matrix.pie.reason).toContain("不可加指标");
    expect(matrix.donut.eligible).toBe(false);
    expect(matrix.stacked_bar.eligible).toBe(false);
    expect(matrix.stacked_area.eligible).toBe(false);

    expect(matrix.bar.eligible).toBe(true);
    expect(matrix.line.eligible).toBe(true);
    expect(matrix.table.eligible).toBe(true);
  });

  it("Rule 2: forbids pie/donut/stacked for semi_additive measure on temporal X-axis, allows on categorical X-axis", () => {
    const temporalCols = [
      col({ key: "stat_date", value_type: "temporal", semantic_role: "temporal" }),
      col({
        key: "dau",
        display_name: "日活",
        value_type: "numeric",
        semantic_role: "measure",
        additivity: "semi_additive",
      }),
    ];
    const temporalMatrix = evaluateChartEligibility(
      temporalCols,
      [{ stat_date: "2026-04-01", dau: 100 }],
      { obj_id: "obj_1", row_count: 1 },
    );
    expect(temporalMatrix.pie.eligible).toBe(false);
    expect(temporalMatrix.stacked_bar.eligible).toBe(false);
    expect(temporalMatrix.stacked_area.eligible).toBe(false);
    expect(temporalMatrix.line.eligible).toBe(true);

    const catCols = [
      col({ key: "country", value_type: "categorical", semantic_role: "dimension" }),
      col({
        key: "dau",
        value_type: "numeric",
        semantic_role: "measure",
        additivity: "semi_additive",
      }),
    ];
    const catMatrix = evaluateChartEligibility(
      catCols,
      [
        { country: "US", dau: 100 },
        { country: "JP", dau: 60 },
      ],
      { obj_id: "obj_2", row_count: 2 },
    );
    expect(catMatrix.pie.eligible).toBe(true);
    expect(catMatrix.stacked_bar.eligible).toBe(true);
  });

  it("Rule 3: forbids pie/donut when measure has negative values or data object is truncated", () => {
    const columns = [
      col({ key: "channel", value_type: "categorical", semantic_role: "dimension" }),
      col({
        key: "profit",
        value_type: "numeric",
        semantic_role: "measure",
        additivity: "additive",
      }),
    ];

    const negMatrix = evaluateChartEligibility(
      columns,
      [
        { channel: "A", profit: 500 },
        { channel: "B", profit: -120 },
      ],
      { obj_id: "obj_neg", row_count: 2, is_truncated: false },
    );
    expect(negMatrix.pie.eligible).toBe(false);
    expect(negMatrix.pie.reason).toContain("负值");
    expect(negMatrix.donut.eligible).toBe(false);
    expect(negMatrix.bar.eligible).toBe(true);

    const truncMatrix = evaluateChartEligibility(
      columns,
      [
        { channel: "A", profit: 500 },
        { channel: "B", profit: 200 },
      ],
      { obj_id: "obj_trunc", row_count: 2, is_truncated: true },
    );
    expect(truncMatrix.pie.eligible).toBe(false);
    expect(truncMatrix.pie.reason).toContain("截断");
    expect(truncMatrix.donut.eligible).toBe(false);
    expect(truncMatrix.horizontal_bar.eligible).toBe(true);
  });

  it("Rule 4: forbids line, area, stacked_area when temporal X-axis is missing", () => {
    const columns = [
      col({ key: "campaign", value_type: "categorical", semantic_role: "dimension" }),
      col({
        key: "cost",
        value_type: "numeric",
        semantic_role: "measure",
        additivity: "additive",
      }),
    ];
    const matrix = evaluateChartEligibility(
      columns,
      [{ campaign: "C1", cost: 100 }],
      { obj_id: "obj_cat", row_count: 1 },
    );
    expect(matrix.line.eligible).toBe(false);
    expect(matrix.line.reason).toContain("时间列");
    expect(matrix.area.eligible).toBe(false);
    expect(matrix.stacked_area.eligible).toBe(false);
    expect(matrix.bar.eligible).toBe(true);
  });

  it("Rule 5: allows >12 rows on pie/donut ONLY for strictly additive measures", () => {
    const additiveCols = [
      col({ key: "country", value_type: "categorical", semantic_role: "dimension" }),
      col({
        key: "cost",
        value_type: "numeric",
        semantic_role: "measure",
        additivity: "additive",
      }),
    ];
    const rows20 = Array.from({ length: 20 }, (_, i) => ({
      country: `C${i + 1}`,
      cost: (20 - i) * 100,
    }));
    const addMatrix = evaluateChartEligibility(additiveCols, rows20, {
      obj_id: "obj_20",
      row_count: 20,
      is_truncated: false,
    });
    expect(addMatrix.pie.eligible).toBe(true);
    expect(addMatrix.donut.eligible).toBe(true);

    const semiCols = [
      col({ key: "country", value_type: "categorical", semantic_role: "dimension" }),
      col({
        key: "dau",
        value_type: "numeric",
        semantic_role: "measure",
        additivity: "semi_additive",
      }),
    ];
    const semiRows20 = Array.from({ length: 20 }, (_, i) => ({
      country: `C${i + 1}`,
      dau: 100 + i,
    }));
    const semiMatrix = evaluateChartEligibility(semiCols, semiRows20, {
      obj_id: "obj_semi_20",
      row_count: 20,
      is_truncated: false,
    });
    expect(semiMatrix.pie.eligible).toBe(false);
    expect(semiMatrix.pie.reason).toContain("12 行");
    expect(semiMatrix.donut.eligible).toBe(false);
  });

  it("checks structural prerequisites for all 12 views including dual_axis and scatter", () => {
    const twoMeasures = [
      col({ key: "stat_date", value_type: "temporal", semantic_role: "temporal" }),
      col({
        key: "cost",
        value_type: "numeric",
        semantic_role: "measure",
        additivity: "additive",
      }),
      col({
        key: "roi_6",
        value_type: "numeric",
        semantic_role: "measure",
        additivity: "non_additive",
      }),
    ];
    const matrix = evaluateChartEligibility(
      twoMeasures,
      [{ stat_date: "2026-04-01", cost: 1000, roi_6: 1.3 }],
      { obj_id: "obj_dual", row_count: 1 },
    );
    expect(Object.keys(matrix)).toHaveLength(ALL_CHART_TYPES.length);
    expect(matrix.dual_axis.eligible).toBe(true);
    expect(matrix.scatter.eligible).toBe(true);
    expect(matrix.kpi.eligible).toBe(true);

    // Direct spec validator catches missing columns
    const errs = validateChartSpecEligibility(
      { chart_type: "bar", encodings: { x: "missing_x", y: ["cost"] } },
      twoMeasures,
      [],
      { obj_id: "obj_dual", row_count: 1 },
    );
    expect(errs.some((e) => e.includes("missing_x"))).toBe(true);
  });
});
