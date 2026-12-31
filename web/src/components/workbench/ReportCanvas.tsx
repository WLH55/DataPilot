import { useMemo, useRef, useState } from "react";
import { useQueries } from "@tanstack/react-query";
import {
  AlertTriangle,
  BarChart3,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  Clock,
  Code2,
  Download,
  ImageDown,
  Loader2,
  Lock,
  TrendingDown,
  TrendingUp,
  X,
} from "lucide-react";
import { api, ApiError } from "@/lib/api";
import { compileChartOption } from "@/lib/chartCompiler";
import {
  ALL_CHART_TYPES,
  CHART_TYPE_LABELS,
  evaluateChartEligibility,
  inferEncodingsForChartType,
} from "@/lib/chartEligibility";
import { downloadCsv } from "@/lib/csv";
import { formatValue } from "@/lib/format";
import type {
  ChartReportBlock,
  ChartSpec,
  ChartType,
  ColumnDisplayMeta,
  DataObjectMeta,
  FrozenObjectSnapshot,
  JudgeReview,
  KpiReportBlock,
  ObjectRowsResponse,
  ReportBlock,
  TableReportBlock,
} from "@/lib/types";
import { cn, formatDateTime } from "@/lib/utils";
import { Badge, Button } from "@/components/ui/primitives";
import { DataTableView } from "./DataTableView";
import { EChartCanvas, type EChartCanvasHandle } from "./EChartCanvas";
import { JudgeReviewBanner } from "./JudgeReviewBanner";

interface ResolvedObjectData {
  objId: string;
  source: "frozen_snapshot" | "parquet";
  frozenAt: string | null;
  columns: ColumnDisplayMeta[];
  rows: Array<Record<string, unknown>>;
  valueLabels: Record<string, Record<string, string>>;
  totalRows: number;
  isTruncated: boolean;
  lane: "green" | "yellow";
  yellowReasons: string[];
  sql: string;
  frozenSnapshot?: FrozenObjectSnapshot | null;
}

interface ReportCanvasProps {
  sessionId: string;
  title: string;
  blocks: ReportBlock[];
  frozenObjects?: Record<string, FrozenObjectSnapshot>;
  dataObjects?: DataObjectMeta[];
  judgeReview?: JudgeReview | null;
  isStreaming?: boolean;
  onClose: () => void;
}

