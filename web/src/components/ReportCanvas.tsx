"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { FileText, Maximize2, Minimize2, X } from "lucide-react";
import { ChartCard } from "@/components/ChartCard";
import { MarkdownRenderer } from "@/components/MarkdownRenderer";
import { api, ApiError } from "@/lib/api";
import type { ChatTurnRecord, ObjectRowsResponse } from "@/lib/types";

interface ReportCanvasProps {
  turn: ChatTurnRecord;
  fullscreen: boolean;
  onToggleFullscreen: () => void;
  onClose: () => void;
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

  const keyFor = (objId: string) => `${turn.id}::${objId}`;

  useEffect(() => {
    if (chartObjIds.length === 0) {
      return;
    }
    const controller = new AbortController();
    const isPersistedTurn = Boolean(turn.id && !turn.id.startsWith("live-"));

    for (const objId of chartObjIds) {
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
          let msg = "数据明细加载失败，可能已过期或无访问权限。";
          if (err instanceof ApiError) {
            msg =
              err.status === 410 || err.code === "OBJECT_EXPIRED"
                ? "数据已过期，请重新提问"
                : err.message;
          }
          setErrorByKey((prev) => ({ ...prev, [cacheKey]: msg }));
        })
        .finally(() => {
          if (controller.signal.aborted) return;
          setLoadingByKey((prev) => ({ ...prev, [cacheKey]: false }));
        });
    }

    return () => controller.abort();
  }, [chartObjIds, turn.id]);

  const narrative = (turn.report_markdown || turn.summary_text || "").trim();

  return (
    <section
      aria-label="交互式分析报告画布"
      className="flex h-full min-w-0 flex-col bg-[var(--bg-canvas)]"
    >
      {/* Canvas Header */}
      <header className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-[var(--border-hairline)] bg-[var(--bg-surface)] px-5 py-3">
        <div className="min-w-0 flex-1">
          <h2 className="truncate text-sm font-semibold text-[var(--text-primary)]">
            {turn.report_title || turn.question || "分析报告"}
          </h2>
        </div>

        <div className="flex items-center gap-1.5">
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
          {/* Verified Narrative Card */}
          {narrative ? (
            <article className="dp-card rounded-2xl p-5">
              <div className="mb-3 flex items-center gap-2 border-b border-[var(--border-hairline)] pb-2.5 text-xs font-semibold text-[var(--text-secondary)]">
                <FileText className="h-3.5 w-3.5 text-[var(--accent-primary)]" />
                <span>分析结论</span>
              </div>
              <MarkdownRenderer content={narrative} />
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
            />
          ))}
        </div>
      </div>
    </section>
  );
}
