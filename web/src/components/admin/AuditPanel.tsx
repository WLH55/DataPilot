"use client";

import { useCallback, useEffect, useState } from "react";
import {
  Activity,
  AlertCircle,
  ChevronLeft,
  ChevronRight,
  FileCode2,
  Loader2,
  RefreshCw,
} from "lucide-react";
import { api, ApiError } from "@/lib/api";
import type { AuditTraceItem, SqlAuditLogItem } from "@/lib/types";

const PAGE_SIZE = 20;

export function AuditPanel() {
  const [subTab, setSubTab] = useState<"sql" | "traces">("sql");
  const [decisionFilter, setDecisionFilter] = useState("");
  const [sqlLogs, setSqlLogs] = useState<SqlAuditLogItem[]>([]);
  const [sqlTotal, setSqlTotal] = useState(0);
  const [sqlOffset, setSqlOffset] = useState(0);
  const [expandedSqlId, setExpandedSqlId] = useState<string | null>(null);

  const [traces, setTraces] = useState<AuditTraceItem[]>([]);
  const [tracesTotal, setTracesTotal] = useState(0);
  const [tracesOffset, setTracesOffset] = useState(0);
  const [expandedTraceId, setExpandedTraceId] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      if (subTab === "sql") {
        const res = await api.listAdminSqlAudit({
          decision: decisionFilter || undefined,
          limit: PAGE_SIZE,
          offset: sqlOffset,
        });
        setSqlLogs(res.items);
        setSqlTotal(res.total);
      } else {
        const res = await api.listAdminAuditTraces({
          limit: PAGE_SIZE,
          offset: tracesOffset,
        });
        setTraces(res.items);
        setTracesTotal(res.total);
      }
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "加载审计日志失败。");
    } finally {
      setLoading(false);
    }
  }, [decisionFilter, sqlOffset, subTab, tracesOffset]);

  useEffect(() => {
    void load();
  }, [load]);

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={() => setSubTab("sql")}
            className={`inline-flex items-center gap-1.5 rounded-xl px-3 py-1.5 text-xs font-medium ${
              subTab === "sql"
                ? "bg-[var(--accent-primary)] text-white"
                : "border border-[var(--border-hairline)] bg-[var(--bg-surface)] text-[var(--text-secondary)]"
            }`}
          >
            <FileCode2 className="h-3.5 w-3.5" />
            <span>SQL 护栏与改写审计</span>
          </button>
          <button
            type="button"
            onClick={() => setSubTab("traces")}
            className={`inline-flex items-center gap-1.5 rounded-xl px-3 py-1.5 text-xs font-medium ${
              subTab === "traces"
                ? "bg-[var(--accent-primary)] text-white"
                : "border border-[var(--border-hairline)] bg-[var(--bg-surface)] text-[var(--text-secondary)]"
            }`}
          >
            <Activity className="h-3.5 w-3.5" />
            <span>全链路 Trace 与 Token 账单</span>
          </button>
        </div>

        <div className="flex items-center gap-2">
          {subTab === "sql" ? (
            <select
              value={decisionFilter}
              onChange={(e) => {
                setDecisionFilter(e.target.value);
                setSqlOffset(0);
              }}
              className="rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3 py-1.5 text-xs"
            >
              <option value="">全部裁决</option>
              <option value="allowed">已放行 (allowed)</option>
              <option value="blocked">已拦截 (blocked)</option>
              <option value="error">执行出错 (error)</option>
            </select>
          ) : null}
          <button
            type="button"
            onClick={() => void load()}
            className="inline-flex items-center gap-1 rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3 py-1.5 text-xs text-[var(--text-secondary)] hover:bg-[var(--bg-subtle)]"
          >
            <RefreshCw className="h-3.5 w-3.5" />
            <span>刷新</span>
          </button>
        </div>
      </div>

      {error ? (
        <div className="flex items-center gap-2 rounded-xl border border-red-200 bg-[var(--danger-bg)] px-3.5 py-2.5 text-xs text-red-800">
          <AlertCircle className="h-4 w-4 text-[var(--danger)]" />
          <span>{error}</span>
        </div>
      ) : null}

      {loading ? (
        <div className="flex items-center justify-center py-12 text-xs text-[var(--text-muted)]">
          <Loader2 className="mr-2 h-4 w-4 animate-spin text-[var(--accent-primary)]" />
          <span>加载中...</span>
        </div>
      ) : subTab === "sql" ? (
        <div className="dp-card overflow-hidden rounded-2xl">
          <div className="overflow-x-auto">
            <table className="w-full text-left text-xs">
              <thead className="border-b border-[var(--border-hairline)] bg-[var(--bg-canvas)] text-[11px] text-[var(--text-muted)]">
                <tr>
                  <th className="px-4 py-2.5">时间</th>
                  <th className="px-4 py-2.5">裁决</th>
                  <th className="px-4 py-2.5">引擎</th>
                  <th className="px-4 py-2.5">访问表</th>
                  <th className="px-4 py-2.5">行数 / 耗时</th>
                  <th className="px-4 py-2.5">详情</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[var(--border-hairline)]">
                {sqlLogs.length === 0 ? (
                  <tr>
                    <td colSpan={6} className="px-4 py-8 text-center text-[var(--text-muted)]">
                      暂无 SQL 审计记录
                    </td>
                  </tr>
                ) : (
                  sqlLogs.map((log) => (
                    <tr key={log.id} className="align-top hover:bg-[var(--bg-canvas)]/50">
                      <td className="px-4 py-2.5 font-mono text-[11px] whitespace-nowrap">
                        {log.created_at.slice(0, 19).replace("T", " ")}
                      </td>
                      <td className="px-4 py-2.5">
                        <span
                          className={`rounded px-1.5 py-0.5 text-[10px] font-medium ${
                            log.decision === "allowed"
                              ? "bg-[var(--accent-soft)] text-[var(--accent-primary)]"
                              : "bg-[var(--danger-bg)] text-[var(--danger)]"
                          }`}
                        >
                          {log.decision}
                          {log.rls_rewritten ? " · RLS" : ""}
                        </span>
                      </td>
                      <td className="px-4 py-2.5 font-mono">{log.dialect}</td>
                      <td className="px-4 py-2.5 font-mono text-[11px]">
                        {log.accessed_tables.join(", ") || "—"}
                      </td>
                      <td className="px-4 py-2.5 tabular-nums whitespace-nowrap">
                        {log.row_count ?? "—"} 行 /{" "}
                        {log.elapsed_ms !== null ? `${Math.round(log.elapsed_ms)}ms` : "—"}
                      </td>
                      <td className="px-4 py-2.5">
                        <button
                          type="button"
                          onClick={() =>
                            setExpandedSqlId((cur) => (cur === log.id ? null : log.id))
                          }
                          className="text-[var(--accent-primary)] hover:underline"
                        >
                          {expandedSqlId === log.id ? "收起 SQL" : "查看 SQL"}
                        </button>
                        {expandedSqlId === log.id ? (
                          <div className="mt-2 space-y-2">
                            <pre className="max-w-lg overflow-x-auto whitespace-pre-wrap break-words rounded-lg bg-slate-900 p-2.5 font-mono text-[11px] text-slate-100">
                              {log.raw_sql}
                            </pre>
                            {log.rewritten_sql ? (
                              <pre className="max-w-lg overflow-x-auto whitespace-pre-wrap break-words rounded-lg bg-teal-950 p-2.5 font-mono text-[11px] text-teal-100">
                                {log.rewritten_sql}
                              </pre>
                            ) : null}
                            {log.error_message ? (
                              <div className="text-[11px] text-[var(--danger)]">
                                {log.block_code}: {log.error_message}
                              </div>
                            ) : null}
                          </div>
                        ) : null}
                      </td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
          <div className="flex items-center justify-between border-t border-[var(--border-hairline)] px-4 py-2.5 text-xs text-[var(--text-muted)]">
            <span>共 {sqlTotal} 条</span>
            <div className="flex items-center gap-1.5">
              <button
                type="button"
                disabled={sqlOffset === 0}
                onClick={() => setSqlOffset((o) => Math.max(0, o - PAGE_SIZE))}
                className="rounded-lg border border-[var(--border-hairline)] p-1 disabled:opacity-40"
              >
                <ChevronLeft className="h-4 w-4" />
              </button>
              <button
                type="button"
                disabled={sqlOffset + PAGE_SIZE >= sqlTotal}
                onClick={() => setSqlOffset((o) => o + PAGE_SIZE)}
                className="rounded-lg border border-[var(--border-hairline)] p-1 disabled:opacity-40"
              >
                <ChevronRight className="h-4 w-4" />
              </button>
            </div>
          </div>
        </div>
      ) : (
        <div className="dp-card overflow-hidden rounded-2xl">
          <div className="overflow-x-auto">
            <table className="w-full text-left text-xs">
              <thead className="border-b border-[var(--border-hairline)] bg-[var(--bg-canvas)] text-[11px] text-[var(--text-muted)]">
                <tr>
                  <th className="px-4 py-2.5">时间</th>
                  <th className="px-4 py-2.5">模式 / 状态</th>
                  <th className="px-4 py-2.5">提问内容</th>
                  <th className="px-4 py-2.5">Token / 耗时</th>
                  <th className="px-4 py-2.5">链路明细</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[var(--border-hairline)]">
                {traces.length === 0 ? (
                  <tr>
                    <td colSpan={5} className="px-4 py-8 text-center text-[var(--text-muted)]">
                      暂无 Trace 追踪记录
                    </td>
                  </tr>
                ) : (
                  traces.map((tr) => {
                    const isExpanded = expandedTraceId === tr.trace_id;
                    const spans = tr.spans_json ?? [];
                    return (
                      <tr key={tr.trace_id} className="align-top hover:bg-[var(--bg-canvas)]/50">
                        <td className="px-4 py-2.5 font-mono text-[11px] whitespace-nowrap">
                          {tr.started_at.slice(0, 19).replace("T", " ")}
                        </td>
                        <td className="px-4 py-2.5">
                          <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[10px] font-medium">
                            {tr.mode} · {tr.status}
                          </span>
                        </td>
                        <td className="max-w-md px-4 py-2.5">
                          <div className="truncate">{tr.request_text}</div>
                          {isExpanded ? (
                            <div className="mt-2 space-y-1.5 rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-canvas)] p-2.5">
                              {spans.length === 0 ? (
                                <div className="text-[11px] text-[var(--text-muted)]">
                                  暂无步骤 Span 记录
                                </div>
                              ) : (
                                spans.map((sp, idx) => {
                                  const rawErr =
                                    sp.error_code ??
                                    (typeof sp.attributes?.["datapilot.error_code"] === "string"
                                      ? sp.attributes["datapilot.error_code"]
                                      : undefined);
                                  return (
                                  <div
                                    key={sp.span_id ?? `${tr.trace_id}-${idx}`}
                                    className="flex flex-wrap items-center justify-between gap-2 rounded-lg bg-[var(--bg-surface)] px-2.5 py-1.5 font-mono text-[11px]"
                                  >
                                    <span className="font-medium text-[var(--text-primary)]">
                                      {sp.name || "span"}
                                    </span>
                                    <div className="flex items-center gap-2 tabular-nums">
                                      <span
                                        className={`rounded px-1.5 py-0.5 text-[10px] ${
                                          sp.status === "error"
                                            ? "bg-[var(--danger-bg)] text-[var(--danger)]"
                                            : "bg-[var(--accent-soft)] text-[var(--accent-primary)]"
                                        }`}
                                      >
                                        {sp.status || "ok"}
                                      </span>
                                      {rawErr ? (
                                        <span className="text-[10px] text-[var(--danger)]">
                                          {rawErr}
                                        </span>
                                      ) : null}
                                      <span className="text-[var(--text-secondary)]">
                                        {typeof sp.duration_ms === "number"
                                          ? `${sp.duration_ms.toFixed(1)}ms`
                                          : "—"}
                                      </span>
                                    </div>
                                  </div>
                                  );
                                })
                              )}
                            </div>
                          ) : null}
                        </td>
                        <td className="px-4 py-2.5 tabular-nums whitespace-nowrap">
                          {tr.total_tokens.toLocaleString()} tok / {Math.round(tr.latency_ms)}ms
                        </td>
                        <td className="px-4 py-2.5 whitespace-nowrap">
                          <button
                            type="button"
                            onClick={() =>
                              setExpandedTraceId((cur) =>
                                cur === tr.trace_id ? null : tr.trace_id,
                              )
                            }
                            className="text-[var(--accent-primary)] hover:underline"
                          >
                            {isExpanded ? "收起链路" : `展开 (${spans.length})`}
                          </button>
                        </td>
                      </tr>
                    );
                  })
                )}
              </tbody>
            </table>
          </div>
          <div className="flex items-center justify-between border-t border-[var(--border-hairline)] px-4 py-2.5 text-xs text-[var(--text-muted)]">
            <span>共 {tracesTotal} 条</span>
            <div className="flex items-center gap-1.5">
              <button
                type="button"
                disabled={tracesOffset === 0}
                onClick={() => setTracesOffset((o) => Math.max(0, o - PAGE_SIZE))}
                className="rounded-lg border border-[var(--border-hairline)] p-1 disabled:opacity-40"
              >
                <ChevronLeft className="h-4 w-4" />
              </button>
              <button
                type="button"
                disabled={tracesOffset + PAGE_SIZE >= tracesTotal}
                onClick={() => setTracesOffset((o) => o + PAGE_SIZE)}
                className="rounded-lg border border-[var(--border-hairline)] p-1 disabled:opacity-40"
              >
                <ChevronRight className="h-4 w-4" />
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
