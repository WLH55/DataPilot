"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  Archive,
  CheckCircle2,
  Download,
  FileText,
  Maximize2,
  Minimize2,
  Sparkles,
  X,
} from "lucide-react";
import { ChartCard } from "@/components/ChartCard";
import { MarkdownRenderer } from "@/components/MarkdownRenderer";
import { api, ApiError } from "@/lib/api";
import { buildReportMarkdown, downloadMarkdown } from "@/lib/export";
import type {
  ChartBlockPayload,
  ChatTurnRecord,
  ObjectRowsResponse,
  ProvenanceEntry,
} from "@/lib/types";

interface ReportCanvasProps {
  turn: ChatTurnRecord;
  fullscreen: boolean;
  onToggleFullscreen: () => void;
  onClose: () => void;
}

function formatDateOnly(iso: string | null | undefined): string {
  if (!iso) return "";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) {
    return iso.slice(0, 10);
  }
  const year = date.getFullYear();
  const month = String(date.getMonth() + 1).padStart(2, "0");
  const day = String(date.getDate()).padStart(2, "0");
  return `${year}-${month}-${day}`;
}

function stripDuplicateRiskBanner(markdown: string, riskBanner: string | null): string {
  if (!riskBanner) return markdown;
  const trimmedBanner = riskBanner.trim();
  const trimmedMd = markdown.trim();
  if (trimmedBanner && trimmedMd.startsWith(trimmedBanner)) {
    return trimmedMd.slice(trimmedBanner.length).replace(/^\s+/, "");
  }
  return markdown;
}

