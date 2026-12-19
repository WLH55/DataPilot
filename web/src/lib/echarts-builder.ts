import type { EChartsOption, SeriesOption } from "echarts";
import type { ChartSpec, ChartType, DataRow } from "./types";

export const CHART_PALETTE = [
  "#0F766E",
  "#2563EB",
  "#D97706",
  "#E11D48",
  "#7C3AED",
  "#0891B2",
  "#65A30D",
  "#475569",
] as const;

const HEATMAP_PALETTE = ["#F0FDFA", "#99F6E4", "#2DD4BF", "#0F766E", "#115E59"] as const;
const TEXT_PRIMARY = "#0F172A";
const TEXT_SECONDARY = "#475569";
const TEXT_MUTED = "#64748B";
const BORDER_HAIRLINE = "#E2E8F0";
const MONO_FONT = '"JetBrains Mono", "SFMono-Regular", Consolas, "Liberation Mono", Menlo, monospace';

export interface ChartTypeMeta {
  type: ChartType;
  label: string;
  shortLabel: string;
  icon: string;
  category: "trend" | "comparison" | "composition" | "relationship" | "detail";
}

export const CHART_TYPE_META: Record<ChartType, ChartTypeMeta> = {
  line: {
    type: "line",
    label: "折线图",
    shortLabel: "折线",
    icon: "LineChart",
    category: "trend",
  },
  bar: {
    type: "bar",
    label: "柱状图",
    shortLabel: "柱状",
    icon: "BarChart3",
    category: "comparison",
  },
  stacked_bar: {
    type: "stacked_bar",
    label: "堆叠柱状图",
    shortLabel: "堆叠柱",
    icon: "Layers",
    category: "composition",
  },
  stacked_area: {
    type: "stacked_area",
    label: "堆叠面积图",
    shortLabel: "面积",
    icon: "AreaChart",
    category: "trend",
  },
  pie: {
    type: "pie",
    label: "饼图",
    shortLabel: "饼图",
    icon: "PieChart",
    category: "composition",
  },
  dual_axis: {
    type: "dual_axis",
    label: "双轴图",
    shortLabel: "双轴",
    icon: "TrendingUp",
    category: "comparison",
  },
  funnel: {
    type: "funnel",
    label: "漏斗图",
    shortLabel: "漏斗",
    icon: "Filter",
    category: "composition",
  },
  waterfall: {
    type: "waterfall",
    label: "瀑布图",
    shortLabel: "瀑布",
    icon: "SlidersHorizontal",
    category: "composition",
  },
  heatmap: {
    type: "heatmap",
    label: "热力图",
    shortLabel: "热力",
    icon: "Grid3X3",
    category: "relationship",
  },
  scatter: {
    type: "scatter",
    label: "散点图",
    shortLabel: "散点",
    icon: "ScatterChart",
    category: "relationship",
  },
  table: {
    type: "table",
    label: "数据表",
    shortLabel: "表格",
    icon: "Table2",
    category: "detail",
  },
  kpi_card: {
    type: "kpi_card",
    label: "指标卡",
    shortLabel: "指标卡",
    icon: "Hash",
    category: "detail",
  },
};

export interface KpiCardItem {
  label: string;
  column: string;
  rawValue: number | null;
  formattedValue: string;
}

export interface KpiCardView {
  kind: "kpi_card";
  title: string;
  note?: string | null;
  primary: KpiCardItem;
  items: KpiCardItem[];
  rowCount: number;
}

export interface TableView {
  kind: "table";
  title: string;
  note?: string | null;
  columns: string[];
  rows: DataRow[];
}

export interface EChartsView {
  kind: "echarts";
  chartType: Exclude<ChartType, "kpi_card" | "table">;
  title: string;
  note?: string | null;
  option: EChartsOption;
}

export type ChartRenderModel = EChartsView | KpiCardView | TableView;

export interface BuildChartOptions {
  showTitle?: boolean;
}

function toPlainText(value: unknown): string {
  if (value === null || value === undefined) {
    return "";
  }
  return String(value);
}

function toFiniteNumber(value: unknown): number | null {
  if (typeof value === "number") {
    return Number.isFinite(value) ? value : null;
  }
  if (typeof value === "string") {
    const cleaned = value.trim().replace(/,/g, "");
    if (!cleaned) {
      return null;
    }
    const parsed = Number(cleaned);
    return Number.isFinite(parsed) ? parsed : null;
  }
  return null;
}

