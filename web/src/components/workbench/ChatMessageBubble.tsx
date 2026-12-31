import { useState } from "react";
import Markdown from "react-markdown";
import remarkGfm from "remark-gfm";
import {
  BarChart3,
  ChevronDown,
  ChevronUp,
  Download,
  Loader2,
  Sparkles,
  Table2,
  User,
} from "lucide-react";
import { api, ApiError } from "@/lib/api";
import { downloadCsv } from "@/lib/csv";
import type { ReportBlock, SessionTurnRecord } from "@/lib/types";
import { cn, formatDateTime } from "@/lib/utils";
import { Badge, Button } from "@/components/ui/primitives";
import { DataTableView } from "./DataTableView";
import { JudgeReviewBanner } from "./JudgeReviewBanner";

interface ChatMessageBubbleProps {
  sessionId: string;
  turn: SessionTurnRecord;
  isActiveReport: boolean;
  isStreaming: boolean;
  onOpenReport: (turnIndex: number, blocks: ReportBlock[]) => void;
  onConvertToReport: (objIds: string[]) => void;
}

export function ChatMessageBubble({
  sessionId,
  turn,
  isActiveReport,
  isStreaming,
  onOpenReport,
  onConvertToReport,
}: ChatMessageBubbleProps) {
  const [expandedObjId, setExpandedObjId] = useState<string | null>(null);
  const [exportingObjId, setExportingObjId] = useState<string | null>(null);
  const [exportError, setExportError] = useState<string | null>(null);

  const blocks = turn.report_blocks ?? [];
  const hasReport = blocks.length > 0;
  const objIds = turn.produced_obj_ids ?? [];
  const primaryObjId = objIds[objIds.length - 1] ?? null;

  const handleExportCsv = async (objId: string) => {
    setExportError(null);
    setExportingObjId(objId);
    try {
      const frozen = turn.frozen_objects?.[objId];
      if (frozen) {
        downloadCsv(`${objId}.csv`, frozen.columns, frozen.rows, frozen.value_labels);
        return;
      }
      const PAGE_LIMIT = 500;
      const first = await api.getObjectRows(sessionId, objId, { offset: 0, limit: PAGE_LIMIT });
      const allRows = [...first.rows];
      let offset = first.rows.length;
      while (offset > 0 && allRows.length < first.total_rows) {
        const next = await api.getObjectRows(sessionId, objId, { offset, limit: PAGE_LIMIT });
        if (next.rows.length === 0) break;
        allRows.push(...next.rows);
        offset += next.rows.length;
      }
      downloadCsv(`${objId}.csv`, first.columns, allRows, first.value_labels);
    } catch (err) {
      if (err instanceof ApiError && (err.status === 410 || err.code === "DATA_OBJECT_EXPIRED")) {
        setExportError("该临时数据缓存已过期（DATA_OBJECT_EXPIRED），请重新查询。");
      } else {
        setExportError(err instanceof Error ? err.message : "导出 CSV 失败");
      }
    } finally {
      setExportingObjId(null);
    }
  };

  return (
    <div className="space-y-4">
      {/* User Question */}
      <div className="flex justify-end">
        <div className="flex max-w-[85%] items-start gap-2.5">
          <div className="rounded-2xl rounded-tr-sm bg-indigo-600 px-4 py-2.5 text-sm leading-relaxed text-white shadow-2xs">
            <div className="whitespace-pre-wrap">{turn.user_question}</div>
          </div>
          <div className="flex h-7 w-7 shrink-0 items-center justify-center rounded-full bg-indigo-100 text-indigo-700">
            <User className="h-3.5 w-3.5" />
          </div>
        </div>
      </div>

      {/* Assistant Answer */}
      <div className="flex items-start gap-2.5">
        <div className="flex h-7 w-7 shrink-0 items-center justify-center rounded-full bg-slate-900 text-white">
          <Sparkles className="h-3.5 w-3.5" />
        </div>
        <div className="min-w-0 flex-1 space-y-3 rounded-2xl rounded-tl-sm border border-slate-200 bg-white px-4 py-3.5 shadow-2xs">
          <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] text-slate-400">
            <span>DataPilot 分析助手 · 第 {turn.turn_index} 轮</span>
            <div className="flex items-center gap-2">
              {turn.grounding_severity && turn.grounding_severity !== "pass" && (
                <Badge tone="amber" className="py-0 text-[10px]">
                  核查提示: {turn.grounding_severity}
                </Badge>
              )}
              {turn.created_at && <span>{formatDateTime(turn.created_at)}</span>}
            </div>
          </div>

          <div className="prose prose-slate prose-sm max-w-none break-words text-slate-800 [&_code]:rounded [&_code]:bg-slate-100 [&_code]:px-1 [&_code]:py-0.5 [&_code]:text-xs [&_table]:w-full [&_table]:border-collapse [&_td]:border [&_td]:border-slate-200 [&_td]:px-2.5 [&_td]:py-1.5 [&_td]:text-xs [&_th]:border [&_th]:border-slate-200 [&_th]:bg-slate-50 [&_th]:px-2.5 [&_th]:py-1.5 [&_th]:text-left [&_th]:text-xs">
            <Markdown remarkPlugins={[remarkGfm]}>{turn.assistant_answer}</Markdown>
          </div>

          {turn.judge_review && <JudgeReviewBanner review={turn.judge_review} compact />}

          {/* Visual Report Turn: Clickable Report Card Badge */}
          {hasReport && (
            <button
              type="button"
              onClick={() => onOpenReport(turn.turn_index, blocks)}
              className={cn(
                "flex w-full cursor-pointer items-center justify-between gap-3 rounded-xl border px-3.5 py-2.5 text-left transition-all",
                isActiveReport
                  ? "border-indigo-500 bg-indigo-50/80 ring-1 ring-indigo-500/20"
                  : "border-slate-200 bg-slate-50/80 hover:border-indigo-300 hover:bg-indigo-50/40",
              )}
            >
              <div className="flex min-w-0 items-center gap-2.5">
                <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-indigo-600 text-white">
                  <BarChart3 className="h-4 w-4" />
                </div>
                <div className="min-w-0">
                  <div className="truncate text-xs font-semibold text-slate-900">
                    {blocks[0]?.title || "可视化分析报告"}
                  </div>
                  <div className="text-[11px] text-slate-500">
                    共 {blocks.length} 个可视化模块 · 支持 0ms 切图与永久回看
                  </div>
                </div>
              </div>
              <Badge tone={isActiveReport ? "indigo" : "slate"}>
                {isActiveReport ? "画布已打开" : "打开画布"}
              </Badge>
            </button>
          )}

          {/* Non-Report Turn with DataObjects: Collapsible Table, CSV & One-Click Convert */}
          {!hasReport && primaryObjId && (
            <div className="space-y-2.5 border-t border-slate-100 pt-2.5">
              <div className="flex flex-wrap items-center gap-2">
                <Button
                  variant="outline"
                  size="sm"
                  onClick={() =>
                    setExpandedObjId((prev) => (prev === primaryObjId ? null : primaryObjId))
                  }
                >
                  <Table2 className="h-3.5 w-3.5" />
                  <span>
                    {expandedObjId === primaryObjId ? "收起明细表" : `查看明细数据 (${primaryObjId})`}
                  </span>
                  {expandedObjId === primaryObjId ? (
                    <ChevronUp className="h-3.5 w-3.5" />
                  ) : (
                    <ChevronDown className="h-3.5 w-3.5" />
                  )}
                </Button>

                <Button
                  variant="outline"
                  size="sm"
                  disabled={exportingObjId === primaryObjId}
                  onClick={() => void handleExportCsv(primaryObjId)}
                >
                  {exportingObjId === primaryObjId ? (
                    <Loader2 className="h-3.5 w-3.5 animate-spin" />
                  ) : (
                    <Download className="h-3.5 w-3.5" />
                  )}
                  <span>导出 CSV</span>
                </Button>

                <Button
                  variant="primary"
                  size="sm"
                  disabled={isStreaming}
                  onClick={() => onConvertToReport(objIds)}
                >
                  <BarChart3 className="h-3.5 w-3.5" />
                  <span>一键转为可视化报告</span>
                </Button>
              </div>

              {exportError && (
                <div className="rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-900">
                  {exportError}
                </div>
              )}

              {expandedObjId && (
                <div className="pt-1">
                  <DataTableView
                    sessionId={sessionId}
                    objId={expandedObjId}
                    frozenSnapshot={turn.frozen_objects?.[expandedObjId]}
                    pageSize={50}
                    compact
                  />
                </div>
              )}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
