"use client";

import { useEffect, useRef, useState } from "react";
import {
  AlertTriangle,
  ArrowRight,
  BookmarkCheck,
  BookOpen,
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Copy,
  Database,
  FileBarChart2,
  HelpCircle,
  Loader2,
  Lock,
  Send,
  ShieldCheck,
  Sparkles,
  Square,
  X,
  XCircle,
} from "lucide-react";
import { MarkdownRenderer } from "@/components/MarkdownRenderer";
import type {
  AnalysisOutline,
  AskUserDecision,
  AskUserPayload,
  AuthUser,
  CatalogSummary,
  ChartBlockPayload,
  ChatTurnRecord,
  OutlineDecision,
  PendingInterrupt,
  ProposedPreferenceItem,
  RequestedMode,
  ResolvedMode,
  SqlExecutionEventPayload,
  UserPreferenceRecord,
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
  requestedMode: RequestedMode;
  resolvedMode: ResolvedMode | null;
  steps: LiveStepItem[];
  sqlEvents: SqlExecutionEventPayload[];
  chartBlocks: ChartBlockPayload[];
  error: string | null;
}

export type NormalizedPendingInterrupt =
  | { kind: "outline_interrupt"; outline: AnalysisOutline }
  | { kind: "ask_user_interrupt"; askUser: AskUserPayload };

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function toStringArray(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  return value.filter((item): item is string => typeof item === "string" && item.trim().length > 0);
}

function parseOutlineCandidate(candidate: unknown): AnalysisOutline | null {
  if (!isRecord(candidate)) return null;
  const objective = typeof candidate.objective === "string" ? candidate.objective.trim() : "";
  if (!objective) return null;
  return {
    objective,
    planned_steps: toStringArray(candidate.planned_steps),
    target_tables: toStringArray(candidate.target_tables),
    target_metrics: toStringArray(candidate.target_metrics),
    planned_charts: toStringArray(candidate.planned_charts),
    caveats: toStringArray(candidate.caveats),
  };
}

function parseAskUserCandidate(candidate: unknown): AskUserPayload | null {
  if (!isRecord(candidate)) return null;
  const question = typeof candidate.question === "string" ? candidate.question.trim() : "";
  if (!question) return null;
  return {
    question,
    options: toStringArray(candidate.options),
    reason: typeof candidate.reason === "string" ? candidate.reason.trim() : "",
  };
}

export function normalizePendingInterrupt(
  raw: PendingInterrupt | null | undefined,
): NormalizedPendingInterrupt | null {
  if (!raw || !isRecord(raw)) return null;
  const kind = String(raw.kind ?? raw.event_type ?? "").toLowerCase();
  const payload = isRecord(raw.payload) ? raw.payload : null;

  const outline =
    parseOutlineCandidate(raw.outline) ??
    parseOutlineCandidate(payload?.outline) ??
    (kind.includes("outline") ? parseOutlineCandidate(payload) ?? parseOutlineCandidate(raw) : null);
  if (outline) {
    return { kind: "outline_interrupt", outline };
  }

  const askUser =
    parseAskUserCandidate(raw.ask_user) ??
    parseAskUserCandidate(payload?.ask_user) ??
    parseAskUserCandidate(payload) ??
    (kind.includes("ask_user") ? parseAskUserCandidate(raw) : null);
  if (askUser) {
    return { kind: "ask_user_interrupt", askUser };
  }

  return null;
}