export function formatMetricValue(value: number | null): string {
  if (value === null || !Number.isFinite(value)) {
    return "—";
  }
  const abs = Math.abs(value);
  if (Number.isInteger(value)) {
    return value.toLocaleString("zh-CN");
  }
  if (abs >= 100) {
    return value.toLocaleString("zh-CN", {
      minimumFractionDigits: 0,
      maximumFractionDigits: 2,
    });
  }
  return value.toLocaleString("zh-CN", {
    minimumFractionDigits: 0,
    maximumFractionDigits: 4,
  });
}

function formatCompactAxisNumber(value: number): string {
  if (!Number.isFinite(value)) {
    return "";
  }
  const abs = Math.abs(value);
  if (abs >= 1e8) {
    return `${Number((value / 1e8).toFixed(2))}亿`;
  }
  if (abs >= 1e4) {
    return `${Number((value / 1e4).toFixed(1))}万`;
  }
  if (Number.isInteger(value)) {
    return value.toLocaleString("zh-CN");
  }
  return Number(value.toFixed(2)).toLocaleString("zh-CN");
}

function uniqueOrderedStrings(values: readonly string[]): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  for (const v of values) {
    if (!seen.has(v)) {
      seen.add(v);
      out.push(v);
    }
  }
  return out;
}

function inferColumns(spec: ChartSpec, rows: readonly DataRow[]): string[] {
  const rowKeys: string[] = [];
  const seen = new Set<string>();
  for (const row of rows) {
    for (const key of Object.keys(row)) {
      if (!seen.has(key)) {
        seen.add(key);
        rowKeys.push(key);
      }
    }
  }
  if (rowKeys.length > 0) {
    return rowKeys;
  }
  const encCols = [
    spec.encodings.x,
    spec.encodings.series,
    ...spec.encodings.y,
    ...(spec.encodings.y2 ?? []),
  ].filter((col): col is string => Boolean(col));
  return uniqueOrderedStrings(encCols);
}

function buildBaseOption(
  spec: ChartSpec,
  showTitle: boolean,
  trigger: "axis" | "item",
): EChartsOption {
  return {
    backgroundColor: "#FFFFFF",
    animationDuration: 260,
    color: [...CHART_PALETTE],
    title: showTitle
      ? {
          text: toPlainText(spec.title),
          subtext: spec.note ? toPlainText(spec.note) : undefined,
          left: 12,
          top: 8,
          textStyle: {
            color: TEXT_PRIMARY,
            fontSize: 14,
            fontWeight: 600,
          },
          subtextStyle: {
            color: TEXT_MUTED,
            fontSize: 11,
          },
        }
      : undefined,
    tooltip: {
      trigger,
      renderMode: "richText",
      confine: true,
      backgroundColor: "#FFFFFF",
      borderColor: BORDER_HAIRLINE,
      borderWidth: 1,
      textStyle: {
        color: TEXT_PRIMARY,
        fontSize: 12,
      },
    },
  };
}

function buildCategorySeriesData(
  spec: ChartSpec,
  rows: readonly DataRow[],
): {
  categories: string[];
  seriesList: { name: string; values: (number | null)[] }[];
} {
  const xKey = spec.encodings.x ?? "";
  const seriesKey = spec.encodings.series ?? null;
  const yKeys = spec.encodings.y;

  if (seriesKey && yKeys.length >= 1) {
    const metricKey = yKeys[0];
    const categories = uniqueOrderedStrings(rows.map((r) => toPlainText(r[xKey])));
    const seriesNames = uniqueOrderedStrings(rows.map((r) => toPlainText(r[seriesKey])));
    const lookup = new Map<string, Map<string, number | null>>();
    for (const row of rows) {
      const xVal = toPlainText(row[xKey]);
      const sVal = toPlainText(row[seriesKey]);
      let xBucket = lookup.get(sVal);
      if (!xBucket) {
        xBucket = new Map<string, number | null>();
        lookup.set(sVal, xBucket);
      }
      xBucket.set(xVal, toFiniteNumber(row[metricKey]));
    }
    const seriesList = seriesNames.map((name) => {
      const bucket = lookup.get(name);
      return {
        name,
        values: categories.map((cat) => bucket?.get(cat) ?? null),
      };
    });
    return { categories, seriesList };
  }

  const categories = rows.map((r, idx) => (xKey ? toPlainText(r[xKey]) : String(idx + 1)));
  const seriesList = yKeys.map((yKey) => ({
    name: toPlainText(yKey),
    values: rows.map((r) => toFiniteNumber(r[yKey])),
  }));
  return { categories, seriesList };
}