function ChartOrTableBlockCard({
  block,
  sessionId,
  objData,
  loading,
  error,
}: {
  block: ChartReportBlock | TableReportBlock;
  sessionId: string;
  objData: ResolvedObjectData | null;
  loading: boolean;
  error: unknown;
}) {
  const initialType: ChartType =
    block.kind === "chart" ? block.chart_spec.chart_type : "table";
  const [activeChartType, setActiveChartType] = useState<ChartType>(initialType);
  const chartRef = useRef<EChartCanvasHandle | null>(null);

  const baseSpec: ChartSpec | null = block.kind === "chart" ? block.chart_spec : null;

  const eligibility = useMemo(() => {
    if (!objData) return null;
    return evaluateChartEligibility(
      objData.columns,
      objData.rows,
      {
        obj_id: objData.objId,
        row_count: objData.totalRows,
        is_truncated: objData.isTruncated,
      },
      baseSpec?.encodings,
    );
  }, [objData, baseSpec]);

  const effectiveSpec = useMemo<ChartSpec | null>(() => {
    if (!objData || activeChartType === "table" || activeChartType === "kpi") {
      return null;
    }
    if (baseSpec && activeChartType === baseSpec.chart_type) {
      return baseSpec;
    }
    const encodings = inferEncodingsForChartType(
      objData.columns,
      activeChartType,
      baseSpec?.encodings,
    );
    return {
      chart_type: activeChartType,
      encodings,
      sort_by: baseSpec?.sort_by ?? null,
      top_n: baseSpec?.top_n ?? null,
      stacked: activeChartType === "stacked_bar" || activeChartType === "stacked_area",
      smooth: baseSpec?.smooth ?? false,
    };
  }, [objData, activeChartType, baseSpec]);

  const compiledOption = useMemo(() => {
    if (!effectiveSpec || !objData) return null;
    return compileChartOption(
      effectiveSpec,
      objData.rows,
      objData.columns,
      objData.valueLabels,
    );
  }, [effectiveSpec, objData]);

  const isExpired =
    error instanceof ApiError && (error.status === 410 || error.code === "DATA_OBJECT_EXPIRED");

  return (
    <section className="rounded-xl border border-slate-200 bg-white shadow-2xs">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-100 px-4 py-3">
        <div className="min-w-0">
          <h4 className="truncate text-sm font-semibold text-slate-900">{block.title}</h4>
          <div className="mt-0.5 flex items-center gap-2 text-[11px] text-slate-500">
            <span className="font-mono">{block.obj_id}</span>
            {objData && <span>· {objData.totalRows.toLocaleString()} 行</span>}
            {objData?.isTruncated && (
              <span className="text-amber-600">· 已截断（仅展示前段结果）</span>
            )}
          </div>
        </div>

        <div className="flex items-center gap-1.5">
          {compiledOption && (
            <Button
              variant="outline"
              size="sm"
              onClick={() => chartRef.current?.exportPng(`${block.block_id}-${activeChartType}.png`)}
              title="导出高清 PNG 图片"
            >
              <ImageDown className="h-3.5 w-3.5" />
              <span>PNG</span>
            </Button>
          )}
          {objData && (
            <Button
              variant="outline"
              size="sm"
              onClick={() =>
                downloadCsv(
                  `${block.block_id}.csv`,
                  objData.columns,
                  objData.rows,
                  objData.valueLabels,
                )
              }
              title="导出 UTF-8 BOM CSV 文件"
            >
              <Download className="h-3.5 w-3.5" />
              <span>CSV</span>
            </Button>
          )}
        </div>
      </div>

      {/* 0ms Chart Switcher Toolbar governed by Chart Eligibility Matrix */}
      {eligibility && (
        <div className="flex flex-wrap items-center gap-1 border-b border-slate-100 bg-slate-50/70 px-3 py-2">
          <span className="mr-1 text-[11px] font-medium text-slate-400">0ms 切图</span>
          {ALL_CHART_TYPES.map((ct) => {
            const item = eligibility[ct];
            const isActive = activeChartType === ct;
            return (
              <button
                key={ct}
                type="button"
                disabled={!item.eligible}
                title={item.eligible ? `切换为${CHART_TYPE_LABELS[ct]}` : (item.reason ?? "当前数据不支持此图型")}
                onClick={() => {
                  if (item.eligible) setActiveChartType(ct);
                }}
                className={cn(
                  "rounded-md px-2 py-1 text-[11px] font-medium transition-colors",
                  isActive
                    ? "bg-indigo-600 text-white shadow-2xs"
                    : item.eligible
                      ? "cursor-pointer bg-white text-slate-700 ring-1 ring-slate-200 hover:bg-indigo-50 hover:text-indigo-700"
                      : "cursor-not-allowed bg-slate-100 text-slate-400 opacity-60",
                )}
              >
                {CHART_TYPE_LABELS[ct]}
              </button>
            );
          })}
        </div>
      )}

      <div className="p-4">
        {loading && (
          <div className="flex items-center justify-center gap-2 py-12 text-xs text-slate-500">
            <Loader2 className="h-4 w-4 animate-spin text-indigo-600" />
            <span>正在加载数据对象 {block.obj_id}...</span>
          </div>
        )}

        {!loading && isExpired && (
          <div className="flex items-start gap-2.5 rounded-lg border border-amber-200 bg-amber-50 p-3.5 text-xs text-amber-900">
            <Clock className="mt-0.5 h-4 w-4 shrink-0 text-amber-600" />
            <div>
              <div className="font-semibold">该对象缓存已过期（DATA_OBJECT_EXPIRED）</div>
              <div className="mt-0.5 text-amber-800">
                本地临时结果已超 24 小时或跨自然日失效，请重新发起提问以获取最新结果并定格可视化报告。
              </div>
            </div>
          </div>
        )}

        {!loading && error && !isExpired ? (
          <div className="rounded-lg border border-rose-200 bg-rose-50 px-3.5 py-2.5 text-xs text-rose-700">
            数据加载失败：{error instanceof Error ? error.message : "未知错误"}
          </div>
        ) : null}

        {!loading && !error && objData && activeChartType === "table" && (
          <DataTableView
            sessionId={sessionId}
            objId={block.obj_id}
            frozenSnapshot={objData.frozenSnapshot}
            visibleColumns={block.kind === "table" ? block.columns : null}
            pageSize={block.kind === "table" ? (block.default_page_size ?? 50) : 50}
          />
        )}

        {!loading && !error && objData && activeChartType === "kpi" && (
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3">
            {objData.columns
              .filter((c) => c.semantic_role === "measure" || c.value_type === "numeric")
              .slice(0, 6)
              .map((col) => {
                const firstRow = objData.rows[0] ?? {};
                return (
                  <div
                    key={col.key}
                    className="rounded-lg border border-slate-200 bg-slate-50/70 p-3.5"
                  >
                    <div className="text-xs font-medium text-slate-500">
                      {col.display_name || col.key}
                    </div>
                    <div className="mt-1.5 font-mono text-2xl font-bold tracking-tight text-slate-900 tabular-nums">
                      {formatValue(firstRow[col.key], col.unit, objData.valueLabels[col.key])}
                    </div>
                  </div>
                );
              })}
          </div>
        )}

        {!loading && !error && objData && compiledOption && (
          <EChartCanvas ref={chartRef} option={compiledOption} height={330} />
        )}
      </div>
    </section>
  );
}

