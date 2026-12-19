"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import {
  AlertCircle,
  ArrowDown,
  ArrowUp,
  ArrowUpDown,
  BarChart3,
  ChevronLeft,
  ChevronRight,
  Download,
  ImageDown,
  Info,
  Loader2,
  Search,
  Table2,
  X,
} from "lucide-react";
import { EChartCanvas, type EChartCanvasHandle } from "@/components/EChartCanvas";
import {
  buildChartRenderModel,
  CHART_TYPE_META,
  explainIneligibleChart,
  formatMetricValue,
} from "@/lib/echarts-builder";
import { downloadCsv, downloadPngFromDataUrl } from "@/lib/export";
import { findMatchingRowIndices, parseNumericCell } from "@/lib/provenance";
import {
  ALL_CHART_TYPES,
  type ChartBlockPayload,
  type ChartType,
  type DataRow,
  type ObjectRowsResponse,
  type ProvenanceEntry,
} from "@/lib/types";

const CORE_SWITCHER_TYPES: readonly ChartType[] = [
  "line",
  "bar",
  "stacked_bar",
  "stacked_area",
  "pie",
  "table",
];

const PAGE_SIZE = 20;

interface ChartCardProps {
  block: ChartBlockPayload;
  dataset: ObjectRowsResponse | undefined;
  loading: boolean;
  error: string | null;
  highlightEntry: ProvenanceEntry | null;
  highlightNonce: number;
  onClearHighlight: () => void;
  cardRef?: (el: HTMLDivElement | null) => void;
}

type SortDir = "asc" | "desc" | null;

function formatCellValue(value: unknown): string {
  if (value === null || value === undefined) return "—";
  if (typeof value === "number") return formatMetricValue(value);
  if (typeof value === "boolean") return value ? "是" : "否";
  return String(value);
}