function buildCartesianOption(
  chartType: "line" | "bar" | "stacked_bar" | "stacked_area",
  spec: ChartSpec,
  rows: readonly DataRow[],
  showTitle: boolean,
): EChartsOption {
  const { categories, seriesList } = buildCategorySeriesData(spec, rows);
  const showLegend = seriesList.length > 1;
  const topPadding = showTitle ? (spec.note ? 62 : 48) : 20;
  const bottomPadding = showLegend ? 46 : 24;

  const isLine = chartType === "line" || chartType === "stacked_area";
  const isStacked = chartType === "stacked_bar" || chartType === "stacked_area";

  const series: SeriesOption[] = seriesList.map((entry) =>
    isLine
      ? {
          name: entry.name,
          type: "line",
          data: entry.values,
          stack: isStacked ? "total" : undefined,
          areaStyle: chartType === "stacked_area" ? { opacity: 0.26 } : undefined,
          smooth: false,
          symbol: "circle",
          symbolSize: 5,
          lineStyle: { width: 2 },
          emphasis: { focus: "series" },
        }
      : {
          name: entry.name,
          type: "bar",
          data: entry.values,
          stack: isStacked ? "total" : undefined,
          barMaxWidth: 36,
          itemStyle: isStacked ? undefined : { borderRadius: [4, 4, 0, 0] },
          emphasis: { focus: "series" },
        },
  );

  return {
    ...buildBaseOption(spec, showTitle, "axis"),
    tooltip: {
      trigger: "axis",
      renderMode: "richText",
      confine: true,
      axisPointer: { type: isLine ? "line" : "shadow" },
      backgroundColor: "#FFFFFF",
      borderColor: BORDER_HAIRLINE,
      borderWidth: 1,
      textStyle: { color: TEXT_PRIMARY, fontSize: 12 },
    },
    legend: showLegend
      ? {
          bottom: 6,
          type: "scroll",
          textStyle: { color: TEXT_SECONDARY, fontSize: 12 },
        }
      : undefined,
    grid: {
      top: topPadding,
      left: 16,
      right: 20,
      bottom: bottomPadding,
      containLabel: true,
    },
    xAxis: {
      type: "category",
      data: categories,
      boundaryGap: !isLine,
      axisLine: { lineStyle: { color: BORDER_HAIRLINE } },
      axisTick: { show: false },
      axisLabel: { color: TEXT_MUTED, fontSize: 11 },
    },
    yAxis: {
      type: "value",
      axisLine: { show: false },
      axisTick: { show: false },
      splitLine: { lineStyle: { color: BORDER_HAIRLINE, type: "dashed" } },
      axisLabel: {
        color: TEXT_MUTED,
        fontSize: 11,
        fontFamily: MONO_FONT,
        formatter: (val: number) => formatCompactAxisNumber(val),
      },
    },
    series,
  };
}

function buildPieOption(
  spec: ChartSpec,
  rows: readonly DataRow[],
  showTitle: boolean,
): EChartsOption {
  const xKey = spec.encodings.x ?? "";
  const yKey = spec.encodings.y[0] ?? "";
  const data = rows.map((row, idx) => ({
    name: xKey ? toPlainText(row[xKey]) : `项目 ${idx + 1}`,
    value: toFiniteNumber(row[yKey]) ?? 0,
  }));

  return {
    ...buildBaseOption(spec, showTitle, "item"),
    legend: {
      bottom: 6,
      type: "scroll",
      textStyle: { color: TEXT_SECONDARY, fontSize: 12 },
    },
    series: [
      {
        name: toPlainText(yKey || spec.title),
        type: "pie",
        radius: ["42%", "70%"],
        center: ["50%", showTitle ? "52%" : "47%"],
        avoidLabelOverlap: true,
        itemStyle: {
          borderColor: "#FFFFFF",
          borderWidth: 2,
          borderRadius: 4,
        },
        label: {
          color: TEXT_SECONDARY,
          fontSize: 11,
          formatter: "{b}: {d}%",
        },
        data,
      },
    ],
  };
}