function KpiBlockCard({
  block,
  objData,
  loading,
  error,
}: {
  block: KpiReportBlock;
  objData: ResolvedObjectData | null;
  loading: boolean;
  error: unknown;
}) {
  const colMap = useMemo(
    () => new Map((objData?.columns ?? []).map((c) => [c.key, c])),
    [objData],
  );

  return (
    <section className="rounded-xl border border-slate-200 bg-white p-4 shadow-2xs">
      <div className="mb-3 flex items-center justify-between">
        <h4 className="text-sm font-semibold text-slate-900">{block.title}</h4>
        <span className="font-mono text-[11px] text-slate-400">{block.obj_id}</span>
      </div>

      {loading && (
        <div className="flex items-center gap-2 py-4 text-xs text-slate-500">
          <Loader2 className="h-4 w-4 animate-spin text-indigo-600" />
          <span>加载指标卡...</span>
        </div>
      )}

      {!loading && error ? (
        <div className="rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-800">
          {error instanceof ApiError && (error.status === 410 || error.code === "DATA_OBJECT_EXPIRED")
            ? "绑定数据已过期（DATA_OBJECT_EXPIRED）"
            : `加载失败：${error instanceof Error ? error.message : "未知错误"}`}
        </div>
      ) : null}

      {!loading && !error && objData && (
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3">
          {block.metrics.map((metric, idx) => {
            const row = objData.rows[metric.row_index] ?? {};
            const col = colMap.get(metric.column_key);
            const rawVal = row[metric.column_key];
            const formatted = formatValue(
              rawVal,
              col?.unit,
              objData.valueLabels[metric.column_key],
            );

            const deltaCol = metric.delta_column_key
              ? colMap.get(metric.delta_column_key)
              : undefined;
            const rawDelta = metric.delta_column_key ? row[metric.delta_column_key] : undefined;
            const deltaNum = typeof rawDelta === "number" && Number.isFinite(rawDelta) ? rawDelta : null;
            const formattedDelta =
              metric.delta_column_key !== undefined && metric.delta_column_key !== null
                ? formatValue(
                    rawDelta,
                    deltaCol?.unit,
                    objData.valueLabels[metric.delta_column_key],
                  )
                : null;

            return (
              <div
                key={`${metric.column_key}-${idx}`}
                className="rounded-xl border border-slate-200/90 bg-gradient-to-br from-white to-slate-50/90 p-3.5"
              >
                <div className="text-xs font-medium text-slate-500">{metric.label}</div>
                <div className="mt-1.5 font-mono text-2xl font-bold tracking-tight text-slate-900 tabular-nums">
                  {formatted}
                </div>
                {formattedDelta && formattedDelta !== "—" && (
                  <div className="mt-2 flex items-center gap-1 text-xs">
                    {metric.delta_label && (
                      <span className="text-slate-500">{metric.delta_label}</span>
                    )}
                    <span
                      className={cn(
                        "inline-flex items-center gap-0.5 rounded-full px-2 py-0.5 font-mono text-[11px] font-semibold",
                        deltaNum !== null && deltaNum > 0
                          ? "bg-emerald-50 text-emerald-700"
                          : deltaNum !== null && deltaNum < 0
                            ? "bg-rose-50 text-rose-700"
                            : "bg-slate-100 text-slate-600",
                      )}
                    >
                      {deltaNum !== null && deltaNum > 0 && <TrendingUp className="h-3 w-3" />}
                      {deltaNum !== null && deltaNum < 0 && <TrendingDown className="h-3 w-3" />}
                      <span>{formattedDelta}</span>
                    </span>
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}
    </section>
  );
}

export function ReportCanvas({
  sessionId,
  title,
  blocks,
  frozenObjects,
  dataObjects,
  judgeReview,
  isStreaming = false,
  onClose,
}: ReportCanvasProps) {
  const [drawerOpen, setDrawerOpen] = useState(false);

  const uniqueObjIds = useMemo(
    () => Array.from(new Set(blocks.map((b) => b.obj_id))),
    [blocks],
  );

  const metaById = useMemo(
    () => new Map((dataObjects ?? []).map((obj) => [obj.obj_id, obj])),
    [dataObjects],
  );

  const missingIds = useMemo(
    () => uniqueObjIds.filter((id) => !frozenObjects?.[id]),
    [uniqueObjIds, frozenObjects],
  );

  const fetchedQueries = useQueries({
    queries: missingIds.map((objId) => ({
      queryKey: ["agent-report-object-rows", sessionId, objId],
      queryFn: () => api.getObjectRows(sessionId, objId, { offset: 0, limit: 500 }),
      enabled: Boolean(sessionId && objId) && !isStreaming,
      retry: false,
    })),
  });

  const resolvedMap = useMemo(() => {
    const map = new Map<
      string,
      { data: ResolvedObjectData | null; loading: boolean; error: unknown }
    >();

    for (const objId of uniqueObjIds) {
      const frozen = frozenObjects?.[objId];
      const meta = metaById.get(objId);
      if (frozen) {
        map.set(objId, {
          data: {
            objId,
            source: "frozen_snapshot",
            frozenAt: frozen.frozen_at ?? null,
            columns: frozen.columns ?? meta?.columns ?? [],
            rows: frozen.rows ?? [],
            valueLabels: frozen.value_labels ?? {},
            totalRows: frozen.row_count ?? frozen.rows?.length ?? 0,
            isTruncated: Boolean(frozen.is_truncated ?? meta?.is_truncated),
            lane: frozen.lane ?? meta?.lane ?? "green",
            yellowReasons: frozen.yellow_reasons ?? meta?.yellow_reasons ?? [],
            sql: frozen.sql ?? meta?.sql ?? "",
            frozenSnapshot: frozen,
          },
          loading: false,
          error: null,
        });
        continue;
      }

      const idx = missingIds.indexOf(objId);
      const q = idx >= 0 ? fetchedQueries[idx] : undefined;
      const resp: ObjectRowsResponse | undefined = q?.data;
      map.set(objId, {
        data: resp
          ? {
              objId,
              source: resp.source,
              frozenAt: resp.frozen_at,
              columns: resp.columns,
              rows: resp.rows,
              valueLabels: resp.value_labels,
              totalRows: resp.total_rows,
              isTruncated: resp.is_truncated,
              lane: resp.lane,
              yellowReasons: resp.yellow_reasons,
              sql: resp.sql,
              frozenSnapshot: null,
            }
          : null,
        loading: Boolean(q?.isLoading || (isStreaming && !resp)),
        error: q?.error ?? null,
      });
    }

    return map;
  }, [uniqueObjIds, frozenObjects, metaById, missingIds, fetchedQueries, isStreaming]);

  const resolvedList = useMemo(
    () =>
      uniqueObjIds
        .map((id) => resolvedMap.get(id)?.data)
        .filter((d): d is ResolvedObjectData => d !== null && d !== undefined),
    [uniqueObjIds, resolvedMap],
  );

  const frozenAt = resolvedList.find((d) => d.frozenAt)?.frozenAt ?? null;
  const overallLane: "green" | "yellow" = resolvedList.some((d) => d.lane === "yellow")
    ? "yellow"
    : "green";

  return (
    <aside className="flex h-full flex-col border-l border-slate-200 bg-slate-50/70">
      {/* Canvas Header */}
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-200 bg-white px-4 py-3">
        <div className="flex min-w-0 items-center gap-2.5">
          <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-indigo-50 text-indigo-600">
            <BarChart3 className="h-4 w-4" />
          </div>
          <div className="min-w-0">
            <h3 className="truncate text-sm font-semibold text-slate-900">{title}</h3>
            <div className="mt-0.5 flex flex-wrap items-center gap-1.5">
              {frozenAt && (
                <Badge tone="indigo" className="py-0 text-[11px]">
                  <Lock className="h-3 w-3" />
                  <span>定格快照 · {formatDateTime(frozenAt)}</span>
                </Badge>
              )}
              <Badge
                tone={overallLane === "green" ? "emerald" : "amber"}
                className="py-0 text-[11px]"
              >
                {overallLane === "green" ? (
                  <>
                    <CheckCircle2 className="h-3 w-3" />
                    <span>绿标 · 认证口径</span>
                  </>
                ) : (
                  <>
                    <AlertTriangle className="h-3 w-3" />
                    <span>黄标 · 探索计算</span>
                  </>
                )}
              </Badge>
            </div>
          </div>
        </div>

        <div className="flex items-center gap-1.5">
          <Button
            variant="outline"
            size="sm"
            onClick={() => setDrawerOpen((o) => !o)}
          >
            <Code2 className="h-3.5 w-3.5" />
            <span>SQL 与血缘</span>
            {drawerOpen ? (
              <ChevronUp className="h-3.5 w-3.5" />
            ) : (
              <ChevronDown className="h-3.5 w-3.5" />
            )}
          </Button>
          <button
            type="button"
            onClick={onClose}
            aria-label="关闭报告画布"
            className="cursor-pointer rounded-lg p-1.5 text-slate-400 transition-colors hover:bg-slate-100 hover:text-slate-700"
          >
            <X className="h-4 w-4" />
          </button>
        </div>
      </div>

      {/* Collapsible SQL / Lane / Lineage Drawer */}
      {drawerOpen && (
        <div className="max-h-64 overflow-y-auto border-b border-slate-200 bg-slate-900 px-4 py-3 text-xs text-slate-200">
          {resolvedList.length === 0 ? (
            <div className="text-slate-400">暂无可展示的 SQL 与血缘信息</div>
          ) : (
            <div className="space-y-3">
              {resolvedList.map((obj) => {
                const meta = metaById.get(obj.objId);
                return (
                  <div
                    key={obj.objId}
                    className="space-y-1.5 rounded-lg border border-slate-700 bg-slate-800/70 p-3"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <span className="font-mono font-semibold text-indigo-300">{obj.objId}</span>
                      <div className="flex flex-wrap items-center gap-1.5 text-[11px]">
                        <span className="rounded bg-slate-700 px-1.5 py-0.5 text-slate-300">
                          来源: {obj.source === "frozen_snapshot" ? "PG 定格快照" : "本地 Parquet"}
                        </span>
                        <span
                          className={cn(
                            "rounded px-1.5 py-0.5 font-medium",
                            obj.lane === "green"
                              ? "bg-emerald-900/70 text-emerald-300"
                              : "bg-amber-900/70 text-amber-300",
                          )}
                        >
                          {obj.lane === "green" ? "绿标" : "黄标"}
                        </span>
                      </div>
                    </div>
                    {meta?.referenced_tables && meta.referenced_tables.length > 0 && (
                      <div className="text-[11px] text-slate-400">
                        引用底表：{meta.referenced_tables.join(", ")}
                      </div>
                    )}
                    {obj.yellowReasons.length > 0 && (
                      <ul className="list-disc pl-4 text-[11px] text-amber-300">
                        {obj.yellowReasons.map((r, i) => (
                          <li key={i}>{r}</li>
                        ))}
                      </ul>
                    )}
                    {obj.sql && (
                      <pre className="overflow-x-auto rounded bg-slate-950/90 p-2 font-mono text-[11px] leading-relaxed text-slate-200">
                        {obj.sql}
                      </pre>
                    )}
                  </div>
                );
              })}
            </div>
          )}
        </div>
      )}

      {/* Report Blocks Feed */}
      <div className="flex-1 space-y-4 overflow-y-auto p-4">
        {judgeReview && <JudgeReviewBanner review={judgeReview} />}
        {blocks.map((block) => {
          const entry = resolvedMap.get(block.obj_id);
          if (block.kind === "kpi") {
            return (
              <KpiBlockCard
                key={block.block_id}
                block={block}
                objData={entry?.data ?? null}
                loading={Boolean(entry?.loading)}
                error={entry?.error ?? null}
              />
            );
          }
          return (
            <ChartOrTableBlockCard
              key={block.block_id}
              block={block}
              sessionId={sessionId}
              objData={entry?.data ?? null}
              loading={Boolean(entry?.loading)}
              error={entry?.error ?? null}
            />
          );
        })}
      </div>
    </aside>
  );
}
