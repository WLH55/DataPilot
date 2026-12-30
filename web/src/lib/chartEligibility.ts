/**
 * Dual-enforced 10-chart 5-rule Chart Eligibility Matrix matching
 * `src/datapilot/core/visualization.py` identically.
 */

import type {
  ChartEncodings,
  ChartSpec,
  ChartType,
  ColumnDisplayMeta,
  DataObjectMeta,
} from "./types";

export const ALL_CHART_TYPES: readonly ChartType[] = [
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
] as const;

export const CHART_TYPE_LABELS: Record<ChartType, string> = {
  table: "明细表",
  kpi: "指标卡",
  bar: "柱状图",
  horizontal_bar: "条形图",
  line: "折线图",
  area: "面积图",
  stacked_bar: "堆叠柱状图",
  stacked_area: "堆叠面积图",
  pie: "饼图",
  donut: "环形图",
  dual_axis: "双轴图",
  scatter: "散点图",
};

const PIE_TYPES = new Set<ChartType>(["pie", "donut"]);
const STACKED_TYPES = new Set<ChartType>(["stacked_bar", "stacked_area"]);
const TEMPORAL_LINE_TYPES = new Set<ChartType>(["line", "area", "stacked_area"]);
const CARTESIAN_XY_TYPES = new Set<ChartType>([
  "bar",
  "horizontal_bar",
  "line",
  "area",
  "stacked_bar",
  "stacked_area",
  "pie",
  "donut",
]);
const MAX_PIE_NON_ADDITIVE_ROWS = 12;

export interface ChartEligibilityItem {
  chartType: ChartType;
  eligible: boolean;
  reason: string | null;
}

export type ChartEligibilityMap = Record<ChartType, ChartEligibilityItem>;

export interface EligibilityMetaInput {
  obj_id?: string;
  row_count?: number;
  is_truncated?: boolean;
}

export function isTemporalColumn(col: ColumnDisplayMeta): boolean {
  return col.value_type === "temporal" || col.semantic_role === "temporal";
}

export function isNumericColumn(col: ColumnDisplayMeta): boolean {
  if (col.value_type !== undefined && col.value_type !== null) {
    return col.value_type === "numeric";
  }
  return col.semantic_role === "measure" || col.additivity != null;
}

export function isMeasureColumn(col: ColumnDisplayMeta): boolean {
  if (col.semantic_role !== undefined && col.semantic_role !== null) {
    return col.semantic_role === "measure";
  }
  if (col.additivity != null || col.source_kind === "metric") {
    return true;
  }
  return col.value_type === "numeric";
}

function isNegativeNumber(value: unknown): boolean {
  return typeof value === "number" && Number.isFinite(value) && value < 0;
}

export function inferEncodingsForChartType(
  columns: ColumnDisplayMeta[],
  chartType: ChartType,
  currentEncodings?: Partial<ChartEncodings> | null,
): ChartEncodings {
  const colMap = new Map(columns.map((c) => [c.key, c]));
  const temporalCols = columns.filter(isTemporalColumn);
  const measureCols = columns.filter(isMeasureColumn);
  const numericCols = columns.filter(isNumericColumn);
  const dimensionCols = columns.filter(
    (c) => !isMeasureColumn(c) && !isTemporalColumn(c),
  );

  const curX = currentEncodings?.x && colMap.has(currentEncodings.x) ? currentEncodings.x : null;
  const curY = (currentEncodings?.y ?? []).filter((k) => colMap.has(k));
  const curY2 = (currentEncodings?.y2 ?? []).filter((k) => colMap.has(k));
  const curSeries =
    currentEncodings?.series && colMap.has(currentEncodings.series)
      ? currentEncodings.series
      : null;

  if (chartType === "table") {
    return { x: curX, y: curY, y2: curY2, series: curSeries };
  }

  if (chartType === "kpi") {
    const kpiY =
      curY.length > 0
        ? curY
        : measureCols.length > 0
          ? [measureCols[0].key]
          : [];
    return { x: null, y: kpiY, y2: [], series: null };
  }

  if (chartType === "scatter") {
    const candidateY = [...curY, ...curY2].filter((k) => {
      const col = colMap.get(k);
      return col ? isNumericColumn(col) : false;
    });
    const curXNumeric = curX && isNumericColumn(colMap.get(curX)!) ? curX : null;
    if (curXNumeric && candidateY.length >= 1) {
      return { x: curXNumeric, y: [candidateY[0]], y2: [], series: curSeries };
    }
    if (candidateY.length >= 2) {
      return { x: candidateY[0], y: [candidateY[1]], y2: [], series: curSeries };
    }
    if (numericCols.length >= 2) {
      return {
        x: numericCols[0].key,
        y: [numericCols[1].key],
        y2: [],
        series: curSeries,
      };
    }
    return {
      x: numericCols[0]?.key ?? curX,
      y: numericCols[1] ? [numericCols[1].key] : curY,
      y2: [],
      series: curSeries,
    };
  }

  if (chartType === "dual_axis") {
    const x =
      curX ??
      temporalCols[0]?.key ??
      dimensionCols[0]?.key ??
      columns.find((c) => !isMeasureColumn(c))?.key ??
      null;
    const allCurMeasures = [...curY, ...curY2];
    if (curY.length >= 1 && curY2.length >= 1) {
      return { x, y: curY, y2: curY2, series: null };
    }
    if (allCurMeasures.length >= 2) {
      return { x, y: [allCurMeasures[0]], y2: allCurMeasures.slice(1), series: null };
    }
    const availableMeasures = measureCols.filter((c) => c.key !== x).map((c) => c.key);
    if (availableMeasures.length >= 2) {
      return { x, y: [availableMeasures[0]], y2: [availableMeasures[1]], series: null };
    }
    return { x, y: allCurMeasures, y2: [], series: null };
  }

  if (TEMPORAL_LINE_TYPES.has(chartType)) {
    const x =
      curX && isTemporalColumn(colMap.get(curX)!)
        ? curX
        : temporalCols[0]?.key ?? curX ?? dimensionCols[0]?.key ?? null;
    const y =
      curY.length > 0
        ? curY
        : measureCols.length > 0
          ? [measureCols[0].key]
          : [];
    return { x, y, y2: [], series: curSeries };
  }

  // bar, horizontal_bar, stacked_bar, pie, donut
  const x =
    curX ??
    dimensionCols[0]?.key ??
    temporalCols[0]?.key ??
    columns.find((c) => !isMeasureColumn(c))?.key ??
    null;

  const y =
    curY.length > 0
      ? curY
      : measureCols.filter((c) => c.key !== x).length > 0
        ? [measureCols.filter((c) => c.key !== x)[0].key]
        : [];

  return {
    x,
    y: PIE_TYPES.has(chartType) && y.length > 1 ? [y[0]] : y,
    y2: [],
    series: PIE_TYPES.has(chartType) ? null : curSeries,
  };
}