function buildDualAxisOption(
  spec: ChartSpec,
  rows: readonly DataRow[],
  showTitle: boolean,
): EChartsOption {
  const xKey = spec.encodings.x ?? "";
  const categories = rows.map((r, idx) => (xKey ? toPlainText(r[xKey]) : String(idx + 1)));
  const primaryY = spec.encodings.y;
  const secondaryY =
    spec.encodings.y2 && spec.encodings.y2.length > 0
      ? spec.encodings.y2
      : primaryY.length > 1
        ? primaryY.slice(1)
        : [];
  const leftKeys =
    spec.encodings.y2 && spec.encodings.y2.length > 0
      ? primaryY
      : primaryY.length > 0
        ? [primaryY[0]]
        : [];

  const series: SeriesOption[] = [
    ...leftKeys.map(
      (col): SeriesOption => ({
        name: toPlainText(col),
        type: "bar",
        yAxisIndex: 0,
        barMaxWidth: 28,
        itemStyle: { borderRadius: [4, 4, 0, 0] },
        data: rows.map((r) => toFiniteNumber(r[col])),
      }),
    ),
    ...secondaryY.map(
      (col): SeriesOption => ({
        name: toPlainText(col),
        type: "line",
        yAxisIndex: 1,
        symbol: "circle",
        symbolSize: 6,
        lineStyle: { width: 2.2 },
        data: rows.map((r) => toFiniteNumber(r[col])),
      }),
    ),
  ];

  const topPadding = showTitle ? (spec.note ? 62 : 48) : 24;
  return {
    ...buildBaseOption(spec, showTitle, "axis"),
    tooltip: {
      trigger: "axis",
      renderMode: "richText",
      confine: true,
      axisPointer: { type: "cross" },
      backgroundColor: "#FFFFFF",
      borderColor: BORDER_HAIRLINE,
      borderWidth: 1,
      textStyle: { color: TEXT_PRIMARY, fontSize: 12 },
    },
    legend: {
      bottom: 6,
      type: "scroll",
      textStyle: { color: TEXT_SECONDARY, fontSize: 12 },
    },
    grid: {
      top: topPadding,
      left: 16,
      right: 16,
      bottom: 46,
      containLabel: true,
    },
    xAxis: {
      type: "category",
      data: categories,
      axisLine: { lineStyle: { color: BORDER_HAIRLINE } },
      axisTick: { show: false },
      axisLabel: { color: TEXT_MUTED, fontSize: 11 },
    },
    yAxis: [
      {
        type: "value",
        name: toPlainText(leftKeys[0] ?? ""),
        nameTextStyle: { color: TEXT_MUTED, fontSize: 11 },
        splitLine: { lineStyle: { color: BORDER_HAIRLINE, type: "dashed" } },
        axisLabel: {
          color: TEXT_MUTED,
          fontSize: 11,
          fontFamily: MONO_FONT,
          formatter: (val: number) => formatCompactAxisNumber(val),
        },
      },
      {
        type: "value",
        name: toPlainText(secondaryY[0] ?? ""),
        nameTextStyle: { color: TEXT_MUTED, fontSize: 11 },
        splitLine: { show: false },
        axisLabel: {
          color: TEXT_MUTED,
          fontSize: 11,
          fontFamily: MONO_FONT,
          formatter: (val: number) => formatCompactAxisNumber(val),
        },
      },
    ],
    series,
  };
}

function buildFunnelOption(
  spec: ChartSpec,
  rows: readonly DataRow[],
  showTitle: boolean,
): EChartsOption {
  const xKey = spec.encodings.x ?? "";
  const yKey = spec.encodings.y[0] ?? "";
  const data = rows.map((row, idx) => ({
    name: xKey ? toPlainText(row[xKey]) : `步骤 ${idx + 1}`,
    value: toFiniteNumber(row[yKey]) ?? 0,
  }));

  return {
    ...buildBaseOption(spec, showTitle, "item"),
    legend: {
      bottom: 6,
      type: "scroll",
      textStyle: { color: TEXT_SECONDARY, fontSize: 12 },
    },
    series: [
      {
        name: toPlainText(yKey || spec.title),
        type: "funnel",
        left: "12%",
        right: "12%",
        top: showTitle ? 56 : 20,
        bottom: 48,
        minSize: "14%",
        maxSize: "100%",
        sort: "none",
        gap: 3,
        itemStyle: {
          borderColor: "#FFFFFF",
          borderWidth: 1.5,
        },
        label: {
          show: true,
          position: "inside",
          color: "#FFFFFF",
          fontSize: 12,
          formatter: "{b}: {c}",
        },
        data,
      },
    ],
  };
}