export function ReportCanvas({
  turn,
  fullscreen,
  onToggleFullscreen,
  onClose,
}: ReportCanvasProps) {
  const [datasetsByKey, setDatasetsByKey] = useState<Record<string, ObjectRowsResponse>>({});
  const [loadingByKey, setLoadingByKey] = useState<Record<string, boolean>>({});
  const [errorByKey, setErrorByKey] = useState<Record<string, string | null>>({});

  const [highlightEntry, setHighlightEntry] = useState<ProvenanceEntry | null>(null);
  const [highlightNonce, setHighlightNonce] = useState(0);
  const [extraProvenanceObjId, setExtraProvenanceObjId] = useState<string | null>(null);

  const cardElementsRef = useRef<Map<string, HTMLDivElement>>(new Map());
  const requestedKeysRef = useRef<Set<string>>(new Set());

  const chartObjIds = useMemo(() => {
    const ids = new Set<string>();
    for (const block of turn.chart_blocks) {
      if (block.spec.obj_id) {
        ids.add(block.spec.obj_id);
      }
    }
    return [...ids];
  }, [turn.chart_blocks]);

  const allTargetObjIds = useMemo(() => {
    const ids = new Set<string>(chartObjIds);
    if (extraProvenanceObjId) {
      ids.add(extraProvenanceObjId);
    }
    return [...ids];
  }, [chartObjIds, extraProvenanceObjId]);

  const keyFor = (objId: string) => `${turn.id}::${objId}`;

  // Reset highlight state when switching to a different turn.
  useEffect(() => {
    setHighlightEntry(null);
    setHighlightNonce(0);
    setExtraProvenanceObjId(null);
  }, [turn.id]);

  // Fetch object rows for all charts (and any extra clicked provenance object).
  useEffect(() => {
    if (allTargetObjIds.length === 0) {
      return;
    }
    const controller = new AbortController();
    const isPersistedTurn = Boolean(turn.id && !turn.id.startsWith("live-"));

    for (const objId of allTargetObjIds) {
      const cacheKey = `${turn.id}::${objId}`;
      if (requestedKeysRef.current.has(cacheKey)) {
        continue;
      }
      requestedKeysRef.current.add(cacheKey);
      setLoadingByKey((prev) => ({ ...prev, [cacheKey]: true }));
      setErrorByKey((prev) => ({ ...prev, [cacheKey]: null }));

      api
        .getObjectRows(objId, {
          turn_id: isPersistedTurn ? turn.id : undefined,
          limit: 2000,
          signal: controller.signal,
        })
        .then((res) => {
          if (controller.signal.aborted) return;
          setDatasetsByKey((prev) => ({ ...prev, [cacheKey]: res }));
        })
        .catch((err) => {
          if (controller.signal.aborted) {
            requestedKeysRef.current.delete(cacheKey);
            return;
          }
          const msg =
            err instanceof ApiError
              ? err.message
              : "数据明细加载失败，可能已过期或无访问权限。";
          setErrorByKey((prev) => ({ ...prev, [cacheKey]: msg }));
        })
        .finally(() => {
          if (controller.signal.aborted) return;
          setLoadingByKey((prev) => ({ ...prev, [cacheKey]: false }));
        });
    }

    return () => controller.abort();
  }, [allTargetObjIds, turn.id]);

  // Determine whether any loaded dataset for the active turn is served from a frozen historical snapshot.
  const snapshotMeta = useMemo(() => {
    const activeSnapshots = allTargetObjIds
      .map((objId) => datasetsByKey[`${turn.id}::${objId}`])
      .filter((d): d is ObjectRowsResponse => Boolean(d && d.is_snapshot));
    if (activeSnapshots.length === 0) {
      return null;
    }
    const createdAt = activeSnapshots[0].snapshot_created_at || turn.created_at;
    return { dateText: formatDateOnly(createdAt) };
  }, [allTargetObjIds, datasetsByKey, turn.created_at, turn.id]);

  function handleProvenanceClick(entry: ProvenanceEntry) {
    setHighlightEntry(entry);
    setHighlightNonce((n) => n + 1);

    const hasChartCard = turn.chart_blocks.some((b) => b.spec.obj_id === entry.obj_id);
    if (!hasChartCard && entry.obj_id) {
      setExtraProvenanceObjId(entry.obj_id);
    }

    requestAnimationFrame(() => {
      const targetEl = cardElementsRef.current.get(entry.obj_id);
      if (targetEl && typeof targetEl.scrollIntoView === "function") {
        targetEl.scrollIntoView({ behavior: "smooth", block: "nearest" });
      }
    });
  }

  function handleExportMarkdown() {
    const markdown = buildReportMarkdown(turn);
    downloadMarkdown(turn.report_title || turn.question || "datapilot-report", markdown);
  }

  const narrative = stripDuplicateRiskBanner(
    turn.report_markdown || turn.summary_text || "",
    turn.risk_banner,
  );

  // Auxiliary table block when user clicks a provenance number whose obj_id isn't in chart_blocks.
  const extraProvenanceBlock: ChartBlockPayload | null = useMemo(() => {
    if (!extraProvenanceObjId) return null;
    if (turn.chart_blocks.some((b) => b.spec.obj_id === extraProvenanceObjId)) {
      return null;
    }
    return {
      spec: {
        chart_type: "table",
        obj_id: extraProvenanceObjId,
        title: `溯源数据明细 (${extraProvenanceObjId})`,
        encodings: { x: null, y: [] },
        note: "来自报告数值溯源定位的底层结果集",
      },
      eligible_chart_types: ["table"],
    };
  }, [extraProvenanceObjId, turn.chart_blocks]);

  const judgeBadge = useMemo(() => {
    switch (turn.judge_status) {
      case "passed":
      case "revised_passed":
        return { label: "已核验", tone: "teal" as const };
      case "residual_warning":
        return { label: "含复核提醒", tone: "amber" as const };
      default:
        return null;
    }
  }, [turn.judge_status]);

  return (
    <section
      aria-label="交互式分析报告画布"
      className="flex h-full min-w-0 flex-col bg-[var(--bg-canvas)]"
    >
      {/* Canvas Header */}
      <header className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-[var(--border-hairline)] bg-[var(--bg-surface)] px-5 py-3">
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <h2 className="truncate text-sm font-semibold text-[var(--text-primary)]">
              {turn.report_title || turn.question || "分析报告"}
            </h2>
            <span className="rounded-md bg-[var(--bg-subtle)] px-2 py-0.5 text-[11px] font-medium text-[var(--text-secondary)]">
              {turn.resolved_mode === "deep" ? "Deep 深度报告" : "Fast 快问"}
            </span>
            {judgeBadge ? (
              <span
                className={`inline-flex items-center gap-1 rounded-md px-2 py-0.5 text-[11px] font-medium ${
                  judgeBadge.tone === "teal"
                    ? "bg-[var(--accent-soft)] text-[var(--accent-primary)]"
                    : "bg-[var(--warn-bg)] text-[var(--warn-amber)]"
                }`}
              >
                {judgeBadge.tone === "teal" ? (
                  <CheckCircle2 className="h-3 w-3" />
                ) : (
                  <AlertTriangle className="h-3 w-3" />
                )}
                <span>{judgeBadge.label}</span>
              </span>
            ) : null}
            {snapshotMeta ? (
              <span
                title="原始临时缓存已超过 24 小时，当前以冻结快照无缝展示全部图表与明细"
                className="tabular-nums inline-flex items-center gap-1 rounded-full border border-slate-200 bg-slate-100 px-2.5 py-0.5 text-[11px] font-medium text-slate-600"
              >
                <Archive className="h-3 w-3 text-slate-500" />
                <span>历史快照 · 生成于 {snapshotMeta.dateText}</span>
              </span>
            ) : null}
          </div>
        </div>

        <div className="flex items-center gap-1.5">
          <button
            type="button"
            onClick={handleExportMarkdown}
            className="inline-flex items-center gap-1.5 rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs font-medium text-[var(--text-secondary)] transition hover:bg-[var(--bg-subtle)] hover:text-[var(--text-primary)]"
          >
            <Download className="h-3.5 w-3.5" />
            <span>导出 Markdown</span>
          </button>

          <button
            type="button"
            onClick={onToggleFullscreen}
            title={fullscreen ? "退出全屏" : "全屏查看画布"}
            aria-label={fullscreen ? "退出全屏" : "全屏查看画布"}
            className="rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-surface)] p-1.5 text-[var(--text-secondary)] transition hover:bg-[var(--bg-subtle)] hover:text-[var(--text-primary)]"
          >
            {fullscreen ? (
              <Minimize2 className="h-4 w-4" />
            ) : (
              <Maximize2 className="h-4 w-4" />
            )}
          </button>

          <button
            type="button"
            onClick={onClose}
            title="收起报告画布"
            aria-label="收起报告画布"
            className="rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-surface)] p-1.5 text-[var(--text-secondary)] transition hover:bg-[var(--bg-subtle)] hover:text-[var(--text-primary)]"
          >
            <X className="h-4 w-4" />
          </button>
        </div>
      </header>

      {/* Scrollable Body */}
      <div className="min-h-0 flex-1 overflow-y-auto px-5 py-5">
        <div className="mx-auto max-w-4xl space-y-5">
          {/* Amber Self-Judge Risk Banner */}
          {turn.risk_banner ? (
            <div
              role="alert"
              className="flex items-start gap-3 rounded-2xl border border-amber-300/80 bg-[var(--warn-bg)] px-4 py-3.5 text-sm text-amber-950 shadow-2xs"
            >
              <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-[var(--warn-amber)]" />
              <div className="min-w-0 flex-1">
                <div className="text-xs font-semibold text-amber-900">
                  Self-Judge 独立复核风险提示
                </div>
                <div className="mt-1 text-xs leading-relaxed text-amber-900/90">
                  {turn.risk_banner}
                </div>
              </div>
            </div>
          ) : null}

          {/* Verified Narrative Card */}
          {narrative ? (
            <article className="dp-card rounded-2xl p-5">
              <div className="mb-3 flex flex-wrap items-center justify-between gap-2 border-b border-[var(--border-hairline)] pb-2.5">
                <div className="flex items-center gap-2 text-xs font-semibold text-[var(--text-secondary)]">
                  <FileText className="h-3.5 w-3.5 text-[var(--accent-primary)]" />
                  <span>核验分析结论</span>
                </div>
                {turn.provenance.length > 0 ? (
                  <div className="inline-flex items-center gap-1.5 text-[11px] text-[var(--text-muted)]">
                    <Sparkles className="h-3 w-3 text-[var(--accent-primary)]" />
                    <span>
                      点击带下划线数值可定位来源明细（共{" "}
                      <span className="tabular-nums font-medium text-[var(--text-secondary)]">
                        {turn.provenance.length}
                      </span>{" "}
                      处已溯源）
                    </span>
                  </div>
                ) : null}
              </div>

              <MarkdownRenderer
                content={narrative}
                provenance={turn.provenance}
                onProvenanceClick={handleProvenanceClick}
              />
            </article>
          ) : null}

          {/* Interactive Chart Cards */}
          {turn.chart_blocks.map((block, index) => (
            <ChartCard
              key={`${turn.id}-${block.spec.obj_id}-${index}`}
              block={block}
              dataset={datasetsByKey[keyFor(block.spec.obj_id)]}
              loading={Boolean(loadingByKey[keyFor(block.spec.obj_id)])}
              error={errorByKey[keyFor(block.spec.obj_id)] ?? null}
              highlightEntry={highlightEntry}
              highlightNonce={highlightNonce}
              onClearHighlight={() => setHighlightEntry(null)}
              cardRef={(el) => {
                if (el) {
                  cardElementsRef.current.set(block.spec.obj_id, el);
                } else {
                  cardElementsRef.current.delete(block.spec.obj_id);
                }
              }}
            />
          ))}

          {/* Auxiliary Provenance Dataset Panel (if clicked number belongs to non-chart obj_id) */}
          {extraProvenanceBlock ? (
            <ChartCard
              key={`${turn.id}-extra-${extraProvenanceBlock.spec.obj_id}`}
              block={extraProvenanceBlock}
              dataset={datasetsByKey[keyFor(extraProvenanceBlock.spec.obj_id)]}
              loading={Boolean(loadingByKey[keyFor(extraProvenanceBlock.spec.obj_id)])}
              error={errorByKey[keyFor(extraProvenanceBlock.spec.obj_id)] ?? null}
              highlightEntry={highlightEntry}
              highlightNonce={highlightNonce}
              onClearHighlight={() => {
                setHighlightEntry(null);
                setExtraProvenanceObjId(null);
              }}
              cardRef={(el) => {
                if (el) {
                  cardElementsRef.current.set(extraProvenanceBlock.spec.obj_id, el);
                } else {
                  cardElementsRef.current.delete(extraProvenanceBlock.spec.obj_id);
                }
              }}
            />
          ) : null}
        </div>
      </div>
    </section>
  );
}