/**
 * Direct mirror of Python `validate_chart_eligibility(chart_spec, meta, rows)`.
 */
export function validateChartSpecEligibility(
  chartSpec: ChartSpec,
  columns: ColumnDisplayMeta[],
  rows: Array<Record<string, unknown>> = [],
  meta?: EligibilityMetaInput | Pick<DataObjectMeta, "obj_id" | "row_count" | "is_truncated"> | null,
): string[] {
  const violations: string[] = [];
  const colMap = new Map(columns.map((c) => [c.key, c]));
  const enc = chartSpec.encodings;
  const chartType = chartSpec.chart_type;
  const objId = meta?.obj_id ?? "data_object";

  // 1. Verify all referenced columns exist.
  const referenced: string[] = [];
  if (enc.x) referenced.push(enc.x);
  referenced.push(...(enc.y ?? []));
  referenced.push(...(enc.y2 ?? []));
  if (enc.series) referenced.push(enc.series);
  if (chartSpec.sort_by?.field) referenced.push(chartSpec.sort_by.field);

  const seenMissing = new Set<string>();
  for (const key of referenced) {
    if (!colMap.has(key) && !seenMissing.has(key)) {
      seenMissing.add(key);
      violations.push(`列 '${key}' 不存在于数据对象 ${objId} 中`);
    }
  }

  const measureKeys = [...(enc.y ?? []), ...(enc.y2 ?? [])];
  const resolvedMeasures = measureKeys
    .map((k) => colMap.get(k))
    .filter((c): c is ColumnDisplayMeta => c !== undefined);
  const xCol = enc.x ? colMap.get(enc.x) : undefined;
  const effectiveRowCount = Math.max(meta?.row_count ?? 0, rows.length);

  // 2. Structural prerequisites.
  if (chartType === "kpi") {
    const hasMeasure =
      measureKeys.length > 0
        ? resolvedMeasures.some(isMeasureColumn)
        : columns.some(isMeasureColumn);
    if (!hasMeasure) {
      violations.push("KPI 卡片 (kpi) 至少需要 1 个度量列 (measure)");
    }
  } else if (chartType === "dual_axis") {
    if (!enc.x) {
      violations.push("双轴图 (dual_axis) 必须指定 X 轴列");
    }
    if (measureKeys.length < 2) {
      violations.push("双轴图 (dual_axis) 至少需要 2 个度量列（y 与 y2 或至少 2 个 y 列）");
    }
  } else if (chartType === "scatter") {
    const scatterKeys = enc.x ? [enc.x, ...(enc.y ?? [])] : [...(enc.y ?? [])];
    if (enc.x && (enc.y?.length ?? 0) < 1) {
      violations.push("散点图 (scatter) 指定 X 轴时至少需要 1 个 Y 轴数值列");
    } else if (scatterKeys.length < 2) {
      violations.push("散点图 (scatter) 至少需要 2 个数值列（x 与 y[0] 或至少 2 个 y 列）");
    } else {
      const nonNumeric = scatterKeys.filter((k) => {
        const c = colMap.get(k);
        return c !== undefined && !isNumericColumn(c);
      });
      if (nonNumeric.length > 0) {
        violations.push(`散点图 (scatter) 要求所选列均为数值列，非数值列: ${nonNumeric.join(", ")}`);
      }
    }
  } else if (CARTESIAN_XY_TYPES.has(chartType)) {
    if (!enc.x && !TEMPORAL_LINE_TYPES.has(chartType)) {
      violations.push(`图表类型 ${chartType} 必须指定 X 轴列`);
    }
    if ((enc.y?.length ?? 0) < 1) {
      violations.push(`图表类型 ${chartType} 至少需要 1 个 Y 轴度量列`);
    }
  }

  const isPie = PIE_TYPES.has(chartType);
  const isPartOfWhole =
    isPie ||
    STACKED_TYPES.has(chartType) ||
    (Boolean(chartSpec.stacked) &&
      (chartType === "bar" || chartType === "horizontal_bar" || chartType === "area"));

  // 3. Rule 1: non_additive forbids pie, donut, stacked_bar, stacked_area.
  if (isPartOfWhole) {
    for (const col of resolvedMeasures) {
      if (col.additivity === "non_additive") {
        violations.push(
          `列 '${col.display_name || col.key}' 为不可加指标 (non_additive)，禁止使用 ${CHART_TYPE_LABELS[chartType]} 展示占比或堆叠，请改用柱状图/折线图/双轴图/明细表`,
        );
      }
    }
  }

  // 4. Rule 2: semi_additive with temporal X-axis forbids pie, donut, stacked_bar, stacked_area.
  if (isPartOfWhole && xCol && isTemporalColumn(xCol)) {
    for (const col of resolvedMeasures) {
      if (col.additivity === "semi_additive") {
        violations.push(
          `列 '${col.display_name || col.key}' 为半可加指标 (semi_additive)，在时间轴 '${xCol.display_name || xCol.key}' 上禁止使用 ${CHART_TYPE_LABELS[chartType]} 堆叠或饼图，请改用折线图/柱状图/明细表`,
        );
      }
    }
  }

  // 5. Rule 3: pie/donut forbids truncated objects or negative measure values.
  if (isPie) {
    if (meta?.is_truncated === true) {
      violations.push(
        `数据对象 ${objId} 已被截断，禁止使用${CHART_TYPE_LABELS[chartType]}展示不完整占比，请改用条形图/柱状图/明细表`,
      );
    }
    for (const key of measureKeys) {
      if (rows.some((row) => isNegativeNumber(row[key]))) {
        const col = colMap.get(key);
        violations.push(
          `列 '${col?.display_name || key}' 存在负值，禁止使用${CHART_TYPE_LABELS[chartType]}，请改用柱状图/条形图/明细表`,
        );
      }
    }
  }

  // 6. Rule 4: line/area/stacked_area requires a temporal X-axis column.
  if (TEMPORAL_LINE_TYPES.has(chartType)) {
    if (!xCol || !isTemporalColumn(xCol)) {
      const xDesc = xCol ? `当前 X 轴 '${xCol.display_name || xCol.key}' 不是时间列` : "缺少时间列";
      violations.push(
        `${CHART_TYPE_LABELS[chartType]}要求 X 轴为时间列 (temporal)，${xDesc}，请改用柱状图/条形图/明细表`,
      );
    }
  }

  // 7. Rule 5: pie/donut with > 12 rows allowed ONLY when target measure is additive.
  if (isPie && effectiveRowCount > MAX_PIE_NON_ADDITIVE_ROWS) {
    for (const col of resolvedMeasures) {
      if (col.additivity !== "additive") {
        violations.push(
          `${CHART_TYPE_LABELS[chartType]}分类行数 (${effectiveRowCount}) 超过 ${MAX_PIE_NON_ADDITIVE_ROWS} 行，仅严格可加指标 (additive) 允许前端合并 Top-10+其他，当前列 '${col.display_name || col.key}' 不可合并，请改用条形图/柱状图/明细表`,
        );
      }
    }
  }

  return violations;
}

/**
 * Evaluate eligibility for all 12 built-in views for a dataset + optional current encodings.
 */
export function evaluateChartEligibility(
  columns: ColumnDisplayMeta[],
  rows: Array<Record<string, unknown>>,
  meta?: EligibilityMetaInput | Pick<DataObjectMeta, "obj_id" | "row_count" | "is_truncated"> | null,
  currentEncodings?: Partial<ChartEncodings> | null,
): ChartEligibilityMap {
  const result = {} as ChartEligibilityMap;

  for (const chartType of ALL_CHART_TYPES) {
    if (chartType === "table") {
      result.table = { chartType: "table", eligible: true, reason: null };
      continue;
    }

    const encodings = inferEncodingsForChartType(columns, chartType, currentEncodings);
    const spec: ChartSpec = {
      chart_type: chartType,
      encodings,
      stacked: STACKED_TYPES.has(chartType),
    };
    const violations = validateChartSpecEligibility(spec, columns, rows, meta);
    result[chartType] = {
      chartType,
      eligible: violations.length === 0,
      reason: violations.length > 0 ? violations[0] : null,
    };
  }

  return result;
}