function buildWaterfallOption(
  spec: ChartSpec,
  rows: readonly DataRow[],
  showTitle: boolean,
): EChartsOption {
  const xKey = spec.encodings.x ?? "";
  const yKey = spec.encodings.y[0] ?? "";
  const categories = rows.map((row, idx) => (xKey ? toPlainText(row[xKey]) : `项 ${idx + 1}`));
  const baseValues: (number | null)[] = [];
  const positiveValues: (number | null)[] = [];
  const negativeValues: (number | null)[] = [];

  let running = 0;
  for (const row of rows) {
    const delta = toFiniteNumber(row[yKey]) ?? 0;
    if (delta >= 0) {
      baseValues.push(running);
      positiveValues.push(delta);
      negativeValues.push(null);
    } else {
      const next = running + delta;
      if (next >= 0) {
        baseValues.push(next);
        positiveValues.push(null);
        negativeValues.push(Math.abs(delta));
      } else {
        baseValues.push(running < 0 ? running : 0);
        positiveValues.push(null);
        negativeValues.push(delta);
      }
    }
    running += delta;
  }

  const topPadding = showTitle ? (spec.note ? 62 : 48) : 20;
  return {
    ...buildBaseOption(spec, showTitle, "axis"),
    tooltip: {
      trigger: "axis",
      renderMode: "richText",
      confine: true,
      axisPointer: { type: "shadow" },
      backgroundColor: "#FFFFFF",
      borderColor: BORDER_HAIRLINE,
      borderWidth: 1,
      textStyle: { color: TEXT_PRIMARY, fontSize: 12 },
    },
    legend: {
      bottom: 6,
      data: ["正向增幅", "负向扣减"],
      textStyle: { color: TEXT_SECONDARY, fontSize: 12 },
    },
    grid: {
      top: topPadding,
      left: 16,
      right: 20,
      bottom: 46,
      containLabel: true,
    },
    xAxis: {
      type: "category",
      data: categories,
      axisLine: { lineStyle: { color: BORDER_HAIRLINE } },
      axisTick: { show: false },
      axisLabel: { color: TEXT_MUTED, fontSize: 11 },
    },
    yAxis: {
      type: "value",
      splitLine: { lineStyle: { color: BORDER_HAIRLINE, type: "dashed" } },
      axisLabel: {
        color: TEXT_MUTED,
        fontSize: 11,
        fontFamily: MONO_FONT,
        formatter: (val: number) => formatCompactAxisNumber(val),
      },
    },
    series: [
      {
        name: "基准偏移",
        type: "bar",
        stack: "waterfall",
        silent: true,
        tooltip: { show: false },
        itemStyle: { borderColor: "transparent", color: "transparent" },
        emphasis: { itemStyle: { borderColor: "transparent", color: "transparent" } },
        data: baseValues,
      },
      {
        name: "正向增幅",
        type: "bar",
        stack: "waterfall",
        barMaxWidth: 36,
        itemStyle: { color: CHART_PALETTE[0], borderRadius: [3, 3, 0, 0] },
        data: positiveValues,
      },
      {
        name: "负向扣减",
        type: "bar",
        stack: "waterfall",
        barMaxWidth: 36,
        itemStyle: { color: CHART_PALETTE[3], borderRadius: [0, 0, 3, 3] },
        data: negativeValues,
      },
    ],
  };
}

