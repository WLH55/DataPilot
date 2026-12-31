import { describe, expect, it } from "vitest";
import { compileChartOption } from "./chartCompiler";
import type { ChartSpec, ColumnDisplayMeta } from "./types";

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

describe("compileChartOption (pure-data zero-XSS ECharts compiler)", () => {
  const baseCols: ColumnDisplayMeta[] = [
    col({ key: "stat_date", display_name: "日期", value_type: "temporal", semantic_role: "temporal" }),
    col({
      key: "slot",
      display_name: "广告位",
      value_type: "numeric",
      semantic_role: "dimension",
      has_value_anchors: true,
    }),
    col({
      key: "cost",
      display_name: "总花费",
      unit: "USD",
      value_type: "numeric",
      semantic_role: "measure",
      additivity: "additive",
    }),
    col({
      key: "roi_6",
      display_name: "6日ROI",
      unit: "%",
      value_type: "numeric",
      semantic_role: "measure",
      additivity: "non_additive",
    }),
  ];

  const baseRows = [
    { stat_date: "2026-04-01", slot: 2, cost: 1200, roi_6: 44.68 },
    { stat_date: "2026-04-02", slot: 1, cost: 2500, roi_6: 52.1 },
  ];

  const valueLabels = {
    slot: { "1": "Feed Banner", "2": "Search Top" },
  };

  it("translates value_labels on X-axis categories and supports sorting + top_n", () => {
    const spec: ChartSpec = {
      chart_type: "bar",
      encodings: { x: "slot", y: ["cost"] },
      sort_by: { field: "cost", direction: "desc" },
      top_n: 1,
    };
    const option = compileChartOption(spec, baseRows, baseCols, valueLabels);
    const xAxis = option.xAxis as { data: string[] };
    const series = option.series as Array<{ type: string; data: number[] }>;
    expect(xAxis.data).toEqual(["Feed Banner"]);
    expect(series[0].type).toBe("bar");
    expect(series[0].data).toEqual([2500]);
  });

  it("compiles horizontal_bar with inverted category yAxis and value xAxis", () => {
    const spec: ChartSpec = {
      chart_type: "horizontal_bar",
      encodings: { x: "slot", y: ["cost"] },
    };
    const option = compileChartOption(spec, baseRows, baseCols, valueLabels);
    const xAxis = option.xAxis as { type: string };
    const yAxis = option.yAxis as { type: string; inverse: boolean; data: string[] };
    expect(xAxis.type).toBe("value");
    expect(yAxis.type).toBe("category");
    expect(yAxis.inverse).toBe(true);
    expect(yAxis.data).toEqual(["Search Top", "Feed Banner"]);
  });

  it("compiles line, area, stacked_bar, and stacked_area properly", () => {
    const lineOpt = compileChartOption(
      { chart_type: "line", encodings: { x: "stat_date", y: ["cost"] }, smooth: true },
      baseRows,
      baseCols,
    );
    expect((lineOpt.series as Array<Record<string, unknown>>)[0].smooth).toBe(true);

    const areaOpt = compileChartOption(
      { chart_type: "area", encodings: { x: "stat_date", y: ["cost"] } },
      baseRows,
      baseCols,
    );
    expect((areaOpt.series as Array<Record<string, unknown>>)[0].areaStyle).toBeDefined();

    const stackedBarOpt = compileChartOption(
      { chart_type: "stacked_bar", encodings: { x: "stat_date", y: ["cost"], series: "slot" } },
      baseRows,
      baseCols,
      valueLabels,
    );
    const sbSeries = stackedBarOpt.series as Array<{ name: string; stack?: string }>;
    expect(sbSeries.map((s) => s.name)).toEqual(["Search Top", "Feed Banner"]);
    expect(sbSeries.every((s) => s.stack === "total")).toBe(true);

    const stackedAreaOpt = compileChartOption(
      { chart_type: "stacked_area", encodings: { x: "stat_date", y: ["cost"], series: "slot" } },
      baseRows,
      baseCols,
      valueLabels,
    );
    const saSeries = stackedAreaOpt.series as Array<{ stack?: string; areaStyle?: unknown }>;
    expect(saSeries.every((s) => s.stack === "total" && Boolean(s.areaStyle))).toBe(true);
  });

  it("aggregates ranks 11+ into 其他 on pie/donut ONLY for >12 additive rows", () => {
    const catCols = [
      col({ key: "country", value_type: "categorical", semantic_role: "dimension" }),
      col({
        key: "cost",
        display_name: "花费",
        unit: "USD",
        value_type: "numeric",
        semantic_role: "measure",
        additivity: "additive",
      }),
    ];
    const rows15 = Array.from({ length: 15 }, (_, idx) => ({
      country: `C${idx + 1}`,
      cost: (idx + 1) * 10,
    }));

    const donutOpt = compileChartOption(
      { chart_type: "donut", encodings: { x: "country", y: ["cost"] } },
      rows15,
      catCols,
    );
    const pieSeries = (donutOpt.series as Array<{ radius: unknown; data: Array<{ name: string; value: number }> }>)[0];
    expect(pieSeries.radius).toEqual(["44%", "70%"]);
    expect(pieSeries.data).toHaveLength(11);
    expect(pieSeries.data[0]).toEqual({ name: "C15", value: 150 });
    expect(pieSeries.data[10]).toEqual({ name: "其他", value: 10 + 20 + 30 + 40 + 50 });
  });

  it("compiles dual_axis with separate bar/line yAxisIndex and scatter with [x, y] pairs", () => {
    const dualOpt = compileChartOption(
      { chart_type: "dual_axis", encodings: { x: "stat_date", y: ["cost"], y2: ["roi_6"] } },
      baseRows,
      baseCols,
    );
    const dualSeries = dualOpt.series as Array<{ type: string; yAxisIndex: number }>;
    expect(dualSeries).toHaveLength(2);
    expect(dualSeries[0]).toMatchObject({ type: "bar", yAxisIndex: 0 });
    expect(dualSeries[1]).toMatchObject({ type: "line", yAxisIndex: 1 });
    expect(Array.isArray(dualOpt.yAxis)).toBe(true);

    const scatterOpt = compileChartOption(
      { chart_type: "scatter", encodings: { x: "cost", y: ["roi_6"], series: "slot" } },
      baseRows,
      baseCols,
      valueLabels,
    );
    const scatterSeries = scatterOpt.series as Array<{ name: string; type: string; data: number[][] }>;
    expect(scatterSeries).toHaveLength(2);
    expect(scatterSeries[0].type).toBe("scatter");
    expect(scatterSeries[0].data[0]).toEqual([1200, 44.68]);
  });

  it("only sums duplicate (xKey, seriesKey) cells for strictly additive measures", () => {
    const extendedCols: ColumnDisplayMeta[] = [
      ...baseCols,
      col({
        key: "dau",
        display_name: "日活",
        value_type: "numeric",
        semantic_role: "measure",
        additivity: "semi_additive",
      }),
      col({
        key: "derived_ratio",
        display_name: "衍生比率",
        value_type: "numeric",
        semantic_role: "measure",
        additivity: null,
      }),
    ];
    const duplicateRows = [
      { stat_date: "2026-04-01", slot: 1, cost: 1200, roi_6: 44.68, dau: 500, derived_ratio: 1.5 },
      { stat_date: "2026-04-01", slot: 1, cost: 800, roi_6: 52.1, dau: 600, derived_ratio: 2.5 },
    ];

    const nonAdditiveOpt = compileChartOption(
      { chart_type: "line", encodings: { x: "stat_date", y: ["roi_6"], series: "slot" } },
      duplicateRows,
      extendedCols,
      valueLabels,
    );
    const roiSeries = nonAdditiveOpt.series as Array<{ name: string; data: Array<number | null> }>;
    expect(roiSeries).toHaveLength(1);
    expect(roiSeries[0].data).toEqual([44.68]);

    const semiAdditiveOpt = compileChartOption(
      { chart_type: "line", encodings: { x: "stat_date", y: ["dau"], series: "slot" } },
      duplicateRows,
      extendedCols,
      valueLabels,
    );
    const dauSeries = semiAdditiveOpt.series as Array<{ name: string; data: Array<number | null> }>;
    expect(dauSeries[0].data).toEqual([500]);

    const unknownAdditivityOpt = compileChartOption(
      { chart_type: "line", encodings: { x: "stat_date", y: ["derived_ratio"], series: "slot" } },
      duplicateRows,
      extendedCols,
      valueLabels,
    );
    const ratioSeries = unknownAdditivityOpt.series as Array<{ name: string; data: Array<number | null> }>;
    expect(ratioSeries[0].data).toEqual([1.5]);

    const additiveOpt = compileChartOption(
      { chart_type: "bar", encodings: { x: "stat_date", y: ["cost"], series: "slot" } },
      duplicateRows,
      extendedCols,
      valueLabels,
    );
    const costSeries = additiveOpt.series as Array<{ name: string; data: Array<number | null> }>;
    expect(costSeries).toHaveLength(1);
    expect(costSeries[0].data).toEqual([2000]);
  });
});
