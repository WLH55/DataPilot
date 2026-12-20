"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  ArrowRight,
  BookOpen,
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Copy,
  Database,
  FileBarChart2,
  Loader2,
  Lock,
  Search,
  Send,
  ShieldCheck,
  Square,
  X,
  XCircle,
} from "lucide-react";
import { MarkdownRenderer } from "@/components/MarkdownRenderer";
import type {
  AuthUser,
  CatalogSummary,
  ChartBlockPayload,
  ChatTurnRecord,
  SqlExecutionEventPayload,
} from "@/lib/types";

export interface LiveStepItem {
  id: string;
  event: string;
  label: string;
  detail?: string;
  status: "running" | "done" | "warn" | "error";
}

export interface LiveStreamState {
  question: string;
  steps: LiveStepItem[];
  sqlEvents: SqlExecutionEventPayload[];
  chartBlocks: ChartBlockPayload[];
  error: string | null;
}

function cleanMarkdownToPlainText(raw: string): string {
  return raw
    .replace(/```[\s\S]*?```/g, " ")
    .replace(/(^|\s)#{1,6}\s+/g, "$1")
    .replace(/\[([^\]]+)\]\([^)]+\)/g, "$1")
    .replace(/[*_`~]/g, "")
    .replace(/(^|\n)\s*[-+•]\s+/g, "$1")
    .replace(/\s+/g, " ")
    .trim();
}

function extractConciseSummary(turn: ChatTurnRecord): string {
  const md = (turn.report_markdown || "").trim();
  if (md) {
    const paragraphs = md
      .split(/\n{2,}/)
      .map((p) => p.trim())
      .filter((p) => p.length > 0 && !/^#{1,6}\s/.test(p))
      .map(cleanMarkdownToPlainText)
      .filter((p) => p.length > 0);
    if (paragraphs[0]) {
      return paragraphs[0].length > 180
        ? `${paragraphs[0].slice(0, 180).trimEnd()}…`
        : paragraphs[0];
    }
  }
  const direct = cleanMarkdownToPlainText(turn.summary_text || "");
  if (direct) {
    return direct.length > 180 ? `${direct.slice(0, 180).trimEnd()}…` : direct;
  }
  return "分析结果与交互式图表已生成，请在右侧画布查看完整结论与明细数据。";
}

function formatLatency(ms?: number | null): string | null {
  if (ms === null || ms === undefined || !Number.isFinite(ms) || ms <= 0) {
    return null;
  }
  if (ms < 1000) {
    return `${Math.round(ms)}ms`;
  }
  return `${(ms / 1000).toFixed(1)}s`;
}

function SqlTransparencyCard({
  event,
  index,
}: {
  event: SqlExecutionEventPayload;
  index: number;
}) {
  const [copiedField, setCopiedField] = useState<"raw" | "executed" | null>(null);
  const hasRewrittenDiff =
    Boolean(event.executed_sql) && event.executed_sql?.trim() !== event.raw_sql.trim();

  function copySql(text: string, field: "raw" | "executed") {
    if (typeof navigator !== "undefined" && navigator.clipboard) {
      void navigator.clipboard.writeText(text);
      setCopiedField(field);
      setTimeout(() => setCopiedField(null), 1500);
    }
  }

  const decisionBadge =
    event.decision === "allowed"
      ? { label: "允许执行", cls: "bg-[var(--accent-soft)] text-[var(--accent-primary)]" }
      : event.decision === "error"
        ? { label: "执行失败", cls: "bg-[var(--danger-bg)] text-[var(--danger)]" }
        : { label: "护栏拦截", cls: "bg-[var(--warn-bg)] text-[var(--warn-amber)]" };

  return (
    <div className="rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-canvas)] p-3 text-xs">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-1.5">
          <span className="tabular-nums font-semibold text-[var(--text-primary)]">
            SQL #{index + 1}
          </span>
          <span className="rounded bg-[var(--bg-surface)] px-1.5 py-0.5 font-mono text-[11px] font-medium text-[var(--text-secondary)] ring-1 ring-inset ring-[var(--border-hairline)]">
            {event.engine}
          </span>
          <span className={`rounded px-1.5 py-0.5 text-[11px] font-medium ${decisionBadge.cls}`}>
            {decisionBadge.label}
          </span>
          {event.rls_applied ? (
            <span className="inline-flex items-center gap-1 rounded bg-[var(--accent-soft)] px-1.5 py-0.5 text-[11px] font-medium text-[var(--accent-primary)]">
              <Lock className="h-3 w-3" />
              <span>RLS 已改写</span>
            </span>
          ) : null}
          {event.error_code ? (
            <span className="rounded bg-[var(--danger-bg)] px-1.5 py-0.5 font-mono text-[10px] text-[var(--danger)]">
              {event.error_code}
            </span>
          ) : null}
        </div>

        <div className="tabular-nums flex flex-wrap items-center gap-2 text-[11px] text-[var(--text-muted)]">
          {event.obj_id ? <span className="font-mono">{event.obj_id}</span> : null}
          {event.row_count !== null && event.row_count !== undefined ? (
            <span>{event.row_count.toLocaleString("zh-CN")} 行</span>
          ) : null}
          {event.elapsed_ms !== null && event.elapsed_ms !== undefined ? (
            <span>{Math.round(event.elapsed_ms)}ms</span>
          ) : null}
        </div>
      </div>

      <div className="mt-2.5 space-y-2">
        <div>
          <div className="mb-1 flex items-center justify-between text-[11px] text-[var(--text-muted)]">
            <span>原始 SQL</span>
            <button
              type="button"
              onClick={() => copySql(event.raw_sql, "raw")}
              className="inline-flex items-center gap-1 text-[11px] hover:text-[var(--text-primary)]"
            >
              {copiedField === "raw" ? (
                <>
                  <Check className="h-3 w-3 text-[var(--accent-primary)]" />
                  <span>已复制</span>
                </>
              ) : (
                <>
                  <Copy className="h-3 w-3" />
                  <span>复制</span>
                </>
              )}
            </button>
          </div>
          <pre className="overflow-x-auto whitespace-pre-wrap break-words rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-surface)] p-2.5 font-mono text-[11px] leading-relaxed text-[var(--text-primary)]">
            {event.raw_sql}
          </pre>
        </div>

        {hasRewrittenDiff && event.executed_sql ? (
          <div>
            <div className="mb-1 flex items-center justify-between text-[11px] text-[var(--accent-primary)]">
              <span className="font-medium">RLS 改写执行 SQL</span>
              <button
                type="button"
                onClick={() => copySql(event.executed_sql ?? "", "executed")}
                className="inline-flex items-center gap-1 text-[11px] hover:text-[var(--accent-hover)]"
              >
                {copiedField === "executed" ? (
                  <>
                    <Check className="h-3 w-3" />
                    <span>已复制</span>
                  </>
                ) : (
                  <>
                    <Copy className="h-3 w-3" />
                    <span>复制</span>
                  </>
                )}
              </button>
            </div>
            <pre className="overflow-x-auto whitespace-pre-wrap break-words rounded-lg border border-teal-200 bg-[var(--accent-soft)]/50 p-2.5 font-mono text-[11px] leading-relaxed text-[var(--text-primary)]">
              {event.executed_sql}
            </pre>
          </div>
        ) : null}
      </div>
    </div>
  );
}

interface TurnCardProps {
  turn: ChatTurnRecord;
  isActiveInCanvas: boolean;
  onOpenReport: (turn: ChatTurnRecord) => void;
}

function TurnCard({ turn, isActiveInCanvas, onOpenReport }: TurnCardProps) {
  const [sqlExpanded, setSqlExpanded] = useState(false);

  const hasCanvasContent = turn.is_report || turn.chart_blocks.length > 0;
  const rlsAppliedAny = turn.sql_events.some((e) => e.rls_applied);
  const latencyLabel = formatLatency(turn.latency_ms);

  const statusPill = (() => {
    if (turn.status === "refused") {
      return { label: "安全拒答", tone: "amber" as const };
    }
    if (turn.status === "error") {
      return { label: "执行异常", tone: "red" as const };
    }
    return { label: "✓ 已核验", tone: "teal" as const };
  })();

  return (
    <div className="space-y-3">
      {/* User Prompt */}
      <div className="flex justify-end">
        <div className="max-w-[85%] rounded-2xl rounded-tr-sm border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-4 py-2.5 text-sm text-[var(--text-primary)]">
          <div className="whitespace-pre-wrap leading-relaxed">{turn.question}</div>
        </div>
      </div>

      {/* Assistant Turn Card */}
      <div className="dp-card rounded-2xl p-4">
        {/* Trust / SQL Transparency Pill */}
        <div className="mb-3 flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={() => {
              if (turn.sql_events.length > 0) {
                setSqlExpanded((prev) => !prev);
              }
            }}
            disabled={turn.sql_events.length === 0}
            className={`inline-flex flex-wrap items-center gap-1.5 rounded-full border px-3 py-1 text-xs font-medium transition ${
              statusPill.tone === "teal"
                ? "border-teal-200 bg-[var(--accent-soft)] text-[var(--accent-primary)]"
                : statusPill.tone === "amber"
                  ? "border-amber-200 bg-[var(--warn-bg)] text-amber-900"
                  : "border-red-200 bg-[var(--danger-bg)] text-red-800"
            } ${turn.sql_events.length > 0 ? "cursor-pointer hover:brightness-95" : "cursor-default"}`}
          >
            <span>{statusPill.label}</span>
            {turn.sql_events.length > 0 ? (
              <>
                <span className="opacity-40">·</span>
                <span className="tabular-nums">执行 {turn.sql_events.length} 条 SQL</span>
              </>
            ) : null}
            {rlsAppliedAny ? (
              <>
                <span className="opacity-40">·</span>
                <span className="inline-flex items-center gap-0.5">
                  <Lock className="h-3 w-3" />
                  RLS 已生效
                </span>
              </>
            ) : null}
            {latencyLabel ? (
              <>
                <span className="opacity-40">·</span>
                <span className="tabular-nums">耗时 {latencyLabel}</span>
              </>
            ) : null}
            {turn.sql_events.length > 0 ? (
              sqlExpanded ? (
                <ChevronDown className="h-3.5 w-3.5" />
              ) : (
                <ChevronRight className="h-3.5 w-3.5" />
              )
            ) : null}
          </button>
        </div>

        {/* Expanded SQL Transparency Panel */}
        {sqlExpanded && turn.sql_events.length > 0 ? (
          <div className="mb-3.5 space-y-2">
            {turn.sql_events.map((evt, idx) => (
              <SqlTransparencyCard key={`${turn.id}-sql-${idx}`} event={evt} index={idx} />
            ))}
          </div>
        ) : null}

        {hasCanvasContent ? (
          <div className="space-y-3">
            <p className="text-sm leading-relaxed text-[var(--text-primary)]">
              {extractConciseSummary(turn)}
            </p>

            <button
              type="button"
              onClick={() => onOpenReport(turn)}
              className={`flex w-full items-center justify-between gap-3 rounded-xl border px-3.5 py-2.5 text-left transition ${
                isActiveInCanvas
                  ? "border-[var(--accent-primary)] bg-[var(--accent-soft)] text-[var(--accent-primary)]"
                  : "border-[var(--border-hairline)] bg-[var(--bg-canvas)] text-[var(--text-primary)] hover:border-[var(--accent-primary)]/50 hover:bg-[var(--accent-soft)]/50"
              }`}
            >
              <div className="flex min-w-0 items-center gap-2.5">
                <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-[var(--bg-surface)] text-[var(--accent-primary)] ring-1 ring-[var(--border-hairline)]">
                  <FileBarChart2 className="h-4 w-4" />
                </div>
                <div className="min-w-0">
                  <div className="truncate text-xs font-semibold">
                    {turn.report_title || turn.question}
                  </div>
                  <div className="tabular-nums mt-0.5 text-[11px] text-[var(--text-muted)]">
                    {turn.chart_blocks.length} 张交互图表
                  </div>
                </div>
              </div>
              <span className="inline-flex shrink-0 items-center gap-1 text-xs font-medium text-[var(--accent-primary)]">
                <span>在右侧画布查看图表</span>
                <ArrowRight className="h-3.5 w-3.5" />
              </span>
            </button>
          </div>
        ) : (
          <MarkdownRenderer
            content={turn.report_markdown || turn.summary_text || "（暂无回复内容）"}
            compact
          />
        )}
      </div>
    </div>
  );
}

interface ChatPaneProps {
  user: AuthUser;
  turns: ChatTurnRecord[];
  liveStream: LiveStreamState | null;
  catalog: CatalogSummary | null;
  canvasOpen: boolean;
  activeCanvasTurnId: string | null;
  onSendQuestion: (question: string) => Promise<void>;
  onCancelStream: () => void;
  onOpenReport: (turn: ChatTurnRecord) => void;
  onOpenPermissions: () => void;
  newChatSeq?: number;
}

export function ChatPane({
  user,
  turns,
  liveStream,
  catalog,
  canvasOpen,
  activeCanvasTurnId,
  onSendQuestion,
  onCancelStream,
  onOpenReport,
  onOpenPermissions,
  newChatSeq = 0,
}: ChatPaneProps) {
  const [input, setInput] = useState("");
  const [catalogDrawerOpen, setCatalogDrawerOpen] = useState(false);
  const [catalogTab, setCatalogTab] = useState<"tables" | "metrics">("tables");
  const [catalogSearch, setCatalogSearch] = useState("");
  const [catalogDialect, setCatalogDialect] = useState<string>("all");
  const streamEndRef = useRef<HTMLDivElement | null>(null);
  const emptyInputRef = useRef<HTMLTextAreaElement | null>(null);
  const isStreaming = Boolean(liveStream && !liveStream.error);
  const isEmpty = turns.length === 0 && !liveStream;

  useEffect(() => {
    if (typeof streamEndRef.current?.scrollIntoView === "function") {
      streamEndRef.current.scrollIntoView({ behavior: "smooth", block: "end" });
    }
  }, [turns.length, liveStream?.steps.length, liveStream?.error]);

  useEffect(() => {
    if (newChatSeq > 0) {
      setInput("");
      setCatalogDrawerOpen(false);
      emptyInputRef.current?.focus();
    }
  }, [newChatSeq]);

  function submitCurrentInput() {
    const q = input.trim();
    if (!q || isStreaming) {
      return;
    }
    setInput("");
    void onSendQuestion(q);
  }

  function handleKeyDown(e: React.KeyboardEvent<HTMLTextAreaElement>) {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      submitCurrentInput();
    }
  }

  function insertPromptFromCatalog(text: string) {
    setInput(text);
    setCatalogDrawerOpen(false);
  }

  const starterPrompts = catalog?.starter_prompts ?? [];
  const tableCount = catalog?.tables.length ?? user.table_grants_summary.length;
  const metricCount = catalog?.metrics.length ?? 0;

  const dialectOptions = useMemo(() => {
    const set = new Set<string>();
    for (const tbl of catalog?.tables ?? []) {
      if (tbl.dialect) set.add(tbl.dialect.toLowerCase());
    }
    return [...set];
  }, [catalog?.tables]);

  const filteredTables = useMemo(() => {
    const kw = catalogSearch.trim().toLowerCase();
    return (catalog?.tables ?? []).filter((tbl) => {
      if (catalogDialect !== "all" && (tbl.dialect || "").toLowerCase() !== catalogDialect) {
        return false;
      }
      if (!kw) return true;
      return (
        tbl.table_fqn.toLowerCase().includes(kw) ||
        (tbl.display_name || "").toLowerCase().includes(kw) ||
        (tbl.description || "").toLowerCase().includes(kw)
      );
    });
  }, [catalog?.tables, catalogDialect, catalogSearch]);

  const filteredMetrics = useMemo(() => {
    const kw = catalogSearch.trim().toLowerCase();
    return (catalog?.metrics ?? []).filter((m) => {
      if (!kw) return true;
      return (
        m.name.toLowerCase().includes(kw) ||
        (m.display_name || "").toLowerCase().includes(kw) ||
        (m.description || "").toLowerCase().includes(kw)
      );
    });
  }, [catalog?.metrics, catalogSearch]);

  if (isEmpty) {
    return (
      <main className="flex h-full min-w-0 flex-1 flex-col items-center justify-center overflow-y-auto px-6 py-10">
        <div className="w-full max-w-2xl space-y-6">
          <div className="text-center">
            <h1 className="text-2xl font-semibold tracking-tight text-[var(--text-primary)]">
              你好，{user.display_name}，今天想分析什么数据？
            </h1>
            <p className="mt-2 text-sm text-[var(--text-secondary)]">
              每条 SQL 均经只读护栏与行级权限（RLS）校验，结果可实时生成交互式图表
            </p>
            <div className="mt-3 flex flex-wrap items-center justify-center gap-2 text-xs">
              <button
                type="button"
                onClick={onOpenPermissions}
                className="inline-flex items-center gap-1.5 rounded-full border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3 py-1 text-[var(--text-secondary)] transition hover:border-[var(--accent-primary)]/40 hover:text-[var(--accent-primary)]"
              >
                <ShieldCheck className="h-3.5 w-3.5 text-[var(--accent-primary)]" />
                <span className="tabular-nums">
                  当前授权 {tableCount} 张数据表 · {metricCount} 个认证指标
                </span>
              </button>
            </div>
          </div>

          <div className="dp-card rounded-2xl p-3">
            <textarea
              ref={emptyInputRef}
              rows={3}
              value={input}
              onChange={(e) => setInput(e.target.value)}
              onKeyDown={handleKeyDown}
              placeholder="输入你想了解的业务问题，例如：近 7 天各地区投放花费趋势与 ROAS 变化..."
              className="w-full resize-none bg-transparent px-2 py-1 text-sm leading-relaxed text-[var(--text-primary)] outline-none placeholder:text-[var(--text-muted)]"
            />
            <div className="mt-2 flex items-center justify-end border-t border-[var(--border-hairline)] pt-2.5">
              <button
                type="button"
                disabled={!input.trim()}
                onClick={submitCurrentInput}
                className="inline-flex items-center gap-1.5 rounded-xl bg-[var(--accent-primary)] px-4 py-2 text-xs font-medium text-white shadow-2xs transition hover:bg-[var(--accent-hover)] disabled:cursor-not-allowed disabled:opacity-45"
              >
                <Send className="h-3.5 w-3.5" />
                <span>开始分析</span>
              </button>
            </div>
          </div>

          {starterPrompts.length > 0 ? (
            <div className="space-y-2">
              <div className="text-xs font-medium text-[var(--text-muted)]">推荐分析问题</div>
              <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                {starterPrompts.map((prompt) => (
                  <button
                    key={prompt}
                    type="button"
                    onClick={() => void onSendQuestion(prompt)}
                    className="group flex items-start justify-between gap-2 rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3.5 py-2.5 text-left text-xs leading-relaxed text-[var(--text-secondary)] transition hover:border-[var(--accent-primary)]/50 hover:bg-[var(--accent-soft)]/40 hover:text-[var(--text-primary)]"
                  >
                    <span>{prompt}</span>
                    <ArrowRight className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[var(--text-muted)] transition group-hover:translate-x-0.5 group-hover:text-[var(--accent-primary)]" />
                  </button>
                ))}
              </div>
            </div>
          ) : null}

          <div className="dp-card overflow-hidden rounded-2xl">
            <button
              type="button"
              onClick={() => setCatalogDrawerOpen(true)}
              className="flex w-full items-center justify-between px-4 py-3 text-left text-xs font-medium text-[var(--text-secondary)] transition hover:bg-[var(--bg-canvas)]"
            >
              <span className="inline-flex items-center gap-2">
                <BookOpen className="h-4 w-4 text-[var(--accent-primary)]" />
                <span>
                  浏览可查数据目录（<span className="tabular-nums">{tableCount}</span> 张表 ·{" "}
                  <span className="tabular-nums">{metricCount}</span> 个认证指标）
                </span>
              </span>
              <span className="inline-flex items-center gap-1 text-[11px] text-[var(--accent-primary)]">
                <span>搜索与选用</span>
                <ChevronRight className="h-3.5 w-3.5" />
              </span>
            </button>
          </div>
        </div>

        {catalogDrawerOpen ? (
          <div
            role="dialog"
            aria-modal="true"
            aria-label="可查数据目录"
            className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/35 p-4 backdrop-blur-[1px]"
            onClick={() => setCatalogDrawerOpen(false)}
          >
            <div
              onClick={(e) => e.stopPropagation()}
              className="dp-popover flex max-h-[82vh] w-full max-w-3xl flex-col overflow-hidden rounded-2xl text-xs"
            >
              <div className="flex items-center justify-between border-b border-[var(--border-hairline)] px-5 py-3.5">
                <div>
                  <h2 className="text-sm font-semibold text-[var(--text-primary)]">可查数据目录</h2>
                  <p className="mt-0.5 text-[11px] text-[var(--text-muted)]">
                    仅展示当前账号已获授权的数据表与指标，点击任意条目即可带入提问模板
                  </p>
                </div>
                <button
                  type="button"
                  aria-label="关闭数据目录"
                  onClick={() => setCatalogDrawerOpen(false)}
                  className="rounded-lg p-1 text-[var(--text-muted)] hover:bg-[var(--bg-subtle)]"
                >
                  <X className="h-4 w-4" />
                </button>
              </div>

              <div className="space-y-3 border-b border-[var(--border-hairline)] bg-[var(--bg-canvas)] px-5 py-3">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="inline-flex rounded-xl bg-[var(--bg-subtle)] p-0.5">
                    <button
                      type="button"
                      onClick={() => setCatalogTab("tables")}
                      className={`rounded-lg px-3 py-1 font-medium ${
                        catalogTab === "tables"
                          ? "bg-white text-[var(--accent-primary)] shadow-2xs"
                          : "text-[var(--text-secondary)]"
                      }`}
                    >
                      数据表 ({filteredTables.length})
                    </button>
                    <button
                      type="button"
                      onClick={() => setCatalogTab("metrics")}
                      className={`rounded-lg px-3 py-1 font-medium ${
                        catalogTab === "metrics"
                          ? "bg-white text-[var(--accent-primary)] shadow-2xs"
                          : "text-[var(--text-secondary)]"
                      }`}
                    >
                      认证指标 ({filteredMetrics.length})
                    </button>
                  </div>

                  {catalogTab === "tables" && dialectOptions.length > 1 ? (
                    <div className="flex flex-wrap items-center gap-1">
                      <button
                        type="button"
                        onClick={() => setCatalogDialect("all")}
                        className={`rounded-lg px-2 py-1 text-[11px] ${
                          catalogDialect === "all"
                            ? "bg-[var(--accent-primary)] text-white"
                            : "border border-[var(--border-hairline)] bg-white text-[var(--text-secondary)]"
                        }`}
                      >
                        全部
                      </button>
                      {dialectOptions.map((d) => (
                        <button
                          key={d}
                          type="button"
                          onClick={() => setCatalogDialect(d)}
                          className={`rounded-lg px-2 py-1 font-mono text-[11px] uppercase ${
                            catalogDialect === d
                              ? "bg-[var(--accent-primary)] text-white"
                              : "border border-[var(--border-hairline)] bg-white text-[var(--text-secondary)]"
                          }`}
                        >
                          {d}
                        </button>
                      ))}
                    </div>
                  ) : null}
                </div>

                <div className="relative">
                  <Search className="absolute left-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-[var(--text-muted)]" />
                  <input
                    type="text"
                    autoFocus
                    value={catalogSearch}
                    onChange={(e) => setCatalogSearch(e.target.value)}
                    placeholder={
                      catalogTab === "tables"
                        ? "搜索表中文名、英文表名或业务说明..."
                        : "搜索指标中文名、英文名或口径说明..."
                    }
                    className="w-full rounded-xl border border-[var(--border-hairline)] bg-white py-2 pl-9 pr-3 text-xs outline-none focus:border-[var(--accent-primary)]"
                  />
                </div>
              </div>

              <div className="flex-1 overflow-y-auto p-5">
                {catalogTab === "tables" ? (
                  filteredTables.length > 0 ? (
                    <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
                      {filteredTables.map((tbl) => (
                        <button
                          key={tbl.table_fqn}
                          type="button"
                          onClick={() =>
                            insertPromptFromCatalog(
                              `查看「${tbl.display_name || tbl.table_fqn}」近 7 天核心数据趋势并生成图表`,
                            )
                          }
                          className="flex min-w-0 flex-col rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] p-3 text-left transition hover:border-[var(--accent-primary)]/60 hover:bg-[var(--accent-soft)]/30"
                        >
                          <div className="flex w-full items-center justify-between gap-2">
                            <span className="inline-flex min-w-0 items-center gap-1.5 font-medium text-[var(--text-primary)]">
                              <Database className="h-3.5 w-3.5 shrink-0 text-[var(--accent-primary)]" />
                              <span className="truncate">{tbl.display_name || tbl.table_fqn}</span>
                            </span>
                            <span className="shrink-0 rounded bg-[var(--bg-subtle)] px-1.5 py-0.5 font-mono text-[10px] uppercase text-[var(--text-muted)]">
                              {tbl.dialect}
                            </span>
                          </div>
                          <div className="mt-0.5 w-full truncate font-mono text-[10px] text-[var(--text-muted)]">
                            {tbl.table_fqn}
                          </div>
                          {tbl.description ? (
                            <div className="mt-1 line-clamp-2 text-[11px] text-[var(--text-secondary)]">
                              {tbl.description}
                            </div>
                          ) : null}
                        </button>
                      ))}
                    </div>
                  ) : (
                    <div className="py-10 text-center text-[var(--text-muted)]">
                      未找到匹配的数据表。
                    </div>
                  )
                ) : filteredMetrics.length > 0 ? (
                  <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
                    {filteredMetrics.map((metric) => (
                      <button
                        key={metric.name}
                        type="button"
                        onClick={() =>
                          insertPromptFromCatalog(
                            `统计「${metric.display_name || metric.name}」近 7 天变化趋势并拆解原因`,
                          )
                        }
                        className="flex min-w-0 flex-col rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] p-3 text-left transition hover:border-[var(--accent-primary)]/60 hover:bg-[var(--accent-soft)]/30"
                      >
                        <div className="flex w-full items-center justify-between gap-2">
                          <span className="truncate font-medium text-[var(--text-primary)]">
                            {metric.display_name || metric.name}
                          </span>
                          {metric.additivity ? (
                            <span className="shrink-0 rounded bg-[var(--accent-soft)] px-1.5 py-0.5 font-mono text-[10px] text-[var(--accent-primary)]">
                              {metric.additivity}
                            </span>
                          ) : null}
                        </div>
                        <div className="mt-0.5 w-full truncate font-mono text-[10px] text-[var(--text-muted)]">
                          {metric.name}
                        </div>
                        {metric.description ? (
                          <div className="mt-1 line-clamp-2 text-[11px] text-[var(--text-secondary)]">
                            {metric.description}
                          </div>
                        ) : null}
                      </button>
                    ))}
                  </div>
                ) : (
                  <div className="py-10 text-center text-[var(--text-muted)]">
                    未找到匹配的认证指标。
                  </div>
                )}
              </div>
            </div>
          </div>
        ) : null}
      </main>
    );
  }

  return (
    <main className="flex h-full min-w-0 flex-1 flex-col bg-[var(--bg-canvas)]">
      <div className="min-h-0 flex-1 overflow-y-auto px-4 py-5 sm:px-6">
        <div className="mx-auto max-w-2xl space-y-5">
          {turns.map((turn) => (
            <TurnCard
              key={turn.id}
              turn={turn}
              isActiveInCanvas={canvasOpen && activeCanvasTurnId === turn.id}
              onOpenReport={onOpenReport}
            />
          ))}

          {liveStream ? (
            <div className="space-y-3">
              <div className="flex justify-end">
                <div className="max-w-[85%] rounded-2xl rounded-tr-sm border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-4 py-2.5 text-sm text-[var(--text-primary)]">
                  <div className="whitespace-pre-wrap leading-relaxed">{liveStream.question}</div>
                </div>
              </div>

              <div className="dp-card rounded-2xl p-4">
                <div className="flex items-center justify-between gap-2">
                  <div className="flex items-center gap-2 text-xs font-semibold text-[var(--text-primary)]">
                    {liveStream.error ? (
                      <XCircle className="h-4 w-4 text-[var(--danger)]" />
                    ) : (
                      <Loader2 className="h-4 w-4 animate-spin text-[var(--accent-primary)]" />
                    )}
                    <span>{liveStream.error ? "请求中断，可重试" : "正在分析..."}</span>
                  </div>
                  <div className="tabular-nums flex items-center gap-2 text-[11px] text-[var(--text-muted)]">
                    {liveStream.sqlEvents.length > 0 ? (
                      <span>SQL {liveStream.sqlEvents.length}</span>
                    ) : null}
                    {liveStream.chartBlocks.length > 0 ? (
                      <span>图表 {liveStream.chartBlocks.length}</span>
                    ) : null}
                  </div>
                </div>

                {liveStream.steps.length > 0 ? (
                  <ol className="mt-3 space-y-2 border-l border-[var(--border-hairline)] pl-3.5">
                    {liveStream.steps.map((step) => (
                      <li key={step.id} className="relative text-xs">
                        <span className="absolute -left-[19px] top-0.5 flex h-3.5 w-3.5 items-center justify-center rounded-full bg-[var(--bg-surface)]">
                          {step.status === "running" ? (
                            <Loader2 className="h-3 w-3 animate-spin text-[var(--accent-primary)]" />
                          ) : step.status === "error" ? (
                            <XCircle className="h-3 w-3 text-[var(--danger)]" />
                          ) : step.status === "warn" ? (
                            <AlertTriangle className="h-3 w-3 text-[var(--warn-amber)]" />
                          ) : (
                            <CheckCircle2 className="h-3 w-3 text-[var(--accent-primary)]" />
                          )}
                        </span>
                        <div className="font-medium text-[var(--text-primary)]">{step.label}</div>
                        {step.detail ? (
                          <div className="mt-0.5 text-[11px] text-[var(--text-muted)]">
                            {step.detail}
                          </div>
                        ) : null}
                      </li>
                    ))}
                  </ol>
                ) : null}

                {liveStream.error ? (
                  <div className="mt-3 flex items-center justify-between gap-2 rounded-xl border border-red-200 bg-[var(--danger-bg)] px-3 py-2 text-xs text-red-800">
                    <span>{liveStream.error}</span>
                    <button
                      type="button"
                      onClick={onCancelStream}
                      className="shrink-0 rounded-lg bg-white px-2 py-1 text-[11px] font-medium text-[var(--danger)] ring-1 ring-red-200 hover:bg-red-50"
                    >
                      关闭提示
                    </button>
                  </div>
                ) : null}
              </div>
            </div>
          ) : null}

          <div ref={streamEndRef} />
        </div>
      </div>

      <div className="shrink-0 border-t border-[var(--border-hairline)] bg-[var(--bg-surface)] px-4 py-3 sm:px-6">
        <div className="mx-auto max-w-2xl">
          <div className="rounded-2xl border border-[var(--border-hairline)] bg-[var(--bg-canvas)] p-2.5 focus-within:border-[var(--accent-primary)] focus-within:bg-[var(--bg-surface)]">
            <textarea
              rows={2}
              value={input}
              disabled={isStreaming}
              onChange={(e) => setInput(e.target.value)}
              onKeyDown={handleKeyDown}
              placeholder="继续追问，或发起新的数据查询..."
              className="w-full resize-none bg-transparent px-1.5 text-sm text-[var(--text-primary)] outline-none placeholder:text-[var(--text-muted)] disabled:opacity-60"
            />
            <div className="mt-2 flex items-center justify-end">
              {isStreaming ? (
                <button
                  type="button"
                  onClick={onCancelStream}
                  className="inline-flex items-center gap-1.5 rounded-xl border border-red-200 bg-[var(--danger-bg)] px-3.5 py-1.5 text-xs font-medium text-[var(--danger)] hover:bg-red-100"
                >
                  <Square className="h-3 w-3 fill-current" />
                  <span>停止生成</span>
                </button>
              ) : (
                <button
                  type="button"
                  disabled={!input.trim()}
                  onClick={submitCurrentInput}
                  className="inline-flex items-center gap-1.5 rounded-xl bg-[var(--accent-primary)] px-3.5 py-1.5 text-xs font-medium text-white shadow-2xs transition hover:bg-[var(--accent-hover)] disabled:cursor-not-allowed disabled:opacity-45"
                >
                  <Send className="h-3.5 w-3.5" />
                  <span>发送</span>
                </button>
              )}
            </div>
          </div>
        </div>
      </div>
    </main>
  );
}