function buildHeatmapOption(
  spec: ChartSpec,
  rows: readonly DataRow[],
  showTitle: boolean,
): EChartsOption {
  const xKey = spec.encodings.x ?? "";
  const yDimKey = spec.encodings.series ?? "";
  const valKey = spec.encodings.y[0] ?? "";

  const xCats = uniqueOrderedStrings(rows.map((r) => toPlainText(r[xKey])));
  const yCats = uniqueOrderedStrings(rows.map((r) => toPlainText(r[yDimKey])));
  const xIndex = new Map(xCats.map((v, i) => [v, i]));
  const yIndex = new Map(yCats.map((v, i) => [v, i]));

  const points: [number, number, number][] = [];
  let minVal = Number.POSITIVE_INFINITY;
  let maxVal = Number.NEGATIVE_INFINITY;

  for (const row of rows) {
    const xi = xIndex.get(toPlainText(row[xKey]));
    const yi = yIndex.get(toPlainText(row[yDimKey]));
    const val = toFiniteNumber(row[valKey]);
    if (xi !== undefined && yi !== undefined && val !== null) {
      points.push([xi, yi, val]);
      if (val < minVal) minVal = val;
      if (val > maxVal) maxVal = val;
    }
  }

  if (!Number.isFinite(minVal) || !Number.isFinite(maxVal)) {
    minVal = 0;
    maxVal = 1;
  } else if (minVal === maxVal) {
    maxVal = minVal + 1;
  }

  const topPadding = showTitle ? (spec.note ? 62 : 48) : 20;
  return {
    ...buildBaseOption(spec, showTitle, "item"),
    grid: {
      top: topPadding,
      left: 16,
      right: 20,
      bottom: 56,
      containLabel: true,
    },
    xAxis: {
      type: "category",
      data: xCats,
      splitArea: { show: true },
      axisLine: { lineStyle: { color: BORDER_HAIRLINE } },
      axisLabel: { color: TEXT_MUTED, fontSize: 11 },
    },
    yAxis: {
      type: "category",
      data: yCats,
      splitArea: { show: true },
      axisLine: { lineStyle: { color: BORDER_HAIRLINE } },
      axisLabel: { color: TEXT_MUTED, fontSize: 11 },
    },
    visualMap: {
      min: minVal,
      max: maxVal,
      calculable: false,
      orient: "horizontal",
      left: "center",
      bottom: 6,
      inRange: { color: [...HEATMAP_PALETTE] },
      textStyle: { color: TEXT_MUTED, fontSize: 11 },
    },
    series: [
      {
        name: toPlainText(valKey || spec.title),
        type: "heatmap",
        data: points,
        label: {
          show: points.length <= 64,
          color: TEXT_PRIMARY,
          fontSize: 11,
          fontFamily: MONO_FONT,
        },
        emphasis: {
          itemStyle: {
            borderColor: TEXT_PRIMARY,
            borderWidth: 1,
          },
        },
      },
    ],
  };
}

function buildScatterOption(
  spec: ChartSpec,
  rows: readonly DataRow[],
  showTitle: boolean,
): EChartsOption {
  const xKey = spec.encodings.x ?? "";
  const yKey = spec.encodings.y[0] ?? "";
  const seriesKey = spec.encodings.series ?? null;

  const series: SeriesOption[] = [];
  if (seriesKey) {
    const groups = new Map<string, [number, number][]>();
    for (const row of rows) {
      const xVal = toFiniteNumber(row[xKey]);
      const yVal = toFiniteNumber(row[yKey]);
      if (xVal === null || yVal === null) continue;
      const key = toPlainText(row[seriesKey]);
      let bucket = groups.get(key);
      if (!bucket) {
        bucket = [];
        groups.set(key, bucket);
      }
      bucket.push([xVal, yVal]);
    }
    for (const [name, pts] of groups.entries()) {
      series.push({
        name,
        type: "scatter",
        symbolSize: 10,
        data: pts,
        emphasis: { focus: "series" },
      });
    }
  } else {
    const pts: [number, number][] = [];
    for (const row of rows) {
      const xVal = toFiniteNumber(row[xKey]);
      const yVal = toFiniteNumber(row[yKey]);
      if (xVal !== null && yVal !== null) {
        pts.push([xVal, yVal]);
      }
    }
    series.push({
      name: toPlainText(yKey || spec.title),
      type: "scatter",
      symbolSize: 10,
      data: pts,
    });
  }

  const showLegend = series.length > 1;
  const topPadding = showTitle ? (spec.note ? 62 : 48) : 20;
  return {
    ...buildBaseOption(spec, showTitle, "item"),
    legend: showLegend
      ? {
          bottom: 6,
          type: "scroll",
          textStyle: { color: TEXT_SECONDARY, fontSize: 12 },
        }
      : undefined,
    grid: {
      top: topPadding,
      left: 16,
      right: 24,
      bottom: showLegend ? 48 : 30,
      containLabel: true,
    },
    xAxis: {
      type: "value",
      name: toPlainText(xKey),
      nameLocation: "middle",
      nameGap: 24,
      nameTextStyle: { color: TEXT_MUTED, fontSize: 11 },
      splitLine: { lineStyle: { color: BORDER_HAIRLINE, type: "dashed" } },
      axisLabel: {
        color: TEXT_MUTED,
        fontSize: 11,
        fontFamily: MONO_FONT,
        formatter: (val: number) => formatCompactAxisNumber(val),
      },
    },
    yAxis: {
      type: "value",
      name: toPlainText(yKey),
      nameTextStyle: { color: TEXT_MUTED, fontSize: 11 },
      splitLine: { lineStyle: { color: BORDER_HAIRLINE, type: "dashed" } },
      axisLabel: {
        color: TEXT_MUTED,
        fontSize: 11,
        fontFamily: MONO_FONT,
        formatter: (val: number) => formatCompactAxisNumber(val),
      },
    },
    series,
  };
}

