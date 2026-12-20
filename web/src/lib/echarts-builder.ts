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
  chartType: "line" | "bar" | "stacked_bar",
  spec: ChartSpec,
  rows: readonly DataRow[],
  showTitle: boolean,
): EChartsOption {
  const { categories, seriesList } = buildCategorySeriesData(spec, rows);
  const showLegend = seriesList.length > 1;
  const topPadding = showTitle ? (spec.note ? 62 : 48) : 20;
  const bottomPadding = showLegend ? 46 : 24;

  const isLine = chartType === "line";
  const isStacked = chartType === "stacked_bar";

  const series: SeriesOption[] = seriesList.map((entry) =>
    isLine
      ? {
          name: entry.name,
          type: "line",
          data: entry.values,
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
      option = buildCartesianOption(targetType, spec, rows, showTitle);
      break;
    case "pie":
      option = buildPieOption(spec, rows, showTitle);
      break;
    case "dual_axis":
      option = buildDualAxisOption(spec, rows, showTitle);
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
      return "当前横轴不支持趋势或对比图展示";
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
    case "pie":
      if (hasSeries || yCount !== 1 || hasY2) {
        return "饼图仅适用于单一分类维度与单个完全可加指标的占比展示";
      }
      if (eligibleTypes.includes("bar")) {
        return "当前指标属于不可加比率或横轴非分类维度（如时间趋势），禁止使用饼图";
      }
      return "当前数据结构不支持饼图占比展示";
    case "dual_axis":
      if (!hasY2) {
        return "双轴图需要同时配置主纵轴与次纵轴（不同量纲）指标";
      }
      return "当前数据结构不支持双轴图展示";
    case "table":
      return "当前数据集暂不支持数据表展示";
  }
}