const MODE_OPTIONS: {
  value: RequestedMode;
  label: string;
  hint: string;
}[] = [
  { value: "auto", label: "Auto 智能", hint: "自动识别简单查数或深度分析" },
  { value: "fast", label: "Fast 快问", hint: "极速查数出图，直接返回结论" },
  { value: "deep", label: "Deep 深度报告", hint: "先出大纲确认，再多步拆解复核" },
];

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
  const risk = (turn.risk_banner || "").trim();
  if (md) {
    const paragraphs = md
      .split(/\n{2,}/)
      .map((p) => p.trim())
      .filter((p) => p.length > 0 && !/^#{1,6}\s/.test(p))
      .map(cleanMarkdownToPlainText)
      .filter((p) => p.length > 0 && (!risk || !p.startsWith(risk)));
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
  return "分析报告与交互式图表已生成，请在右侧画布查看完整结论与明细数据。";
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
  userPreferences: UserPreferenceRecord[];
  onOpenReport: (turn: ChatTurnRecord) => void;
  onConfirmPreference: (id: string) => Promise<void>;
}

function TurnCard({
  turn,
  isActiveInCanvas,
  userPreferences,
  onOpenReport,
  onConfirmPreference,
}: TurnCardProps) {
  const [sqlExpanded, setSqlExpanded] = useState(false);
  const [dismissedPrefs, setDismissedPrefs] = useState<Set<string>>(new Set());
  const [confirmedPrefs, setConfirmedPrefs] = useState<Set<string>>(new Set());
  const [confirmingPrefId, setConfirmingPrefId] = useState<string | null>(null);

  const hasCanvasContent = turn.is_report || turn.chart_blocks.length > 0;
  const rlsAppliedAny = turn.sql_events.some((e) => e.rls_applied);
  const latencyLabel = formatLatency(turn.latency_ms);

  const statusPill = (() => {
    if (turn.status === "refused") {
      return { label: "安全拒答", tone: "amber" as const };
    }
    if (turn.status === "cancelled") {
      return { label: "已取消", tone: "slate" as const };
    }
    if (turn.status === "error") {
      return { label: "执行异常", tone: "red" as const };
    }
    if (turn.judge_status === "residual_warning") {
      return { label: "已核验 · 含提醒", tone: "amber" as const };
    }
    return { label: "✓ 已核验", tone: "teal" as const };
  })();

  const resolvedProposals = turn.proposed_preferences
    .map((item: ProposedPreferenceItem, idx: number) => {
      if (typeof item !== "string") {
        const live = userPreferences.find((p) => p.id === item.id);
        const effectiveStatus = live?.status ?? item.status;
        const mutedStatusLabel =
          effectiveStatus === "dormant"
            ? "已停用"
            : effectiveStatus === "superseded"
              ? "已被新偏好替换"
              : null;
        return {
          key: item.id,
          prefId: item.id,
          prefKey: live?.preference_key ?? item.preference_key,
          valueText:
            typeof (live?.preference_value ?? item.preference_value) === "string"
              ? String(live?.preference_value ?? item.preference_value)
              : JSON.stringify(live?.preference_value ?? item.preference_value),
          description: live?.description ?? item.description,
          alreadyActive: effectiveStatus === "active",
          mutedStatusLabel,
        };
      }
      const matched = userPreferences.find((p) => p.id === item || p.preference_key === item);
      if (matched) {
        const mutedStatusLabel =
          matched.status === "dormant"
            ? "已停用"
            : matched.status === "superseded"
              ? "已被新偏好替换"
              : null;
        return {
          key: matched.id,
          prefId: matched.id,
          prefKey: matched.preference_key,
          valueText:
            typeof matched.preference_value === "string"
              ? matched.preference_value
              : JSON.stringify(matched.preference_value),
          description: matched.description,
          alreadyActive: matched.status === "active",
          mutedStatusLabel,
        };
      }
      return {
        key: `${turn.id}-prop-${idx}-${item}`,
        prefId: item,
        prefKey: item,
        valueText: "",
        description: "检测到长期展示/分析偏好建议",
        alreadyActive: false,
        mutedStatusLabel: null,
      };
    })
    .filter((p) => !dismissedPrefs.has(p.key));

  async function handleConfirmProp(prefKey: string, prefId: string) {
    setConfirmingPrefId(prefKey);
    try {
      await onConfirmPreference(prefId);
      setConfirmedPrefs((prev) => new Set(prev).add(prefKey));
    } finally {
      setConfirmingPrefId(null);
    }
  }

  return (
    <div className="space-y-3">
      {/* User Prompt */}
      <div className="flex justify-end">
        <div className="max-w-[85%] rounded-2xl rounded-tr-sm border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-4 py-2.5 text-sm text-[var(--text-primary)]">
          <div className="whitespace-pre-wrap leading-relaxed">{turn.question}</div>
          <div className="mt-1 flex items-center justify-end gap-1.5 text-[10px] text-[var(--text-muted)]">
            <span>
              {turn.requested_mode === "auto"
                ? `Auto → ${turn.resolved_mode === "deep" ? "Deep" : "Fast"}`
                : turn.resolved_mode === "deep"
                  ? "Deep 深度报告"
                  : "Fast 快问"}
            </span>
          </div>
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
                  : statusPill.tone === "red"
                    ? "border-red-200 bg-[var(--danger-bg)] text-red-800"
                    : "border-[var(--border-hairline)] bg-[var(--bg-subtle)] text-[var(--text-secondary)]"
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

        {/* Concise Left-Pane Body vs Full Pure-Text Answer */}
        {hasCanvasContent ? (
          <div className="space-y-3">
            {turn.risk_banner ? (
              <div className="flex items-start gap-2 rounded-xl border border-amber-200 bg-[var(--warn-bg)] px-3 py-2 text-xs text-amber-900">
                <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[var(--warn-amber)]" />
                <span className="line-clamp-2">{turn.risk_banner}</span>
              </div>
            ) : null}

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
                    {turn.chart_blocks.length} 张交互图表 · {turn.provenance.length} 处数值溯源
                  </div>
                </div>
              </div>
              <span className="inline-flex shrink-0 items-center gap-1 text-xs font-medium text-[var(--accent-primary)]">
                <span>在右侧画布查看完整报告</span>
                <ArrowRight className="h-3.5 w-3.5" />
              </span>
            </button>
          </div>
        ) : (
          <div className="space-y-3">
            {turn.risk_banner ? (
              <div className="flex items-start gap-2 rounded-xl border border-amber-200 bg-[var(--warn-bg)] px-3 py-2 text-xs text-amber-900">
                <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[var(--warn-amber)]" />
                <span>{turn.risk_banner}</span>
              </div>
            ) : null}
            <MarkdownRenderer
              content={turn.report_markdown || turn.summary_text || "（暂无回复内容）"}
              compact
            />
          </div>
        )}

        {/* Inline Proposed Preference Cards */}
        {resolvedProposals.length > 0 ? (
          <div className="mt-3.5 space-y-2 border-t border-[var(--border-hairline)] pt-3">
            {resolvedProposals.map((prop) => {
              const isConfirmed = prop.alreadyActive || confirmedPrefs.has(prop.key);
              const isConfirming = confirmingPrefId === prop.key;
              return (
                <div
                  key={prop.key}
                  className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-teal-200/80 bg-[var(--accent-soft)]/60 px-3 py-2.5 text-xs"
                >
                  <div className="flex min-w-0 items-start gap-2">
                    <BookmarkCheck className="mt-0.5 h-4 w-4 shrink-0 text-[var(--accent-primary)]" />
                    <div className="min-w-0">
                      <div className="font-medium text-[var(--text-primary)]">
                        偏好建议：<code className="font-mono">{prop.prefKey}</code>
                        {prop.valueText ? ` = ${prop.valueText}` : ""}
                      </div>
                      {prop.description ? (
                        <div className="mt-0.5 text-[11px] text-[var(--text-secondary)]">
                          {prop.description}
                        </div>
                      ) : null}
                    </div>
                  </div>
                  {isConfirmed ? (
                    <span className="inline-flex items-center gap-1 rounded-lg bg-[var(--bg-surface)] px-2.5 py-1 text-[11px] font-medium text-[var(--accent-primary)]">
                      <Check className="h-3 w-3" />
                      <span>已记住</span>
                    </span>
                  ) : prop.mutedStatusLabel ? (
                    <span className="inline-flex items-center gap-1 rounded-lg bg-[var(--bg-subtle)] px-2.5 py-1 text-[11px] font-medium text-[var(--text-muted)]">
                      <span>{prop.mutedStatusLabel}</span>
                    </span>
                  ) : (
                    <div className="flex items-center gap-1.5">
                      <button
                        type="button"
                        disabled={isConfirming}
                        onClick={() => void handleConfirmProp(prop.key, prop.prefId)}
                        className="rounded-lg bg-[var(--accent-primary)] px-2.5 py-1 text-[11px] font-medium text-white transition hover:bg-[var(--accent-hover)] disabled:opacity-50"
                      >
                        {isConfirming ? "保存中..." : "确认记住"}
                      </button>
                      <button
                        type="button"
                        onClick={() =>
                          setDismissedPrefs((prev) => new Set(prev).add(prop.key))
                        }
                        className="rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2.5 py-1 text-[11px] text-[var(--text-secondary)] hover:bg-[var(--bg-subtle)]"
                      >
                        忽略（仅本次）
                      </button>
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        ) : null}
      </div>
    </div>
  );
}

interface OutlineInterruptCardProps {
  outline: AnalysisOutline;
  busy: boolean;
  onDecide: (decision: OutlineDecision) => Promise<void>;
}

function OutlineInterruptCard({ outline, busy, onDecide }: OutlineInterruptCardProps) {
  const [revising, setRevising] = useState(false);
  const [feedback, setFeedback] = useState("");

  function handleReviseSubmit(e: React.FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const cleaned = feedback.trim();
    if (!cleaned) return;
    void onDecide({ action: "revise", feedback: cleaned });
  }

  return (
    <div className="dp-card rounded-2xl border-teal-600/35 p-4">
      <div className="flex items-center gap-2 text-xs font-semibold text-[var(--accent-primary)]">
        <Sparkles className="h-4 w-4" />
        <span>Deep 深度分析大纲 · 请确认执行方案</span>
      </div>

      <div className="mt-3 space-y-3 text-xs">
        <div>
          <div className="text-[11px] font-medium text-[var(--text-muted)]">分析目标</div>
          <div className="mt-1 text-sm font-medium text-[var(--text-primary)]">
            {outline.objective}
          </div>
        </div>

        {outline.planned_steps.length > 0 ? (
          <div>
            <div className="mb-1 text-[11px] font-medium text-[var(--text-muted)]">
              计划执行步骤
            </div>
            <ol className="list-decimal space-y-1 pl-4 text-[var(--text-primary)]">
              {outline.planned_steps.map((step, i) => (
                <li key={i} className="leading-relaxed">
                  {step}
                </li>
              ))}
            </ol>
          </div>
        ) : null}

        <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
          {outline.target_tables.length > 0 ? (
            <div className="rounded-xl bg-[var(--bg-canvas)] p-2.5">
              <div className="mb-1.5 text-[11px] font-medium text-[var(--text-muted)]">
                拟查询数据表
              </div>
              <div className="flex flex-wrap gap-1">
                {outline.target_tables.map((t) => (
                  <span
                    key={t}
                    className="rounded bg-[var(--bg-surface)] px-1.5 py-0.5 font-mono text-[11px] text-[var(--text-primary)] ring-1 ring-inset ring-[var(--border-hairline)]"
                  >
                    {t}
                  </span>
                ))}
              </div>
            </div>
          ) : null}

          {outline.target_metrics.length > 0 ? (
            <div className="rounded-xl bg-[var(--bg-canvas)] p-2.5">
              <div className="mb-1.5 text-[11px] font-medium text-[var(--text-muted)]">
                核心指标口径
              </div>
              <div className="flex flex-wrap gap-1">
                {outline.target_metrics.map((m) => (
                  <span
                    key={m}
                    className="rounded bg-[var(--accent-soft)] px-1.5 py-0.5 text-[11px] font-medium text-[var(--accent-primary)]"
                  >
                    {m}
                  </span>
                ))}
              </div>
            </div>
          ) : null}
        </div>

        {outline.planned_charts.length > 0 ? (
          <div>
            <div className="mb-1 text-[11px] font-medium text-[var(--text-muted)]">
              计划产出图表
            </div>
            <div className="flex flex-wrap gap-1.5">
              {outline.planned_charts.map((chart, i) => (
                <span
                  key={i}
                  className="rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2 py-0.5 text-[11px] text-[var(--text-secondary)]"
                >
                  {chart}
                </span>
              ))}
            </div>
          </div>
        ) : null}

        {outline.caveats.length > 0 ? (
          <div className="rounded-xl border border-amber-200 bg-[var(--warn-bg)] px-3 py-2 text-amber-900">
            <div className="mb-1 font-medium">注意事项与局限</div>
            <ul className="list-disc space-y-0.5 pl-4 text-[11px]">
              {outline.caveats.map((c, i) => (
                <li key={i}>{c}</li>
              ))}
            </ul>
          </div>
        ) : null}
      </div>

      {revising ? (
        <form onSubmit={handleReviseSubmit} className="mt-3.5 space-y-2 border-t border-[var(--border-hairline)] pt-3">
          <textarea
            rows={2}
            value={feedback}
            onChange={(e) => setFeedback(e.target.value)}
            placeholder="请说明希望调整的维度、时间窗口或拆解重点..."
            className="w-full resize-none rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-canvas)] px-3 py-2 text-xs text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)] focus:bg-[var(--bg-surface)]"
          />
          <div className="flex items-center gap-2">
            <button
              type="submit"
              disabled={busy || !feedback.trim()}
              className="rounded-lg bg-[var(--accent-primary)] px-3 py-1.5 text-xs font-medium text-white hover:bg-[var(--accent-hover)] disabled:opacity-50"
            >
              提交修改意见
            </button>
            <button
              type="button"
              onClick={() => setRevising(false)}
              className="rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3 py-1.5 text-xs text-[var(--text-secondary)] hover:bg-[var(--bg-subtle)]"
            >
              返回
            </button>
          </div>
        </form>
      ) : (
        <div className="mt-4 flex flex-wrap items-center gap-2 border-t border-[var(--border-hairline)] pt-3">
          <button
            type="button"
            disabled={busy}
            onClick={() => void onDecide({ action: "approve" })}
            className="inline-flex items-center gap-1.5 rounded-xl bg-[var(--accent-primary)] px-3.5 py-2 text-xs font-medium text-white shadow-2xs transition hover:bg-[var(--accent-hover)] disabled:opacity-50"
          >
            <Check className="h-3.5 w-3.5" />
            <span>批准执行</span>
          </button>
          <button
            type="button"
            disabled={busy}
            onClick={() => setRevising(true)}
            className="rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3.5 py-2 text-xs font-medium text-[var(--text-secondary)] transition hover:bg-[var(--bg-subtle)] hover:text-[var(--text-primary)] disabled:opacity-50"
          >
            提意见修改
          </button>
          <button
            type="button"
            disabled={busy}
            onClick={() => void onDecide({ action: "cancel" })}
            className="inline-flex items-center gap-1 rounded-xl px-3 py-2 text-xs text-[var(--text-muted)] transition hover:bg-red-50 hover:text-[var(--danger)] disabled:opacity-50"
          >
            <X className="h-3.5 w-3.5" />
            <span>取消</span>
          </button>
        </div>
      )}
    </div>
  );
}

interface AskUserInterruptCardProps {
  askUser: AskUserPayload;
  busy: boolean;
  onDecide: (decision: AskUserDecision) => Promise<void>;
}

function AskUserInterruptCard({ askUser, busy, onDecide }: AskUserInterruptCardProps) {
  const [customAnswer, setCustomAnswer] = useState("");

  function handleSubmitCustom(e: React.FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const cleaned = customAnswer.trim();
    if (!cleaned) return;
    void onDecide({ answer: cleaned, cancelled: false });
  }

  return (
    <div className="dp-card rounded-2xl border-teal-600/35 p-4">
      <div className="flex items-center gap-2 text-xs font-semibold text-[var(--accent-primary)]">
        <HelpCircle className="h-4 w-4" />
        <span>需要您补充澄清</span>
      </div>
      <div className="mt-2 text-sm font-medium text-[var(--text-primary)]">{askUser.question}</div>
      {askUser.reason ? (
        <div className="mt-1 text-xs text-[var(--text-secondary)]">{askUser.reason}</div>
      ) : null}

      {askUser.options.length > 0 ? (
        <div className="mt-3 flex flex-wrap gap-1.5">
          {askUser.options.map((opt) => (
            <button
              key={opt}
              type="button"
              disabled={busy}
              onClick={() => void onDecide({ answer: opt, cancelled: false })}
              className="rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-canvas)] px-3 py-1.5 text-xs font-medium text-[var(--text-primary)] transition hover:border-[var(--accent-primary)] hover:bg-[var(--accent-soft)] hover:text-[var(--accent-primary)] disabled:opacity-50"
            >
              {opt}
            </button>
          ))}
        </div>
      ) : null}

      <form onSubmit={handleSubmitCustom} className="mt-3 flex flex-wrap items-center gap-2">
        <input
          type="text"
          value={customAnswer}
          onChange={(e) => setCustomAnswer(e.target.value)}
          placeholder="或输入自定义补充说明..."
          className="min-w-[180px] flex-1 rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-canvas)] px-3 py-2 text-xs text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)] focus:bg-[var(--bg-surface)]"
        />
        <button
          type="submit"
          disabled={busy || !customAnswer.trim()}
          className="rounded-xl bg-[var(--accent-primary)] px-3.5 py-2 text-xs font-medium text-white hover:bg-[var(--accent-hover)] disabled:opacity-50"
        >
          提交回答
        </button>
        <button
          type="button"
          disabled={busy}
          onClick={() => void onDecide({ cancelled: true })}
          className="rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3 py-2 text-xs text-[var(--text-muted)] hover:bg-red-50 hover:text-[var(--danger)] disabled:opacity-50"
        >
          取消
        </button>
      </form>
    </div>
  );
}

interface ChatPaneProps {
  user: AuthUser;
  turns: ChatTurnRecord[];
  liveStream: LiveStreamState | null;
  pendingInterrupt: NormalizedPendingInterrupt | null;
  catalog: CatalogSummary | null;
  userPreferences: UserPreferenceRecord[];
  selectedMode: RequestedMode;
  onModeChange: (mode: RequestedMode) => void;
  canvasOpen: boolean;
  activeCanvasTurnId: string | null;
  onSendQuestion: (question: string, mode: RequestedMode) => Promise<void>;
  onCancelStream: () => void;
  onResumeOutline: (decision: OutlineDecision) => Promise<void>;
  onResumeAskUser: (decision: AskUserDecision) => Promise<void>;
  onOpenReport: (turn: ChatTurnRecord) => void;
  onConfirmPreference: (id: string) => Promise<void>;
  onOpenPermissions: () => void;
}

export function ChatPane({
  user,
  turns,
  liveStream,
  pendingInterrupt,
  catalog,
  userPreferences,
  selectedMode,
  onModeChange,
  canvasOpen,
  activeCanvasTurnId,
  onSendQuestion,
  onCancelStream,
  onResumeOutline,
  onResumeAskUser,
  onOpenReport,
  onConfirmPreference,
  onOpenPermissions,
}: ChatPaneProps) {
  const [input, setInput] = useState("");
  const [catalogExpanded, setCatalogExpanded] = useState(false);
  const streamEndRef = useRef<HTMLDivElement | null>(null);

  const isStreaming = Boolean(liveStream && !liveStream.error);
  const isEmptyState = turns.length === 0 && !liveStream && !pendingInterrupt && !canvasOpen;

  useEffect(() => {
    if (
      (turns.length > 0 || liveStream || pendingInterrupt) &&
      typeof streamEndRef.current?.scrollIntoView === "function"
    ) {
      streamEndRef.current.scrollIntoView({ behavior: "smooth", block: "end" });
    }
  }, [turns.length, liveStream?.steps.length, pendingInterrupt, liveStream]);

  const starterPrompts = (() => {
    const fromCatalog = (catalog?.starter_prompts ?? []).filter((p) => p.trim().length > 0);
    if (fromCatalog.length > 0) {
      return fromCatalog.slice(0, 4);
    }
    if (catalog && catalog.tables.length > 0) {
      const firstTable = catalog.tables[0].display_name || catalog.tables[0].table_fqn;
      return [
        `查看「${firstTable}」近 7 天核心指标趋势`,
        `按核心维度拆解近 30 天表现并生成对比图表`,
        `对近期异常波动做一次 Deep 深度下钻归因分析`,
      ];
    }
    return [];
  })();

  function submitCurrentInput() {
    const trimmed = input.trim();
    if (!trimmed || isStreaming) return;
    setInput("");
    void onSendQuestion(trimmed, selectedMode);
  }

  function handleKeyDown(e: React.KeyboardEvent<HTMLTextAreaElement>) {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      submitCurrentInput();
    }
  }

  const modeSelector = (
    <div
      role="radiogroup"
      aria-label="分析模式选择"
      className="inline-flex rounded-xl bg-[var(--bg-subtle)] p-0.5 text-xs"
    >
      {MODE_OPTIONS.map((opt) => {
        const active = selectedMode === opt.value;
        return (
          <button
            key={opt.value}
            type="button"
            role="radio"
            aria-checked={active}
            title={opt.hint}
            onClick={() => onModeChange(opt.value)}
            className={`rounded-[10px] px-2.5 py-1 font-medium transition ${
              active
                ? "bg-[var(--bg-surface)] text-[var(--accent-primary)] shadow-2xs"
                : "text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
            }`}
          >
            {opt.label}
          </button>
        );
      })}
    </div>
  );

  if (isEmptyState) {
    const tableCount = catalog?.tables.length ?? user.table_grants_summary.length;
    const metricCount = catalog?.metrics.length ?? 0;

    return (
      <main className="flex h-full min-w-0 flex-1 flex-col items-center justify-center overflow-y-auto px-5 py-10">
        <div className="w-full max-w-2xl space-y-6">
          <div className="text-center">
            {user.table_grants_summary.length === 0 ? (
              <div className="mb-4 rounded-xl border border-amber-200 bg-[var(--warn-bg)] px-4 py-3 text-left text-xs text-amber-950">
                <div className="font-semibold">当前账号尚未获分配数据表权限（零信任保护）</div>
                <p className="mt-1 text-amber-900">
                  活跃部门：<span className="font-mono">{user.dept_id || "尚未加入部门"}</span>
                  。您可以点击左侧栏「部门」自建部门或输入邀请码加入团队，并联系部门管理员或平台超管为您分配角色与数据表权限。
                </p>
              </div>
            ) : null}

            <button
              type="button"
              onClick={onOpenPermissions}
              className="mb-4 inline-flex items-center gap-1.5 rounded-full border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3.5 py-1 text-xs font-medium text-[var(--text-secondary)] shadow-2xs transition hover:border-[var(--accent-primary)]/40 hover:text-[var(--accent-primary)]"
            >
              <ShieldCheck className="h-3.5 w-3.5 text-[var(--accent-primary)]" />
              <span>
                当前范围：{user.dept_id || "未分配部门"} · 授权{" "}
                <strong className="tabular-nums text-[var(--text-primary)]">
                  {user.table_grants_summary.length}
                </strong>{" "}
                张表 · RLS 实时生效
              </span>
            </button>

            <h1 className="text-2xl font-semibold tracking-tight text-[var(--text-primary)]">
              今天想分析哪组业务数据？
            </h1>
            <p className="mt-1.5 text-sm text-[var(--text-secondary)]">
              所有查询均经只读 SQL 护栏、行级权限自动改写与 0-Token 数值核验
            </p>
          </div>

          {/* Centered Composer Card */}
          <div className="dp-card rounded-2xl p-4">
            <textarea
              rows={3}
              value={input}
              onChange={(e) => setInput(e.target.value)}
              onKeyDown={handleKeyDown}
              placeholder="输入业务问题，例如：统计近 14 天各渠道广告花费与 ROAS 变化趋势..."
              className="w-full resize-none bg-transparent text-sm leading-relaxed text-[var(--text-primary)] outline-none placeholder:text-[var(--text-muted)]"
            />
            <div className="mt-3 flex flex-wrap items-center justify-between gap-2 border-t border-[var(--border-hairline)] pt-3">
              {modeSelector}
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

          {/* Starter Prompt Chips */}
          {starterPrompts.length > 0 ? (
            <div className="space-y-2">
              <div className="text-xs font-medium text-[var(--text-muted)]">推荐分析问题</div>
              <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                {starterPrompts.map((prompt) => (
                  <button
                    key={prompt}
                    type="button"
                    onClick={() => void onSendQuestion(prompt, selectedMode)}
                    className="group flex items-start justify-between gap-2 rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3.5 py-2.5 text-left text-xs leading-relaxed text-[var(--text-secondary)] transition hover:border-[var(--accent-primary)]/50 hover:bg-[var(--accent-soft)]/40 hover:text-[var(--text-primary)]"
                  >
                    <span>{prompt}</span>
                    <ArrowRight className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[var(--text-muted)] transition group-hover:translate-x-0.5 group-hover:text-[var(--accent-primary)]" />
                  </button>
                ))}
              </div>
            </div>
          ) : null}

          {/* Collapsible Catalog Summary Quick Preview */}
          <div className="dp-card overflow-hidden rounded-2xl">
            <button
              type="button"
              onClick={() => setCatalogExpanded((prev) => !prev)}
              className="flex w-full items-center justify-between px-4 py-3 text-left text-xs font-medium text-[var(--text-secondary)] transition hover:bg-[var(--bg-canvas)]"
            >
              <span className="inline-flex items-center gap-2">
                <BookOpen className="h-4 w-4 text-[var(--accent-primary)]" />
                <span>
                  可查数据目录（<span className="tabular-nums">{tableCount}</span> 张表 ·{" "}
                  <span className="tabular-nums">{metricCount}</span> 个认证指标）
                </span>
              </span>
              {catalogExpanded ? (
                <ChevronDown className="h-4 w-4 text-[var(--text-muted)]" />
              ) : (
                <ChevronRight className="h-4 w-4 text-[var(--text-muted)]" />
              )}
            </button>

            {catalogExpanded ? (
              <div className="grid grid-cols-1 gap-4 border-t border-[var(--border-hairline)] bg-[var(--bg-canvas)] p-4 sm:grid-cols-2">
                <div>
                  <div className="mb-2 text-[11px] font-semibold text-[var(--text-secondary)]">
                    已授权数据表
                  </div>
                  {catalog && catalog.tables.length > 0 ? (
                    <ul className="space-y-2">
                      {catalog.tables.map((tbl) => (
                        <li
                          key={tbl.table_fqn}
                          className="rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] p-2.5 text-xs"
                        >
                          <div className="flex items-center justify-between gap-2">
                            <span className="inline-flex items-center gap-1.5 font-medium text-[var(--text-primary)]">
                              <Database className="h-3 w-3 text-[var(--accent-primary)]" />
                              {tbl.display_name || tbl.table_fqn}
                            </span>
                            <span className="rounded bg-[var(--bg-subtle)] px-1.5 py-0.5 font-mono text-[10px] text-[var(--text-muted)]">
                              {tbl.dialect}
                            </span>
                          </div>
                          <div className="mt-0.5 font-mono text-[10px] text-[var(--text-muted)]">
                            {tbl.table_fqn}
                          </div>
                          {tbl.description ? (
                            <div className="mt-1 text-[11px] text-[var(--text-secondary)]">
                              {tbl.description}
                            </div>
                          ) : null}
                        </li>
                      ))}
                    </ul>
                  ) : (
                    <div className="text-xs text-[var(--text-muted)]">暂无可展示数据表信息。</div>
                  )}
                </div>

                <div>
                  <div className="mb-2 text-[11px] font-semibold text-[var(--text-secondary)]">
                    认证业务指标
                  </div>
                  {catalog && catalog.metrics.length > 0 ? (
                    <ul className="space-y-2">
                      {catalog.metrics.map((metric) => (
                        <li
                          key={metric.name}
                          className="rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] p-2.5 text-xs"
                        >
                          <div className="flex items-center justify-between gap-2">
                            <span className="font-medium text-[var(--text-primary)]">
                              {metric.display_name || metric.name}
                            </span>
                            {metric.additivity ? (
                              <span className="rounded bg-[var(--accent-soft)] px-1.5 py-0.5 font-mono text-[10px] text-[var(--accent-primary)]">
                                {metric.additivity}
                              </span>
                            ) : null}
                          </div>
                          <div className="mt-0.5 font-mono text-[10px] text-[var(--text-muted)]">
                            {metric.name}
                          </div>
                          {metric.description ? (
                            <div className="mt-1 text-[11px] text-[var(--text-secondary)]">
                              {metric.description}
                            </div>
                          ) : null}
                        </li>
                      ))}
                    </ul>
                  ) : (
                    <div className="text-xs text-[var(--text-muted)]">暂无认证指标目录。</div>
                  )}
                </div>
              </div>
            ) : null}
          </div>
        </div>
      </main>
    );
  }

  return (
    <main className="flex h-full min-w-0 flex-1 flex-col bg-[var(--bg-canvas)]">
      {/* Scrollable conversation stream */}
      <div className="min-h-0 flex-1 overflow-y-auto px-4 py-5 sm:px-6">
        <div className="mx-auto max-w-2xl space-y-5">
          {turns.map((turn) => (
            <TurnCard
              key={turn.id}
              turn={turn}
              isActiveInCanvas={canvasOpen && activeCanvasTurnId === turn.id}
              userPreferences={userPreferences}
              onOpenReport={onOpenReport}
              onConfirmPreference={onConfirmPreference}
            />
          ))}

          {/* Live SSE Streaming Turn */}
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
                    <span>
                      {liveStream.error
                        ? "请求中断，可重试"
                        : `正在分析${
                            liveStream.resolvedMode
                              ? `（${liveStream.resolvedMode === "deep" ? "Deep 深度报告" : "Fast 快问"}）`
                              : "..."
                          }`}
                    </span>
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

                {/* Live SSE Timeline */}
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

          {/* Pending HITL Interrupt Card */}
          {pendingInterrupt && !isStreaming ? (
            pendingInterrupt.kind === "outline_interrupt" ? (
              <OutlineInterruptCard
                outline={pendingInterrupt.outline}
                busy={isStreaming}
                onDecide={onResumeOutline}
              />
            ) : (
              <AskUserInterruptCard
                askUser={pendingInterrupt.askUser}
                busy={isStreaming}
                onDecide={onResumeAskUser}
              />
            )
          ) : null}

          <div ref={streamEndRef} />
        </div>
      </div>

      {/* Sticky Bottom Composer */}
      <div className="shrink-0 border-t border-[var(--border-hairline)] bg-[var(--bg-surface)] px-4 py-3 sm:px-6">
        <div className="mx-auto max-w-2xl">
          <div className="rounded-2xl border border-[var(--border-hairline)] bg-[var(--bg-canvas)] p-2.5 focus-within:border-[var(--accent-primary)] focus-within:bg-[var(--bg-surface)]">
            <textarea
              rows={2}
              value={input}
              disabled={isStreaming}
              onChange={(e) => setInput(e.target.value)}
              onKeyDown={handleKeyDown}
              placeholder={
                pendingInterrupt
                  ? "请先处理上方待确认卡片，或输入新问题继续分析..."
                  : "继续追问，或发起新的数据查询..."
              }
              className="w-full resize-none bg-transparent px-1.5 text-sm text-[var(--text-primary)] outline-none placeholder:text-[var(--text-muted)] disabled:opacity-60"
            />
            <div className="mt-2 flex flex-wrap items-center justify-between gap-2">
              {modeSelector}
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