function buildKpiCardView(spec: ChartSpec, rows: readonly DataRow[]): KpiCardView {
  const firstRow = rows[0] ?? {};
  const metricCols =
    spec.encodings.y.length > 0
      ? spec.encodings.y
      : inferColumns(spec, rows).filter((col) => toFiniteNumber(firstRow[col]) !== null);
  const columns = metricCols.length > 0 ? metricCols : inferColumns(spec, rows).slice(0, 1);

  const items: KpiCardItem[] = columns.map((col) => {
    const rawValue = toFiniteNumber(firstRow[col]);
    return {
      label: toPlainText(col),
      column: col,
      rawValue,
      formattedValue: formatMetricValue(rawValue),
    };
  });

  const primary: KpiCardItem = items[0] ?? {
    label: toPlainText(spec.title),
    column: "",
    rawValue: null,
    formattedValue: "—",
  };

  return {
    kind: "kpi_card",
    title: toPlainText(spec.title),
    note: spec.note ?? null,
    primary,
    items,
    rowCount: rows.length,
  };
}

function buildTableView(spec: ChartSpec, rows: readonly DataRow[]): TableView {
  return {
    kind: "table",
    title: toPlainText(spec.title),
    note: spec.note ?? null,
    columns: inferColumns(spec, rows),
    rows: [...rows],
  };
}

/**
 * Pure-data anti-XSS chart render model builder supporting all 12 ChartTypes.
 * Supports 0ms local chart switching via `overrideType`.
 */
export function buildChartRenderModel(
  spec: ChartSpec,
  rows: readonly DataRow[],
  overrideType?: ChartType,
  options: BuildChartOptions = {},
): ChartRenderModel {
  const targetType = overrideType ?? spec.chart_type;
  const showTitle = options.showTitle ?? true;

  if (targetType === "kpi_card") {
    return buildKpiCardView(spec, rows);
  }
  if (targetType === "table") {
    return buildTableView(spec, rows);
  }

  let option: EChartsOption;
  switch (targetType) {
    case "line":
    case "bar":
    case "stacked_bar":
    case "stacked_area":
      option = buildCartesianOption(targetType, spec, rows, showTitle);
      break;
    case "pie":
      option = buildPieOption(spec, rows, showTitle);
      break;
    case "dual_axis":
      option = buildDualAxisOption(spec, rows, showTitle);
      break;
    case "funnel":
      option = buildFunnelOption(spec, rows, showTitle);
      break;
    case "waterfall":
      option = buildWaterfallOption(spec, rows, showTitle);
      break;
    case "heatmap":
      option = buildHeatmapOption(spec, rows, showTitle);
      break;
    case "scatter":
      option = buildScatterOption(spec, rows, showTitle);
      break;
  }

  return {
    kind: "echarts",
    chartType: targetType,
    title: toPlainText(spec.title),
    note: spec.note ?? null,
    option,
  };
}

/**
 * Returns a concise plain-language Chinese explanation for why `targetType` is disabled,
 * or `null` when `targetType` is eligible.
 */
