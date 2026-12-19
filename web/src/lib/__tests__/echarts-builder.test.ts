import { describe, expect, it } from "vitest";
import {
  buildChartRenderModel,
  CHART_PALETTE,
  CHART_TYPE_META,
  explainIneligibleChart,
  formatMetricValue,
} from "@/lib/echarts-builder";
import { ALL_CHART_TYPES, type ChartSpec, type ChartType, type DataRow } from "@/lib/types";

function getSeriesArray(option: Record<string, unknown>): Record<string, unknown>[] {
  const series = option.series;
  return Array.isArray(series) ? (series as Record<string, unknown>[]) : [];
}

describe("echarts-builder", () => {
  it("exposes Chinese metadata for all 12 chart types", () => {
    for (const type of ALL_CHART_TYPES) {
      const meta = CHART_TYPE_META[type];
      expect(meta).toBeDefined();
      expect(meta.type).toBe(type);
      expect(meta.label.length).toBeGreaterThan(0);
      expect(meta.icon.length).toBeGreaterThan(0);
    }
    expect(CHART_PALETTE).toContain("#0F766E");
  });

  it("renders line, bar, stacked_bar, and stacked_area with multi-series pivot and 0ms switching", () => {
    const spec: ChartSpec = {
      chart_type: "line",
      obj_id: "obj_ads_daily",
      title: "各渠道日花费趋势",
      encodings: { x: "dt", y: ["spend"], series: "channel" },
      note: "币种：USD",
    };
    const rows: DataRow[] = [
      { dt: "2026-03-01", channel: "Google", spend: 1200 },
      { dt: "2026-03-01", channel: "Meta", spend: 800 },
      { dt: "2026-03-02", channel: "Google", spend: 1500 },
      { dt: "2026-03-02", channel: "Meta", spend: 950 },
    ];

    for (const chartType of ["line", "bar", "stacked_bar", "stacked_area"] as const) {
      const model = buildChartRenderModel(spec, rows, chartType);
      expect(model.kind).toBe("echarts");
      if (model.kind !== "echarts") continue;

      expect(model.chartType).toBe(chartType);
      const series = getSeriesArray(model.option as Record<string, unknown>);
      expect(series).toHaveLength(2);
      expect(series.map((s) => s.name)).toEqual(["Google", "Meta"]);
      expect(series[0].data).toEqual([1200, 1500]);
      expect(series[1].data).toEqual([800, 950]);

      if (chartType === "stacked_bar" || chartType === "stacked_area") {
        expect(series[0].stack).toBe("total");
        expect(series[1].stack).toBe("total");
      } else {
        expect(series[0].stack).toBeUndefined();
      }
      if (chartType === "stacked_area") {
        expect(series[0].areaStyle).toBeDefined();
      }
    }
  });

  it("renders pie, dual_axis, funnel, waterfall, heatmap, and scatter accurately", () => {
    // 1. pie
    const pieSpec: ChartSpec = {
      chart_type: "pie",
      obj_id: "obj_pie",
      title: "渠道花费占比",
      encodings: { x: "channel", y: ["spend"] },
    };
    const pieRows: DataRow[] = [
      { channel: "Google", spend: 600 },
      { channel: "Meta", spend: 400 },
    ];
    const pieModel = buildChartRenderModel(pieSpec, pieRows);
    expect(pieModel.kind).toBe("echarts");
    if (pieModel.kind === "echarts") {
      const s = getSeriesArray(pieModel.option as Record<string, unknown>)[0];
      expect(s.type).toBe("pie");
      expect(s.data).toEqual([
        { name: "Google", value: 600 },
        { name: "Meta", value: 400 },
      ]);
    }

    // 2. dual_axis
    const dualSpec: ChartSpec = {
      chart_type: "dual_axis",
      obj_id: "obj_dual",
      title: "花费与 CTR 对比",
      encodings: { x: "dt", y: ["spend"], y2: ["ctr"] },
    };
    const dualRows: DataRow[] = [
      { dt: "2026-03-01", spend: 1000, ctr: 0.045 },
      { dt: "2026-03-02", spend: 1400, ctr: 0.052 },
    ];
    const dualModel = buildChartRenderModel(dualSpec, dualRows);
    expect(dualModel.kind).toBe("echarts");
    if (dualModel.kind === "echarts") {
      const series = getSeriesArray(dualModel.option as Record<string, unknown>);
      expect(series).toHaveLength(2);
      expect(series[0]).toMatchObject({ name: "spend", type: "bar", yAxisIndex: 0 });
      expect(series[1]).toMatchObject({ name: "ctr", type: "line", yAxisIndex: 1 });
      expect(Array.isArray(dualModel.option.yAxis)).toBe(true);
    }

    // 3. funnel
    const funnelSpec: ChartSpec = {
      chart_type: "funnel",
      obj_id: "obj_funnel",
      title: "订阅转化漏斗",
      encodings: { x: "stage", y: ["users"] },
    };
    const funnelRows: DataRow[] = [
      { stage: "曝光", users: 10000 },
      { stage: "试用", users: 1200 },
      { stage: "付费", users: 360 },
    ];
    const funnelModel = buildChartRenderModel(funnelSpec, funnelRows);
    expect(funnelModel.kind).toBe("echarts");
    if (funnelModel.kind === "echarts") {
      const s = getSeriesArray(funnelModel.option as Record<string, unknown>)[0];
      expect(s.type).toBe("funnel");
      expect(s.sort).toBe("none");
      expect(s.data).toHaveLength(3);
    }

    // 4. waterfall
    const wfSpec: ChartSpec = {
      chart_type: "waterfall",
      obj_id: "obj_wf",
      title: "净收入拆解",
      encodings: { x: "item", y: ["amount"] },
    };
    const wfRows: DataRow[] = [
      { item: "新订阅", amount: 500 },
      { item: "续费", amount: 300 },
      { item: "退款", amount: -120 },
    ];
    const wfModel = buildChartRenderModel(wfSpec, wfRows);
    expect(wfModel.kind).toBe("echarts");
    if (wfModel.kind === "echarts") {
      const series = getSeriesArray(wfModel.option as Record<string, unknown>);
      expect(series).toHaveLength(3);
      expect(series[0].data).toEqual([0, 500, 680]);
      expect(series[1].data).toEqual([500, 300, null]);
      expect(series[2].data).toEqual([null, null, 120]);
    }

    // 5. heatmap
    const hmSpec: ChartSpec = {
      chart_type: "heatmap",
      obj_id: "obj_hm",
      title: "国家 x 渠道 ROI 热力图",
      encodings: { x: "country", series: "channel", y: ["roi"] },
    };
    const hmRows: DataRow[] = [
      { country: "US", channel: "Google", roi: 2.1 },
      { country: "US", channel: "Meta", roi: 1.5 },
      { country: "UK", channel: "Google", roi: 1.8 },
    ];
    const hmModel = buildChartRenderModel(hmSpec, hmRows);
    expect(hmModel.kind).toBe("echarts");
    if (hmModel.kind === "echarts") {
      const s = getSeriesArray(hmModel.option as Record<string, unknown>)[0];
      expect(s.type).toBe("heatmap");
      expect(s.data).toEqual([
        [0, 0, 2.1],
        [0, 1, 1.5],
        [1, 0, 1.8],
      ]);
      expect(hmModel.option.visualMap).toMatchObject({ min: 1.5, max: 2.1 });
    }

    // 6. scatter
    const scatterSpec: ChartSpec = {
      chart_type: "scatter",
      obj_id: "obj_scatter",
      title: "投放花费与转化数相关性",
      encodings: { x: "spend", y: ["conversions"], series: "country" },
    };
    const scatterRows: DataRow[] = [
      { spend: 100, conversions: 12, country: "US" },
      { spend: 250, conversions: 31, country: "US" },
      { spend: 180, conversions: 19, country: "DE" },
    ];
    const scatterModel = buildChartRenderModel(scatterSpec, scatterRows);
    expect(scatterModel.kind).toBe("echarts");
    if (scatterModel.kind === "echarts") {
      const series = getSeriesArray(scatterModel.option as Record<string, unknown>);
      expect(series).toHaveLength(2);
      expect(series[0]).toMatchObject({ name: "US", type: "scatter" });
      expect(series[0].data).toEqual([
        [100, 12],
        [250, 31],
      ]);
    }
  });

  it("renders structured descriptors for kpi_card and table", () => {
    const kpiSpec: ChartSpec = {
      chart_type: "kpi_card",
      obj_id: "obj_kpi",
      title: "本周总营收",
      encodings: { y: ["total_revenue"] },
    };
    const kpiModel = buildChartRenderModel(kpiSpec, [{ total_revenue: 128450.5 }]);
    expect(kpiModel.kind).toBe("kpi_card");
    if (kpiModel.kind === "kpi_card") {
      expect(kpiModel.primary.column).toBe("total_revenue");
      expect(kpiModel.primary.rawValue).toBe(128450.5);
      expect(kpiModel.primary.formattedValue).toBe(formatMetricValue(128450.5));
      expect(kpiModel.rowCount).toBe(1);
    }

    const tableModel = buildChartRenderModel(kpiSpec, [{ total_revenue: 128450.5 }], "table");
    expect(tableModel.kind).toBe("table");
    if (tableModel.kind === "table") {
      expect(tableModel.columns).toEqual(["total_revenue"]);
      expect(tableModel.rows).toHaveLength(1);
    }
  });

  it("enforces anti-XSS richText tooltip mode and keeps untrusted text plain across all 10 ECharts types", () => {
    const xssTitle = '<script>alert("xss")</script>';
    const xssNote = '<img src=x onerror="alert(1)">';
    const echartsTypes: Exclude<ChartType, "table" | "kpi_card">[] = [
      "line",
      "bar",
      "stacked_bar",
      "stacked_area",
      "pie",
      "dual_axis",
      "funnel",
      "waterfall",
      "heatmap",
      "scatter",
    ];
    const rows: DataRow[] = [
      { x: "<svg onload=alert(1)>", s: "<b>S1</b>", y: 10, y2: 0.5 },
      { x: "normal", s: "S2", y: 20, y2: 0.7 },
    ];

    for (const type of echartsTypes) {
      const spec: ChartSpec = {
        chart_type: type,
        obj_id: "obj_xss",
        title: xssTitle,
        note: xssNote,
        encodings:
          type === "dual_axis"
            ? { x: "x", y: ["y"], y2: ["y2"] }
            : type === "heatmap" || type === "scatter"
              ? { x: "x", y: ["y"], series: "s" }
              : { x: "x", y: ["y"] },
      };

      const model = buildChartRenderModel(spec, rows, type);
      expect(model.kind).toBe("echarts");
      if (model.kind !== "echarts") continue;

      const tooltip = model.option.tooltip as { renderMode?: string; formatter?: unknown };
      expect(tooltip.renderMode).toBe("richText");
      expect(tooltip.formatter).toBeUndefined();
      expect(model.title).toBe(xssTitle);
    }
  });

  it("returns crisp plain-language Chinese tooltips for ineligible chart types", () => {
    const rateSpec: ChartSpec = {
      chart_type: "line",
      obj_id: "obj_ctr",
      title: "各渠道点击率 CTR",
      encodings: { x: "channel", y: ["ctr"] },
    };
    const eligible: ChartType[] = ["line", "bar", "table"];

    expect(explainIneligibleChart("line", rateSpec, eligible)).toBeNull();
    expect(explainIneligibleChart("table", rateSpec, eligible)).toBeNull();

    const pieReason = explainIneligibleChart("pie", rateSpec, eligible);
    expect(pieReason).toContain("比率");
    expect(pieReason).toContain("饼图");

    const stackedSpec: ChartSpec = {
      chart_type: "bar",
      obj_id: "obj_ctr_multi",
      title: "各渠道分国家 CTR",
      encodings: { x: "channel", y: ["ctr"], series: "country" },
    };
    const stackedReason = explainIneligibleChart("stacked_bar", stackedSpec, [
      "line",
      "bar",
      "heatmap",
      "table",
    ]);
    expect(stackedReason).toContain("非可加");

    const dualReason = explainIneligibleChart("dual_axis", rateSpec, eligible);
    expect(dualReason).toContain("双轴");

    const scatterReason = explainIneligibleChart("scatter", rateSpec, eligible);
    expect(scatterReason).toContain("连续数值");

    const kpiReason = explainIneligibleChart("kpi_card", rateSpec, eligible);
    expect(kpiReason).toContain("无横轴");
  });
});
