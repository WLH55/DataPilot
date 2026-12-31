/**
 * Pure-data ChartSpec -> EChartsCoreOption compiler.
 * Strictly pure-data compilation without dynamic script execution or raw HTML injection.
 */

import type { EChartsCoreOption } from "echarts/core";
import { inferEncodingsForChartType } from "./chartEligibility";
import { formatCompactAxisValue, formatHeaderLabel, formatValue } from "./format";
import type { ChartSpec, ColumnDisplayMeta } from "./types";

const CHART_PALETTE = [
  "#4f46e5",
  "#0ea5e9",
  "#10b981",
  "#f59e0b",
  "#f43f5e",
  "#8b5cf6",
  "#06b6d4",
  "#ec4899",
];

const PIE_TOP_N_AGGREGATE = 10;
const PIE_MAX_DIRECT_SLICES = 12;

function toFiniteNumber(val: unknown): number | null {
  if (typeof val === "number" && Number.isFinite(val)) {
    return val;
  }
  if (typeof val === "string" && val.trim() !== "") {
    const parsed = Number(val);
    if (Number.isFinite(parsed)) return parsed;
  }
  return null;
}

function escapeHtml(raw: string): string {
  return raw
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function sortAndSliceRows(
  rows: Array<Record<string, unknown>>,
  spec: ChartSpec,
): Array<Record<string, unknown>> {
  const copy = [...rows];
  if (spec.sort_by?.field) {
    const { field, direction } = spec.sort_by;
    const factor = direction === "desc" ? -1 : 1;
    copy.sort((a, b) => {
      const va = a[field];
      const vb = b[field];
      if (va === null || va === undefined) return 1;
      if (vb === null || vb === undefined) return -1;
      const na = toFiniteNumber(va);
      const nb = toFiniteNumber(vb);
      if (na !== null && nb !== null) {
        return (na - nb) * factor;
      }
      return String(va).localeCompare(String(vb), "zh-CN") * factor;
    });
  }
  if (spec.top_n && spec.top_n > 0 && spec.chart_type !== "pie" && spec.chart_type !== "donut") {
    return copy.slice(0, spec.top_n);
  }
  return copy;
}

function resolveDisplayLabel(
  raw: unknown,
  col: ColumnDisplayMeta | undefined,
  valueLabels?: Record<string, Record<string, string>>,
): string {
  const labels = col ? valueLabels?.[col.key] : undefined;
  return formatValue(raw, col?.unit, labels);
}

export function compileChartOption(
  spec: ChartSpec,
  rows: Array<Record<string, unknown>>,
  columns: ColumnDisplayMeta[],
  valueLabels?: Record<string, Record<string, string>>,
): EChartsCoreOption {
  const colMap = new Map(columns.map((c) => [c.key, c]));
  const enc = inferEncodingsForChartType(columns, spec.chart_type, spec.encodings);
  const processedRows = sortAndSliceRows(rows, spec);

  const baseOption: EChartsCoreOption = {
    color: CHART_PALETTE,
    animationDuration: 320,
    textStyle: {
      fontFamily:
        '-apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif',
      color: "#334155",
    },
  };

  if (spec.chart_type === "pie" || spec.chart_type === "donut") {
    const xKey = enc.x ?? columns[0]?.key ?? "";
    const yKey = enc.y[0] ?? "";
    const xCol = colMap.get(xKey);
    const yCol = colMap.get(yKey);

    let items = processedRows.map((row) => ({
      name: resolveDisplayLabel(row[xKey], xCol, valueLabels),
      value: toFiniteNumber(row[yKey]) ?? 0,
    }));

    // Merge ranks 11+ into "其他" ONLY when > 12 rows and target measure is strictly additive.
    if (items.length > PIE_MAX_DIRECT_SLICES && yCol?.additivity === "additive") {
      items = [...items].sort((a, b) => b.value - a.value);
      const top = items.slice(0, PIE_TOP_N_AGGREGATE);
      const otherSum = items
        .slice(PIE_TOP_N_AGGREGATE)
        .reduce((acc, item) => acc + item.value, 0);
      items = [...top, { name: "其他", value: otherSum }];
    } else if (spec.top_n && spec.top_n > 0) {
      items = items.slice(0, spec.top_n);
    }

    const isDonut = spec.chart_type === "donut";
    return {
      ...baseOption,
      tooltip: {
        trigger: "item",
        confine: true,
        backgroundColor: "rgba(15, 23, 42, 0.94)",
        borderColor: "#334155",
        textStyle: { color: "#f8fafc", fontSize: 12 },
        valueFormatter: (v: unknown) => formatValue(v, yCol?.unit),
      },
      legend: {
        type: "scroll",
        bottom: 0,
        textStyle: { fontSize: 12, color: "#475569" },
      },
      series: [
        {
          name: yCol ? formatHeaderLabel(yCol.display_name, yCol.unit) : yKey,
          type: "pie",
          radius: isDonut ? ["44%", "70%"] : "66%",
          center: ["50%", "45%"],
          avoidLabelOverlap: true,
          itemStyle: {
            borderRadius: 6,
            borderColor: "#ffffff",
            borderWidth: 2,
          },
          label: {
            show: items.length <= 8,
            formatter: "{b}: {d}%",
            fontSize: 11,
            color: "#334155",
          },
          data: items,
        },
      ],
    };
  }

  if (spec.chart_type === "scatter") {
    const xKey = enc.x ?? enc.y[0] ?? "";
    const yKey = enc.x ? (enc.y[0] ?? "") : (enc.y[1] ?? "");
    const seriesKey = enc.series ?? null;
    const xCol = colMap.get(xKey);
    const yCol = colMap.get(yKey);
    const seriesCol = seriesKey ? colMap.get(seriesKey) : undefined;

    const groups = new Map<string, Array<[number, number]>>();
    const defaultSeriesName =
      yCol && xCol
        ? `${yCol.display_name} vs ${xCol.display_name}`
        : yCol?.display_name ?? "散点分布";

    for (const row of processedRows) {
      const xv = toFiniteNumber(row[xKey]);
      const yv = toFiniteNumber(row[yKey]);
      if (xv === null || yv === null) continue;
      const gName = seriesKey
        ? resolveDisplayLabel(row[seriesKey], seriesCol, valueLabels)
        : defaultSeriesName;
      const bucket = groups.get(gName) ?? [];
      bucket.push([xv, yv]);
      groups.set(gName, bucket);
    }

    const scatterSeries = Array.from(groups.entries()).map(([name, data]) => ({
      name,
      type: "scatter" as const,
      symbolSize: 10,
      emphasis: { focus: "series" as const },
      data,
    }));

    return {
      ...baseOption,
      grid: { top: 44, right: 28, bottom: 52, left: 64, containLabel: true },
      tooltip: {
        trigger: "item",
        confine: true,
        backgroundColor: "rgba(15, 23, 42, 0.94)",
        borderColor: "#334155",
        textStyle: { color: "#f8fafc", fontSize: 12 },
        formatter: (params: unknown) => {
          const p = params as { seriesName?: string; value?: unknown[] };
          const coords = Array.isArray(p.value) ? p.value : [];
          const xTitle = escapeHtml(xCol?.display_name ?? xKey);
          const yTitle = escapeHtml(yCol?.display_name ?? yKey);
          const xText = escapeHtml(formatValue(coords[0], xCol?.unit));
          const yText = escapeHtml(formatValue(coords[1], yCol?.unit));
          const head = p.seriesName ? `<div style="font-weight:600;margin-bottom:4px">${escapeHtml(p.seriesName)}</div>` : "";
          return `${head}<div>${xTitle}: ${xText}</div><div>${yTitle}: ${yText}</div>`;
        },
      },
      legend: {
        show: scatterSeries.length > 1,
        top: 6,
        type: "scroll",
        textStyle: { fontSize: 12, color: "#475569" },
      },
      xAxis: {
        type: "value",
        name: xCol ? formatHeaderLabel(xCol.display_name, xCol.unit) : xKey,
        nameLocation: "middle",
        nameGap: 28,
        axisLabel: {
          color: "#64748b",
          fontSize: 11,
          formatter: (v: number) => formatCompactAxisValue(v, xCol?.unit),
        },
        splitLine: { lineStyle: { color: "#e2e8f0", type: "dashed" } },
      },
      yAxis: {
        type: "value",
        name: yCol ? formatHeaderLabel(yCol.display_name, yCol.unit) : yKey,
        axisLabel: {
          color: "#64748b",
          fontSize: 11,
          formatter: (v: number) => formatCompactAxisValue(v, yCol?.unit),
        },
        splitLine: { lineStyle: { color: "#e2e8f0", type: "dashed" } },
      },
      series: scatterSeries,
    };
  }

  if (spec.chart_type === "dual_axis") {
    const xKey = enc.x ?? columns[0]?.key ?? "";
    const xCol = colMap.get(xKey);
    const leftKeys = enc.y.length > 0 ? enc.y : [];
    const rightKeys = enc.y2 && enc.y2.length > 0 ? enc.y2 : leftKeys.slice(1);
    const primaryLeftKeys = enc.y2 && enc.y2.length > 0 ? leftKeys : leftKeys.slice(0, 1);

    const categories = processedRows.map((row) =>
      resolveDisplayLabel(row[xKey], xCol, valueLabels),
    );
    const leftCol = colMap.get(primaryLeftKeys[0] ?? "");
    const rightCol = colMap.get(rightKeys[0] ?? "");

    const series: Array<Record<string, unknown>> = [
      ...primaryLeftKeys.map((key) => {
        const col = colMap.get(key);
        return {
          name: col ? formatHeaderLabel(col.display_name, col.unit) : key,
          type: "bar",
          yAxisIndex: 0,
          barMaxWidth: 36,
          itemStyle: { borderRadius: [4, 4, 0, 0] },
          tooltip: { valueFormatter: (v: unknown) => formatValue(v, col?.unit) },
          data: processedRows.map((row) => toFiniteNumber(row[key])),
        };
      }),
      ...rightKeys.map((key) => {
        const col = colMap.get(key);
        return {
          name: col ? formatHeaderLabel(col.display_name, col.unit) : key,
          type: "line",
          yAxisIndex: 1,
          smooth: Boolean(spec.smooth),
          symbolSize: 6,
          tooltip: { valueFormatter: (v: unknown) => formatValue(v, col?.unit) },
          data: processedRows.map((row) => toFiniteNumber(row[key])),
        };
      }),
    ];

    return {
      ...baseOption,
      grid: { top: 48, right: 64, bottom: 44, left: 60, containLabel: true },
      tooltip: {
        trigger: "axis",
        confine: true,
        axisPointer: { type: "cross" },
        backgroundColor: "rgba(15, 23, 42, 0.94)",
        borderColor: "#334155",
        textStyle: { color: "#f8fafc", fontSize: 12 },
      },
      legend: {
        top: 6,
        type: "scroll",
        textStyle: { fontSize: 12, color: "#475569" },
      },
      xAxis: {
        type: "category",
        data: categories,
        axisLabel: {
          color: "#64748b",
          fontSize: 11,
          rotate: categories.length > 10 ? 28 : 0,
        },
        axisLine: { lineStyle: { color: "#cbd5e1" } },
      },
      yAxis: [
        {
          type: "value",
          name: leftCol ? formatHeaderLabel(leftCol.display_name, leftCol.unit) : "",
          nameTextStyle: { color: "#64748b", fontSize: 11 },
          axisLabel: {
            color: "#64748b",
            fontSize: 11,
            formatter: (v: number) => formatCompactAxisValue(v, leftCol?.unit),
          },
          splitLine: { lineStyle: { color: "#e2e8f0", type: "dashed" } },
        },
        {
          type: "value",
          name: rightCol ? formatHeaderLabel(rightCol.display_name, rightCol.unit) : "",
          nameTextStyle: { color: "#64748b", fontSize: 11 },
          axisLabel: {
            color: "#64748b",
            fontSize: 11,
            formatter: (v: number) => formatCompactAxisValue(v, rightCol?.unit),
          },
          splitLine: { show: false },
        },
      ],
      dataZoom: categories.length > 24 ? [{ type: "inside" }] : undefined,
      series,
    };
  }

  // Standard Cartesian: bar, horizontal_bar, line, area, stacked_bar, stacked_area
  const xKey = enc.x ?? columns[0]?.key ?? "";
  const xCol = colMap.get(xKey);
  const yKeys = enc.y;
  const seriesKey = enc.series ?? null;
  const seriesCol = seriesKey ? colMap.get(seriesKey) : undefined;
  const isHorizontal = spec.chart_type === "horizontal_bar";
  const isLineLike =
    spec.chart_type === "line" ||
    spec.chart_type === "area" ||
    spec.chart_type === "stacked_area";
  const isArea = spec.chart_type === "area" || spec.chart_type === "stacked_area";
  const isStacked =
    spec.chart_type === "stacked_bar" ||
    spec.chart_type === "stacked_area" ||
    Boolean(spec.stacked);

  let categories: string[];
  let builtSeries: Array<Record<string, unknown>>;
  const primaryMeasureCol = colMap.get(yKeys[0] ?? "");

  if (seriesKey && yKeys.length === 1) {
    // Pivot long-format rows by (xKey, seriesKey) -> yKeys[0]
    const yKey = yKeys[0];
    const yCol = colMap.get(yKey);
    const catOrder: string[] = [];
    const catSet = new Set<string>();
    const serOrder: string[] = [];
    const serSet = new Set<string>();
    const gridMap = new Map<string, Map<string, number | null>>();

    for (const row of processedRows) {
      const catLabel = resolveDisplayLabel(row[xKey], xCol, valueLabels);
      const serLabel = resolveDisplayLabel(row[seriesKey], seriesCol, valueLabels);
      if (!catSet.has(catLabel)) {
        catSet.add(catLabel);
        catOrder.push(catLabel);
      }
      if (!serSet.has(serLabel)) {
        serSet.add(serLabel);
        serOrder.push(serLabel);
      }
      let rowMap = gridMap.get(serLabel);
      if (!rowMap) {
        rowMap = new Map();
        gridMap.set(serLabel, rowMap);
      }
      const numVal = toFiniteNumber(row[yKey]);
      const prev = rowMap.get(catLabel);
      if (prev == null) {
        rowMap.set(catLabel, numVal);
      } else if (numVal != null && yCol?.additivity === "additive") {
        rowMap.set(catLabel, prev + numVal);
      }
    }

    categories = catOrder;
    builtSeries = serOrder.map((serName) => ({
      name: serName,
      type: isLineLike ? "line" : "bar",
      stack: isStacked ? "total" : undefined,
      smooth: isLineLike ? Boolean(spec.smooth) : undefined,
      areaStyle: isArea ? { opacity: isStacked ? 0.3 : 0.2 } : undefined,
      barMaxWidth: isLineLike ? undefined : 36,
      itemStyle: isLineLike
        ? undefined
        : { borderRadius: isStacked ? 0 : isHorizontal ? [0, 4, 4, 0] : [4, 4, 0, 0] },
      tooltip: { valueFormatter: (v: unknown) => formatValue(v, yCol?.unit) },
      data: categories.map((cat) => gridMap.get(serName)?.get(cat) ?? null),
    }));
  } else {
    categories = processedRows.map((row) => resolveDisplayLabel(row[xKey], xCol, valueLabels));
    builtSeries = yKeys.map((yKey) => {
      const yCol = colMap.get(yKey);
      return {
        name: yCol ? formatHeaderLabel(yCol.display_name, yCol.unit) : yKey,
        type: isLineLike ? "line" : "bar",
        stack: isStacked ? "total" : undefined,
        smooth: isLineLike ? Boolean(spec.smooth) : undefined,
        areaStyle: isArea ? { opacity: isStacked ? 0.3 : 0.2 } : undefined,
        barMaxWidth: isLineLike ? undefined : 38,
        itemStyle: isLineLike
          ? undefined
          : { borderRadius: isStacked ? 0 : isHorizontal ? [0, 4, 4, 0] : [4, 4, 0, 0] },
        tooltip: { valueFormatter: (v: unknown) => formatValue(v, yCol?.unit) },
        data: processedRows.map((row) => toFiniteNumber(row[yKey])),
      };
    });
  }

  const categoryAxis = {
    type: "category" as const,
    data: categories,
    inverse: isHorizontal,
    axisLabel: {
      color: "#64748b",
      fontSize: 11,
      rotate: !isHorizontal && categories.length > 10 ? 28 : 0,
      width: isHorizontal ? 120 : undefined,
      overflow: isHorizontal ? ("truncate" as const) : undefined,
    },
    axisLine: { lineStyle: { color: "#cbd5e1" } },
  };

  const valueAxis = {
    type: "value" as const,
    name:
      !isHorizontal && primaryMeasureCol
        ? formatHeaderLabel(primaryMeasureCol.display_name, primaryMeasureCol.unit)
        : "",
    nameTextStyle: { color: "#64748b", fontSize: 11 },
    axisLabel: {
      color: "#64748b",
      fontSize: 11,
      formatter: (v: number) => formatCompactAxisValue(v, primaryMeasureCol?.unit),
    },
    splitLine: { lineStyle: { color: "#e2e8f0", type: "dashed" as const } },
  };

  return {
    ...baseOption,
    grid: {
      top: builtSeries.length > 1 ? 46 : 36,
      right: 24,
      bottom: 36,
      left: isHorizontal ? 20 : 56,
      containLabel: true,
    },
    tooltip: {
      trigger: "axis",
      confine: true,
      axisPointer: { type: isLineLike ? "line" : "shadow" },
      backgroundColor: "rgba(15, 23, 42, 0.94)",
      borderColor: "#334155",
      textStyle: { color: "#f8fafc", fontSize: 12 },
    },
    legend: {
      show: builtSeries.length > 1,
      top: 6,
      type: "scroll",
      textStyle: { fontSize: 12, color: "#475569" },
    },
    xAxis: isHorizontal ? valueAxis : categoryAxis,
    yAxis: isHorizontal ? categoryAxis : valueAxis,
    dataZoom: !isHorizontal && categories.length > 24 ? [{ type: "inside" }] : undefined,
    series: builtSeries,
  };
}