export function ChartCard({
  block,
  dataset,
  loading,
  error,
  highlightEntry,
  highlightNonce,
  onClearHighlight,
  cardRef,
}: ChartCardProps) {
  const { spec, eligible_chart_types: eligibleTypes, caption } = block;
  const chartCanvasRef = useRef<EChartCanvasHandle | null>(null);

  const [activeChartType, setActiveChartType] = useState<ChartType>(spec.chart_type);
  const [viewMode, setViewMode] = useState<"chart" | "table">(
    spec.chart_type === "table" ? "table" : "chart",
  );
  const [searchTerm, setSearchTerm] = useState("");
  const [sortCol, setSortCol] = useState<string | null>(null);
  const [sortDir, setSortDir] = useState<SortDir>(null);
  const [page, setPage] = useState(1);
  const [exportError, setExportError] = useState<string | null>(null);

  // Reset local chart type if block spec changes (e.g., switching to another report).
  useEffect(() => {
    setActiveChartType(spec.chart_type);
    setViewMode(spec.chart_type === "table" ? "table" : "chart");
    setSearchTerm("");
    setSortCol(null);
    setSortDir(null);
    setPage(1);
    setExportError(null);
  }, [spec.obj_id, spec.chart_type, spec.title]);

  const rows: readonly DataRow[] = useMemo(() => dataset?.rows ?? [], [dataset?.rows]);
  const columns: readonly string[] = useMemo(() => {
    if (dataset?.columns && dataset.columns.length > 0) {
      return dataset.columns;
    }
    const first = rows[0];
    return first ? Object.keys(first) : [];
  }, [dataset?.columns, rows]);

  const matchedOriginalIndices = useMemo(() => {
    if (!highlightEntry || highlightEntry.obj_id !== spec.obj_id) {
      return [] as number[];
    }
    return findMatchingRowIndices(rows, highlightEntry);
  }, [highlightEntry, rows, spec.obj_id]);

  const matchedIndexSet = useMemo(
    () => new Set(matchedOriginalIndices),
    [matchedOriginalIndices],
  );

  // When provenance targets this card, switch to Data Table view and jump to the first matched row.
  useEffect(() => {
    if (!highlightEntry || highlightEntry.obj_id !== spec.obj_id || highlightNonce === 0) {
      return;
    }
    setViewMode("table");
    setSearchTerm("");
    setSortCol(null);
    setSortDir(null);
    if (matchedOriginalIndices.length > 0) {
      const targetPage = Math.floor(matchedOriginalIndices[0] / PAGE_SIZE) + 1;
      setPage(targetPage);
    } else {
      setPage(1);
    }
  }, [highlightEntry, highlightNonce, matchedOriginalIndices, spec.obj_id]);

  const eligibleSet = useMemo(() => new Set<ChartType>(eligibleTypes), [eligibleTypes]);

  const switcherTypes = useMemo(() => {
    const coreSet = new Set<ChartType>(CORE_SWITCHER_TYPES);
    return ALL_CHART_TYPES.filter(
      (t) => eligibleSet.has(t) || coreSet.has(t) || t === spec.chart_type,
    );
  }, [eligibleSet, spec.chart_type]);

  const renderModel = useMemo(
    () => buildChartRenderModel(spec, rows, activeChartType, { showTitle: false }),
    [spec, rows, activeChartType],
  );

  const indexedRows = useMemo(() => {
    const query = searchTerm.trim().toLowerCase();
    const base = rows.map((row, originalIndex) => ({ row, originalIndex }));
    const filtered = query
      ? base.filter(({ row }) =>
          columns.some((col) => {
            const cell = row[col];
            return cell !== null && cell !== undefined && String(cell).toLowerCase().includes(query);
          }),
        )
      : base;

    if (!sortCol || !sortDir) {
      return filtered;
    }

    const dir = sortDir === "asc" ? 1 : -1;
    return [...filtered].sort((a, b) => {
      const av = a.row[sortCol];
      const bv = b.row[sortCol];
      const aNum = parseNumericCell(av);
      const bNum = parseNumericCell(bv);
      if (aNum !== null && bNum !== null) {
        return (aNum - bNum) * dir;
      }
      const aStr = av === null || av === undefined ? "" : String(av);
      const bStr = bv === null || bv === undefined ? "" : String(bv);
      return aStr.localeCompare(bStr, "zh-CN") * dir;
    });
  }, [rows, columns, searchTerm, sortCol, sortDir]);

  const totalPages = Math.max(1, Math.ceil(indexedRows.length / PAGE_SIZE));
  const safePage = Math.min(page, totalPages);
  const pageRows = useMemo(
    () => indexedRows.slice((safePage - 1) * PAGE_SIZE, safePage * PAGE_SIZE),
    [indexedRows, safePage],
  );

  function handleSelectChartType(nextType: ChartType) {
    if (!eligibleSet.has(nextType)) {
      return;
    }
    setActiveChartType(nextType);
    setViewMode(nextType === "table" ? "table" : "chart");
    setExportError(null);
  }

  function handleSortColumn(col: string) {
    if (sortCol !== col) {
      setSortCol(col);
      setSortDir("asc");
    } else if (sortDir === "asc") {
      setSortDir("desc");
    } else {
      setSortCol(null);
      setSortDir(null);
    }
    setPage(1);
  }

  function handleExportPng() {
    setExportError(null);
    const dataUrl = chartCanvasRef.current?.getPngDataUrl();
    if (!dataUrl) {
      setExportError("图表尚未就绪，暂无法导出 PNG。");
      return;
    }
    try {
      downloadPngFromDataUrl(spec.title || spec.obj_id, dataUrl);
    } catch {
      setExportError("导出 PNG 失败，请重试。");
    }
  }

  function handleExportCsv() {
    setExportError(null);
    downloadCsv(spec.title || spec.obj_id, columns, rows);
  }

  const firstVisualChartType = useMemo(
    () => eligibleTypes.find((t) => t !== "table") ?? null,
    [eligibleTypes],
  );

  function handleSwitchToChartView() {
    if (!firstVisualChartType) {
      return;
    }
    if (activeChartType === "table") {
      setActiveChartType(firstVisualChartType);
    }
    setViewMode("chart");
  }

  const isTableRendered = viewMode === "table" || renderModel.kind === "table";
  const isHighlightedCard = Boolean(highlightEntry && highlightEntry.obj_id === spec.obj_id);

  return (
    <section
      ref={cardRef}
      data-obj-id={spec.obj_id}
      className={`dp-card rounded-2xl transition ${
        isHighlightedCard ? "ring-2 ring-[var(--accent-primary)]/50" : ""
      }`}
    >
      {/* Header */}
      <div className="border-b border-[var(--border-hairline)] px-4 py-3.5">
        <div className="flex flex-wrap items-start justify-between gap-2">
          <div className="min-w-0 flex-1">
            <h3 className="text-sm font-semibold text-[var(--text-primary)]">{spec.title}</h3>
            {spec.note || caption ? (
              <p className="mt-0.5 text-xs text-[var(--text-secondary)]">
                {[spec.note, caption].filter(Boolean).join(" · ")}
              </p>
            ) : null}
          </div>

          <div className="flex flex-wrap items-center gap-1.5">
            <span className="rounded-md bg-[var(--bg-subtle)] px-2 py-0.5 font-mono text-[11px] text-[var(--text-muted)]">
              {spec.obj_id}
            </span>
            {dataset ? (
              <span className="tabular-nums rounded-md bg-[var(--bg-canvas)] px-2 py-0.5 text-[11px] text-[var(--text-secondary)] ring-1 ring-inset ring-[var(--border-hairline)]">
                {dataset.total_rows.toLocaleString("zh-CN")} 行
              </span>
            ) : null}
          </div>
        </div>

        {/* 0ms Chart Type Switcher + View Mode + Export Bar */}
        <div className="mt-3 flex flex-wrap items-center justify-between gap-2">
          <div
            role="group"
            aria-label="图表类型 0ms 切换"
            className="flex flex-wrap items-center gap-1"
          >
            {switcherTypes.map((chartType) => {
              const meta = CHART_TYPE_META[chartType];
              const isEligible = eligibleSet.has(chartType);
              const isSelected = activeChartType === chartType && viewMode === "chart";
              const isSelectedTable = chartType === "table" && isTableRendered;
              const activeStyle = isSelected || isSelectedTable;
              const disabledReason = isEligible
                ? null
                : explainIneligibleChart(chartType, spec, eligibleTypes);

              if (!isEligible) {
                return (
                  <div key={chartType} className="group relative inline-flex">
                    <button
                      type="button"
                      disabled
                      aria-disabled="true"
                      title={disabledReason ?? "当前数据不支持此图表类型"}
                      className="cursor-not-allowed rounded-lg border border-dashed border-[var(--border-hairline)] bg-[var(--bg-canvas)] px-2 py-1 text-[11px] text-[var(--text-muted)]/60"
                    >
                      {meta.shortLabel}
                    </button>
                    {disabledReason ? (
                      <div
                        role="tooltip"
                        className="dp-popover pointer-events-none invisible absolute bottom-full left-1/2 z-30 mb-1.5 w-56 -translate-x-1/2 rounded-lg p-2 text-[11px] leading-relaxed text-[var(--text-secondary)] opacity-0 transition group-hover:visible group-hover:opacity-100"
                      >
                        <div className="mb-0.5 font-semibold text-[var(--text-primary)]">
                          不可切换为{meta.label}
                        </div>
                        <div>{disabledReason}</div>
                      </div>
                    ) : null}
                  </div>
                );
              }

              return (
                <button
                  key={chartType}
                  type="button"
                  onClick={() => handleSelectChartType(chartType)}
                  title={`本地 0ms 切换为${meta.label}`}
                  className={`rounded-lg border px-2 py-1 text-[11px] font-medium transition ${
                    activeStyle
                      ? "border-[var(--accent-primary)] bg-[var(--accent-soft)] text-[var(--accent-primary)]"
                      : "border-[var(--border-hairline)] bg-[var(--bg-surface)] text-[var(--text-secondary)] hover:border-[var(--border-strong)] hover:text-[var(--text-primary)]"
                  }`}
                >
                  {meta.shortLabel}
                </button>
              );
            })}
          </div>

          <div className="flex flex-wrap items-center gap-1.5">
            <div className="inline-flex rounded-lg bg-[var(--bg-subtle)] p-0.5 text-[11px]">
              <button
                type="button"
                disabled={!firstVisualChartType}
                onClick={handleSwitchToChartView}
                title={
                  firstVisualChartType
                    ? "切换到图表视图"
                    : "当前数据集仅支持数据表展示"
                }
                className={`inline-flex items-center gap-1 rounded-md px-2 py-1 font-medium transition disabled:cursor-not-allowed disabled:opacity-45 ${
                  !isTableRendered
                    ? "bg-[var(--bg-surface)] text-[var(--text-primary)] shadow-2xs"
                    : "text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                }`}
              >
                <BarChart3 className="h-3 w-3" />
                <span>图表视图</span>
              </button>
              <button
                type="button"
                onClick={() => setViewMode("table")}
                className={`inline-flex items-center gap-1 rounded-md px-2 py-1 font-medium transition ${
                  isTableRendered
                    ? "bg-[var(--bg-surface)] text-[var(--text-primary)] shadow-2xs"
                    : "text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                }`}
              >
                <Table2 className="h-3 w-3" />
                <span>数据明细</span>
              </button>
            </div>

            {!isTableRendered && renderModel.kind === "echarts" && rows.length > 0 ? (
              <button
                type="button"
                onClick={handleExportPng}
                className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2 py-1 text-[11px] font-medium text-[var(--text-secondary)] transition hover:bg-[var(--bg-subtle)] hover:text-[var(--text-primary)]"
              >
                <ImageDown className="h-3.5 w-3.5" />
                <span>导出 PNG</span>
              </button>
            ) : null}

            <button
              type="button"
              disabled={rows.length === 0}
              onClick={handleExportCsv}
              className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2 py-1 text-[11px] font-medium text-[var(--text-secondary)] transition hover:bg-[var(--bg-subtle)] hover:text-[var(--text-primary)] disabled:cursor-not-allowed disabled:opacity-50"
            >
              <Download className="h-3.5 w-3.5" />
              <span>导出 CSV</span>
            </button>
          </div>
        </div>
      </div>

      {/* Provenance active highlight banner */}
      {isHighlightedCard && highlightEntry ? (
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-teal-200 bg-[var(--accent-soft)] px-4 py-2 text-xs text-teal-900">
          <div className="flex items-center gap-2">
            <Info className="h-3.5 w-3.5 shrink-0 text-[var(--accent-primary)]" />
            <span>
              已定位溯源数值 <strong className="tabular-nums">{highlightEntry.token}</strong>（字段{" "}
              <code className="rounded bg-white/80 px-1 py-0.5 font-mono text-[11px]">
                {highlightEntry.column || highlightEntry.source}
              </code>
              ，命中{" "}
              <strong className="tabular-nums">{matchedOriginalIndices.length}</strong> 行）
            </span>
          </div>
          <button
            type="button"
            onClick={onClearHighlight}
            className="inline-flex items-center gap-1 rounded-md bg-white px-2 py-0.5 text-[11px] font-medium text-[var(--accent-primary)] ring-1 ring-teal-600/20 hover:bg-teal-50"
          >
            <X className="h-3 w-3" />
            <span>清除高亮</span>
          </button>
        </div>
      ) : null}

      {exportError ? (
        <div className="border-b border-red-200 bg-[var(--danger-bg)] px-4 py-2 text-xs text-red-800">
          {exportError}
        </div>
      ) : null}

      {/* Card Body */}
      <div className="p-4">
        {loading ? (
          <div className="flex h-[260px] items-center justify-center gap-2 text-xs text-[var(--text-muted)]">
            <Loader2 className="h-4 w-4 animate-spin text-[var(--accent-primary)]" />
            <span>正在加载数据明细...</span>
          </div>
        ) : error ? (
          <div className="flex h-[180px] flex-col items-center justify-center gap-1.5 rounded-xl border border-red-200 bg-[var(--danger-bg)] px-4 text-center text-xs text-red-800">
            <AlertCircle className="h-4 w-4 text-[var(--danger)]" />
            <span>{error}</span>
          </div>
        ) : rows.length === 0 ? (
          <div className="flex h-[160px] items-center justify-center rounded-xl border border-dashed border-[var(--border-strong)] text-xs text-[var(--text-muted)]">
            该查询未返回数据行。
          </div>
        ) : !isTableRendered && renderModel.kind === "echarts" ? (
          <EChartCanvas ref={chartCanvasRef} option={renderModel.option} height={320} />
        ) : !isTableRendered && renderModel.kind === "kpi_card" ? (
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3">
            {renderModel.items.map((item, idx) => (
              <div
                key={`${item.column}-${idx}`}
                className="rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-canvas)] p-4"
              >
                <div className="truncate text-xs font-medium text-[var(--text-muted)]">
                  {item.label}
                </div>
                <div className="tabular-nums mt-2 text-2xl font-semibold tracking-tight text-[var(--text-primary)]">
                  {item.formattedValue}
                </div>
                <div className="mt-1 font-mono text-[11px] text-[var(--text-muted)]">
                  {item.column}
                </div>
              </div>
            ))}
          </div>
        ) : (
          /* Interactive Data Table View */
          <div className="space-y-3">
            {dataset?.is_snapshot && dataset?.truncated ? (
              <div className="flex items-center gap-2 rounded-lg border border-amber-200 bg-[var(--warn-bg)] px-3 py-2 text-xs text-amber-900">
                <Info className="h-3.5 w-3.5 shrink-0 text-[var(--warn-amber)]" />
                <span>
                  历史快照已按上限截断：当前展示前{" "}
                  <strong className="tabular-nums">
                    {dataset.rows.length.toLocaleString("zh-CN")}
                  </strong>{" "}
                  行（原始查询共{" "}
                  <strong className="tabular-nums">
                    {dataset.total_rows.toLocaleString("zh-CN")}
                  </strong>{" "}
                  行）。
                </span>
              </div>
            ) : null}

            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="relative min-w-[200px] flex-1 max-w-xs">
                <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-[var(--text-muted)]" />
                <input
                  type="text"
                  value={searchTerm}
                  onChange={(e) => {
                    setSearchTerm(e.target.value);
                    setPage(1);
                  }}
                  placeholder="搜索数据表内容..."
                  className="w-full rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-canvas)] py-1.5 pl-8 pr-3 text-xs text-[var(--text-primary)] outline-none placeholder:text-[var(--text-muted)] focus:border-[var(--accent-primary)] focus:bg-[var(--bg-surface)]"
                />
              </div>
              <div className="tabular-nums text-[11px] text-[var(--text-muted)]">
                共 {indexedRows.length.toLocaleString("zh-CN")} 行
              </div>
            </div>

            <div className="overflow-x-auto rounded-xl border border-[var(--border-hairline)]">
              <table className="min-w-full border-collapse text-left text-xs">
                <thead className="bg-[var(--bg-canvas)] text-[var(--text-secondary)]">
                  <tr>
                    <th className="w-10 border-b border-[var(--border-hairline)] px-2.5 py-2 text-center font-medium text-[var(--text-muted)]">
                      #
                    </th>
                    {columns.map((col) => {
                      const isSorted = sortCol === col;
                      return (
                        <th
                          key={col}
                          className="whitespace-nowrap border-b border-[var(--border-hairline)] px-3 py-2 font-semibold"
                        >
                          <button
                            type="button"
                            onClick={() => handleSortColumn(col)}
                            className="inline-flex items-center gap-1 text-left transition hover:text-[var(--text-primary)]"
                          >
                            <span>{col}</span>
                            {isSorted && sortDir === "asc" ? (
                              <ArrowUp className="h-3 w-3 text-[var(--accent-primary)]" />
                            ) : isSorted && sortDir === "desc" ? (
                              <ArrowDown className="h-3 w-3 text-[var(--accent-primary)]" />
                            ) : (
                              <ArrowUpDown className="h-3 w-3 opacity-40" />
                            )}
                          </button>
                        </th>
                      );
                    })}
                  </tr>
                </thead>
                <tbody className="divide-y divide-[var(--border-hairline)] bg-[var(--bg-surface)]">
                  {pageRows.map(({ row, originalIndex }) => {
                    const isMatchedRow = matchedIndexSet.has(originalIndex);
                    return (
                      <tr
                        key={originalIndex}
                        data-highlighted={isMatchedRow ? "true" : undefined}
                        className={
                          isMatchedRow
                            ? "bg-[var(--accent-soft)] ring-1 ring-inset ring-teal-600/30"
                            : "hover:bg-[var(--bg-canvas)]/70"
                        }
                      >
                        <td className="tabular-nums px-2.5 py-2 text-center text-[11px] text-[var(--text-muted)]">
                          {originalIndex + 1}
                        </td>
                        {columns.map((col) => {
                          const cellValue = row[col];
                          const isNumeric = typeof cellValue === "number";
                          const isMatchedCell =
                            isMatchedRow &&
                            Boolean(highlightEntry?.column) &&
                            highlightEntry?.column === col;
                          return (
                            <td
                              key={col}
                              className={`tabular-nums whitespace-nowrap px-3 py-2 ${
                                isNumeric ? "font-mono text-right" : ""
                              } ${
                                isMatchedCell
                                  ? "font-semibold text-[var(--accent-primary)]"
                                  : "text-[var(--text-primary)]"
                              }`}
                            >
                              {formatCellValue(cellValue)}
                            </td>
                          );
                        })}
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>

            {totalPages > 1 ? (
              <div className="flex items-center justify-between text-xs text-[var(--text-secondary)]">
                <span className="tabular-nums">
                  第 {safePage} / {totalPages} 页
                </span>
                <div className="flex items-center gap-1.5">
                  <button
                    type="button"
                    disabled={safePage <= 1}
                    onClick={() => setPage((p) => Math.max(1, p - 1))}
                    className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2.5 py-1 text-xs hover:bg-[var(--bg-subtle)] disabled:opacity-40"
                  >
                    <ChevronLeft className="h-3.5 w-3.5" />
                    <span>上一页</span>
                  </button>
                  <button
                    type="button"
                    disabled={safePage >= totalPages}
                    onClick={() => setPage((p) => Math.min(totalPages, p + 1))}
                    className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2.5 py-1 text-xs hover:bg-[var(--bg-subtle)] disabled:opacity-40"
                  >
                    <span>下一页</span>
                    <ChevronRight className="h-3.5 w-3.5" />
                  </button>
                </div>
              </div>
            ) : null}
          </div>
        )}
      </div>
    </section>
  );
}