export function explainIneligibleChart(
  targetType: ChartType,
  spec: ChartSpec,
  eligibleTypes: readonly ChartType[],
): string | null {
  if (eligibleTypes.includes(targetType)) {
    return null;
  }

  const enc = spec.encodings;
  const hasX = Boolean(enc.x);
  const hasSeries = Boolean(enc.series);
  const yCount = enc.y.length;
  const hasY2 = Boolean(enc.y2 && enc.y2.length > 0);
  const hasStackDim = yCount > 1 || hasSeries;

  switch (targetType) {
    case "kpi_card":
      return "指标卡仅适用于无横轴维度的单指标汇总结果";
    case "line":
    case "bar":
      if (hasY2) {
        return "当前图表包含主次双纵轴指标，不能直接切换为单轴折线图或柱状图";
      }
      if (!hasX) {
        return "缺少横轴时间或分类维度，无法绘制趋势或对比图";
      }
      return "当前横轴为连续数值维度，更适合使用散点图或数据表查看";
    case "stacked_bar":
      if (hasY2) {
        return "包含左右双轴指标，不支持堆叠柱状图展示";
      }
      if (!hasStackDim) {
        return "堆叠柱状图需要多个指标或分组系列维度才能拆解构成";
      }
      if (eligibleTypes.includes("bar")) {
        return "当前指标属于不可直接相加的比率/非可加指标，堆叠累加会导致口径失真";
      }
      return "当前数据结构不支持堆叠柱状图展示";
    case "stacked_area":
      if (hasY2) {
        return "包含左右双轴指标，不支持堆叠面积图展示";
      }
      if (!hasStackDim) {
        return "堆叠面积图需要时间横轴及多个指标或分组系列维度";
      }
      if (eligibleTypes.includes("stacked_bar")) {
        return "堆叠面积图仅适用于时间趋势横轴，当前横轴为非时间分类维度";
      }
      if (eligibleTypes.includes("line")) {
        return "当前指标属于不可直接相加的比率/非可加指标，或横轴非时间维度，不能进行面积堆叠";
      }
      return "当前数据结构不支持堆叠面积图展示";
    case "pie":
      if (hasSeries || yCount !== 1 || hasY2) {
        return "饼图仅适用于单一分类维度与单个完全可加指标的占比展示";
      }
      if (eligibleTypes.includes("bar") && !eligibleTypes.includes("funnel")) {
        return "当前指标属于不可加比率/均值指标，各分类之和不构成 100% 整体，禁止使用饼图";
      }
      if (eligibleTypes.includes("bar")) {
        return "饼图仅适用于分类维度的完全可加指标（如金额、次数），不适用于时间趋势或半可加指标";
      }
      return "当前数据结构不支持饼图占比展示";
    case "waterfall":
      if (hasSeries || yCount !== 1 || hasY2) {
        return "瀑布图仅适用于单一分类维度与单个完全可加指标的增减拆解";
      }
      if (eligibleTypes.includes("bar")) {
        return "瀑布图要求指标可累加且横轴为分类维度，比率/非可加或时间趋势指标不支持瀑布拆解";
      }
      return "当前数据结构不支持瀑布图展示";
    case "funnel":
      if (hasSeries || yCount !== 1 || hasY2) {
        return "漏斗图仅适用于单步骤分类维度与单指标的转化递减展示";
      }
      if (eligibleTypes.includes("bar")) {
        return "当前指标属于非可加比率指标或横轴非分类步骤维度，不适用漏斗图";
      }
      return "当前数据结构不支持漏斗图展示";
    case "dual_axis":
      if (!hasY2) {
        return "双轴图需要同时配置主纵轴与次纵轴（不同量纲）指标";
      }
      return "当前数据结构不支持双轴图展示";
    case "heatmap":
      if (!hasX || !hasSeries) {
        return "热力图需要横轴与分组纵轴两个维度来构成二维矩阵";
      }
      if (yCount !== 1 || hasY2) {
        return "热力图仅支持单一数值指标映射颜色深浅";
      }
      return "当前数据结构不支持热力图展示";
    case "scatter":
      if (!hasX || yCount !== 1 || hasY2) {
        return "散点图需要横轴与纵轴均为单一数值指标来观察相关性";
      }
      return "散点图要求横轴为连续数值维度，当前横轴为时间或分类维度";
    case "table":
      return "当前数据集暂不支持数据表展示";
  }
}
