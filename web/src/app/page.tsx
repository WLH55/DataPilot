"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { useRouter } from "next/navigation";
import { Loader2 } from "lucide-react";
import {
  ChatPane,
  type LiveStepItem,
  type LiveStreamState,
} from "@/components/ChatPane";
import { ReportCanvas } from "@/components/ReportCanvas";
import { WorkbenchSidebar } from "@/components/WorkbenchSidebar";
import { api, ApiError } from "@/lib/api";
import type {
  AuthUser,
  CatalogSummary,
  ChartBlockPayload,
  ChatSessionSummary,
  ChatTurnRecord,
  SqlExecutionEventPayload,
  SseEvent,
  TurnStatus,
} from "@/lib/types";

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function unwrapPayload(data: Record<string, unknown>): Record<string, unknown> {
  return isRecord(data.payload) ? data.payload : data;
}

function makeStep(
  event: string,
  label: string,
  detail?: string,
  status: LiveStepItem["status"] = "done",
): LiveStepItem {
  return {
    id: `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
    event,
    label,
    detail,
    status,
  };
}

function parseSqlPayload(raw: Record<string, unknown>): SqlExecutionEventPayload | null {
  const p = unwrapPayload(raw);
  if (typeof p.raw_sql !== "string" || typeof p.engine !== "string") {
    return null;
  }
  return {
    tool_name: p.tool_name === "run_duckdb_sql" ? "run_duckdb_sql" : "run_warehouse_sql",
    datasource_id: typeof p.datasource_id === "string" ? p.datasource_id : null,
    engine: p.engine,
    raw_sql: p.raw_sql,
    executed_sql: typeof p.executed_sql === "string" ? p.executed_sql : null,
    rls_applied: Boolean(p.rls_applied),
    obj_id: typeof p.obj_id === "string" ? p.obj_id : null,
    row_count: typeof p.row_count === "number" ? p.row_count : null,
    elapsed_ms: typeof p.elapsed_ms === "number" ? p.elapsed_ms : null,
    upstream_ids: Array.isArray(p.upstream_ids)
      ? p.upstream_ids.filter((x): x is string => typeof x === "string")
      : [],
    decision:
      p.decision === "blocked" ||
      p.decision === "blocked_fail_closed" ||
      p.decision === "blocked_recoverable" ||
      p.decision === "error"
        ? p.decision
        : "allowed",
    error_code: typeof p.error_code === "string" ? p.error_code : null,
  };
}

function parseChartPayload(raw: Record<string, unknown>): ChartBlockPayload | null {
  const p = unwrapPayload(raw);
  if (!isRecord(p.spec) || !Array.isArray(p.eligible_chart_types)) {
    return null;
  }
  return p as unknown as ChartBlockPayload;
}

function updateUrlSessionParam(sessionId: string | null) {
  if (typeof window === "undefined") return;
  const url = new URL(window.location.href);
  if (sessionId) {
    url.searchParams.set("session", sessionId);
  } else {
    url.searchParams.delete("session");
  }
  window.history.replaceState(null, "", url.toString());
}

export default function WorkbenchPage() {
  const router = useRouter();

  const [bootLoading, setBootLoading] = useState(true);
  const [user, setUser] = useState<AuthUser | null>(null);
  const [sessions, setSessions] = useState<ChatSessionSummary[]>([]);
  const [catalog, setCatalog] = useState<CatalogSummary | null>(null);

  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const [permissionsModalOpen, setPermissionsModalOpen] = useState(false);

  const [activeSessionId, setActiveSessionId] = useState<string | null>(null);
  const [turns, setTurns] = useState<ChatTurnRecord[]>([]);
  const [liveStream, setLiveStream] = useState<LiveStreamState | null>(null);

  const [canvasTurn, setCanvasTurn] = useState<ChatTurnRecord | null>(null);
  const [canvasFullscreen, setCanvasFullscreen] = useState(false);
  const [chatSplitRatio, setChatSplitRatio] = useState(44);
  const [newChatSeq, setNewChatSeq] = useState(0);

  const streamAbortRef = useRef<AbortController | null>(null);
  const splitContainerRef = useRef<HTMLDivElement | null>(null);
  const draggingSplitRef = useRef(false);

  const refreshSessions = useCallback(async () => {
    const sessRes = await api.listSessions({ limit: 50 }).catch(() => null);
    if (sessRes) {
      setSessions(sessRes.items);
    }
  }, []);

  const loadSessionById = useCallback(async (sessionId: string) => {
    const detail = await api.getSession(sessionId);
    setActiveSessionId(detail.session_id);
    updateUrlSessionParam(detail.session_id);
    setTurns(detail.turns ?? []);

    const latestReportTurn = [...(detail.turns ?? [])]
      .reverse()
      .find((t) => t.is_report || t.chart_blocks.length > 0);
    if (latestReportTurn) {
      setCanvasTurn(latestReportTurn);
    } else {
      setCanvasTurn(null);
      setCanvasFullscreen(false);
    }
  }, []);

  useEffect(() => {
    let active = true;
    const controller = new AbortController();

    async function bootstrap() {
      try {
        const me = await api.getMe(controller.signal);
        if (!active) return;
        if (me.status !== "active") {
          router.replace("/login");
          return;
        }
        setUser(me);

        const [sessRes, catRes] = await Promise.allSettled([
          api.listSessions({ limit: 50, signal: controller.signal }),
          api.getCatalogSummary(controller.signal),
        ]);
        if (!active) return;

        if (sessRes.status === "fulfilled") setSessions(sessRes.value.items);
        if (catRes.status === "fulfilled") setCatalog(catRes.value);

        const urlSessionId =
          typeof window !== "undefined"
            ? new URLSearchParams(window.location.search).get("session")
            : null;
        if (urlSessionId) {
          try {
            await loadSessionById(urlSessionId);
          } catch {
            updateUrlSessionParam(null);
          }
        }
      } catch {
        if (!active) return;
        router.replace("/login");
      } finally {
        if (active) {
          setBootLoading(false);
        }
      }
    }

    void bootstrap();
    return () => {
      active = false;
      controller.abort();
    };
  }, [loadSessionById, router]);

  useEffect(() => {
    function handlePointerMove(e: PointerEvent) {
      if (!draggingSplitRef.current || !splitContainerRef.current) return;
      const rect = splitContainerRef.current.getBoundingClientRect();
      if (rect.width <= 0) return;
      const pct = ((e.clientX - rect.left) / rect.width) * 100;
      setChatSplitRatio(Math.min(62, Math.max(30, pct)));
    }
    function handlePointerUp() {
      if (draggingSplitRef.current) {
        draggingSplitRef.current = false;
        document.body.style.cursor = "";
        document.body.style.userSelect = "";
      }
    }
    window.addEventListener("pointermove", handlePointerMove);
    window.addEventListener("pointerup", handlePointerUp);
    return () => {
      window.removeEventListener("pointermove", handlePointerMove);
      window.removeEventListener("pointerup", handlePointerUp);
    };
  }, []);

  function startSplitDrag() {
    draggingSplitRef.current = true;
    document.body.style.cursor = "col-resize";
    document.body.style.userSelect = "none";
  }

  function handleNewChat() {
    streamAbortRef.current?.abort();
    streamAbortRef.current = null;
    setLiveStream(null);
    setActiveSessionId(null);
    updateUrlSessionParam(null);
    setTurns([]);
    setCanvasTurn(null);
    setCanvasFullscreen(false);
    setNewChatSeq((seq) => seq + 1);
  }

  async function handleSelectSession(sessionId: string) {
    streamAbortRef.current?.abort();
    streamAbortRef.current = null;
    setLiveStream(null);
    try {
      await loadSessionById(sessionId);
    } catch {
      // Keep current state if fetch fails.
    }
  }

  async function handleDeleteSession(sessionId: string) {
    await api.deleteSession(sessionId);
    setSessions((prev) => prev.filter((s) => s.session_id !== sessionId));
    if (activeSessionId === sessionId) {
      handleNewChat();
    }
  }

  async function handleLogout() {
    streamAbortRef.current?.abort();
    try {
      await api.logout();
    } catch {
      // Redirect even if cookie already cleared.
    }
    router.replace("/login");
  }

  const handleSendQuestion = useCallback(
    async (question: string) => {
      streamAbortRef.current?.abort();
      const controller = new AbortController();
      streamAbortRef.current = controller;

      let currentSessionId = activeSessionId;
      const collectedSql: SqlExecutionEventPayload[] = [];
      const collectedCharts: ChartBlockPayload[] = [];
      let finalAnswer = "";
      let finalStatus: TurnStatus = "ok";
      let savedTurnFromEvent: ChatTurnRecord | null = null;
      let savedTurnId: string | null = null;
      const startedAt = Date.now();

      setLiveStream({
        question,
        steps: [makeStep("init", "已连接分析引擎，正在检索语义目录与权限范围", undefined, "running")],
        sqlEvents: [],
        chartBlocks: [],
        error: null,
      });

      const appendStep = (step: LiveStepItem) => {
        setLiveStream((prev) => {
          if (!prev) return prev;
          const settled = prev.steps.map((s) =>
            s.status === "running" ? { ...s, status: "done" as const } : s,
          );
          return { ...prev, steps: [...settled, step] };
        });
      };

      const handleEvent = (evt: SseEvent) => {
        const data = evt.data;
        const p = unwrapPayload(data);

        if (typeof data.session_id === "string" && data.session_id) {
          currentSessionId = data.session_id;
          setActiveSessionId(data.session_id);
          updateUrlSessionParam(data.session_id);
        } else if (typeof p.session_id === "string" && p.session_id) {
          currentSessionId = p.session_id;
          setActiveSessionId(p.session_id);
          updateUrlSessionParam(p.session_id);
        }

        switch (evt.event) {
          case "session_ready":
            appendStep(makeStep(evt.event, "会话就绪", "实时权限与上下文已载入", "done"));
            break;

          case "step_started": {
            const stepNum = typeof p.step === "number" ? p.step : undefined;
            const maxSteps = typeof p.max_steps === "number" ? p.max_steps : undefined;
            appendStep(
              makeStep(
                evt.event,
                stepNum ? `正在执行分析步骤 ${stepNum}${maxSteps ? ` / ${maxSteps}` : ""}` : "执行推理步骤",
                undefined,
                "running",
              ),
            );
            break;
          }

          case "tool_called": {
            const toolName = typeof p.tool_name === "string" ? p.tool_name : "tool";
            const ok = p.ok !== false;
            appendStep(
              makeStep(
                evt.event,
                `调用工具：${toolName}`,
                ok ? undefined : typeof p.error_code === "string" ? p.error_code : "执行重试",
                ok ? "done" : "warn",
              ),
            );
            break;
          }

          case "sql_executed": {
            const sqlEvt = parseSqlPayload(data);
            if (sqlEvt) {
              collectedSql.push(sqlEvt);
              setLiveStream((prev) =>
                prev ? { ...prev, sqlEvents: [...collectedSql] } : prev,
              );
              const detailParts = [
                sqlEvt.engine,
                sqlEvt.rls_applied ? "RLS 已注入" : null,
                sqlEvt.row_count !== null && sqlEvt.row_count !== undefined
                  ? `${sqlEvt.row_count} 行`
                  : null,
                sqlEvt.elapsed_ms ? `${Math.round(sqlEvt.elapsed_ms)}ms` : null,
              ].filter(Boolean);
              appendStep(
                makeStep(
                  evt.event,
                  sqlEvt.decision === "allowed" ? "SQL 查询完成" : "SQL 护栏拦截",
                  detailParts.join(" · "),
                  sqlEvt.decision === "allowed" ? "done" : "warn",
                ),
              );
            }
            break;
          }

          case "chart_block": {
            const block = parseChartPayload(data);
            if (block) {
              collectedCharts.push(block);
              setLiveStream((prev) =>
                prev ? { ...prev, chartBlocks: [...collectedCharts] } : prev,
              );
              appendStep(makeStep(evt.event, `已生成图表：${block.spec.title}`, block.spec.obj_id, "done"));
              setCanvasTurn({
                id: `live-${startedAt}`,
                session_id: currentSessionId ?? "pending",
                turn_index: turns.length + 1,
                trace_id: typeof data.trace_id === "string" ? data.trace_id : "",
                question,
                status: "ok",
                summary_text: "",
                report_markdown: finalAnswer,
                is_report: true,
                report_title: block.spec.title || question,
                sql_events: [...collectedSql],
                chart_blocks: [...collectedCharts],
                active_obj_ids: collectedCharts.map((c) => c.spec.obj_id),
                created_at: new Date().toISOString(),
              });
            }
            break;
          }

          case "final_report": {
            if (typeof p.answer_text === "string") finalAnswer = p.answer_text;
            if (p.status === "ok" || p.status === "refused" || p.status === "error") {
              finalStatus = p.status;
            }
            if (collectedCharts.length > 0) {
              setCanvasTurn((prev) =>
                prev
                  ? {
                      ...prev,
                      status: finalStatus,
                      report_markdown: finalAnswer,
                      summary_text: finalAnswer,
                    }
                  : prev,
              );
            }
            appendStep(makeStep(evt.event, "分析结论已就绪", undefined, "done"));
            break;
          }

          case "turn_saved": {
            if (isRecord(data.turn) && typeof data.turn.id === "string") {
              savedTurnFromEvent = data.turn as unknown as ChatTurnRecord;
            }
            if (typeof data.turn_id === "string") {
              savedTurnId = data.turn_id;
            } else if (typeof p.turn_id === "string") {
              savedTurnId = p.turn_id;
            }
            break;
          }

          case "error": {
            const msg =
              typeof p.message === "string"
                ? p.message
                : typeof data.message === "string"
                  ? data.message
                  : "分析执行过程中出现错误";
            setLiveStream((prev) => (prev ? { ...prev, error: msg } : prev));
            appendStep(makeStep(evt.event, "执行错误", msg, "error"));
            break;
          }
        }
      };

      try {
        await api.streamChat(
          { session_id: activeSessionId ?? undefined, question },
          handleEvent,
          controller.signal,
        );

        if (currentSessionId) {
          try {
            const detail = await api.getSession(currentSessionId);
            setTurns(detail.turns ?? []);
            const newest =
              (savedTurnId ? detail.turns.find((t) => t.id === savedTurnId) : null) ??
              detail.turns[detail.turns.length - 1] ??
              savedTurnFromEvent;
            if (newest && (newest.is_report || newest.chart_blocks.length > 0)) {
              setCanvasTurn(newest);
            }
            setLiveStream(null);
            await refreshSessions();
            return;
          } catch {
            // Fall through to local turn synthesis if session reload fails.
          }
        }

        const fallbackTurn: ChatTurnRecord = savedTurnFromEvent ?? {
          id: savedTurnId ?? `turn-${Date.now()}`,
          session_id: currentSessionId ?? "local",
          turn_index: turns.length + 1,
          trace_id: "",
          question,
          status: finalStatus,
          summary_text: finalAnswer,
          report_markdown: finalAnswer,
          is_report: collectedCharts.length > 0,
          report_title: collectedCharts[0]?.spec.title || question,
          sql_events: collectedSql,
          chart_blocks: collectedCharts,
          active_obj_ids: collectedCharts.map((c) => c.spec.obj_id),
          latency_ms: Date.now() - startedAt,
          created_at: new Date().toISOString(),
        };

        setTurns((prev) => [...prev, fallbackTurn]);
        if (fallbackTurn.is_report || fallbackTurn.chart_blocks.length > 0) {
          setCanvasTurn(fallbackTurn);
        }
        setLiveStream(null);
        await refreshSessions();
      } catch (err) {
        if (controller.signal.aborted) {
          setLiveStream(null);
          return;
        }
        const msg = err instanceof ApiError ? err.message : "连接分析服务失败，请稍后重试。";
        setLiveStream((prev) => (prev ? { ...prev, error: msg } : prev));
      } finally {
        if (streamAbortRef.current === controller) {
          streamAbortRef.current = null;
        }
      }
    },
    [activeSessionId, refreshSessions, turns.length],
  );

  function handleCancelStream() {
    streamAbortRef.current?.abort();
    streamAbortRef.current = null;
    setLiveStream(null);
  }

  if (bootLoading) {
    return (
      <div className="flex h-screen items-center justify-center bg-[var(--bg-canvas)] text-sm text-[var(--text-muted)]">
        <Loader2 className="mr-2 h-4 w-4 animate-spin text-[var(--accent-primary)]" />
        <span>正在初始化工作台与实时权限...</span>
      </div>
    );
  }

  if (!user) {
    return null;
  }

  const canvasOpen = Boolean(canvasTurn);

  return (
    <div className="flex h-screen w-screen overflow-hidden bg-[var(--bg-canvas)]">
      {!canvasFullscreen ? (
        <WorkbenchSidebar
          user={user}
          sessions={sessions}
          activeSessionId={activeSessionId}
          collapsed={sidebarCollapsed}
          onToggleCollapse={() => setSidebarCollapsed((c) => !c)}
          onNewChat={handleNewChat}
          onSelectSession={(id) => void handleSelectSession(id)}
          onDeleteSession={handleDeleteSession}
          onLogout={handleLogout}
          permissionsModalOpen={permissionsModalOpen}
          onPermissionsModalOpenChange={setPermissionsModalOpen}
        />
      ) : null}

      <div ref={splitContainerRef} className="flex min-w-0 flex-1 overflow-hidden">
        {!canvasFullscreen ? (
          <div
            className="flex min-w-0 flex-col"
            style={
              canvasOpen
                ? { width: `${chatSplitRatio}%`, minWidth: 320 }
                : { flex: "1 1 0%" }
            }
          >
            <ChatPane
              user={user}
              turns={turns}
              liveStream={liveStream}
              catalog={catalog}
              canvasOpen={canvasOpen}
              activeCanvasTurnId={canvasTurn?.id ?? null}
              onSendQuestion={handleSendQuestion}
              onCancelStream={handleCancelStream}
              onOpenReport={(t) => setCanvasTurn(t)}
              onOpenPermissions={() => setPermissionsModalOpen(true)}
              newChatSeq={newChatSeq}
            />
          </div>
        ) : null}

        {canvasOpen && canvasTurn ? (
          <>
            {!canvasFullscreen ? (
              <div
                role="separator"
                aria-orientation="vertical"
                aria-label="拖动调整对话与画布宽度"
                onPointerDown={startSplitDrag}
                className="group relative flex w-1.5 shrink-0 cursor-col-resize items-center justify-center bg-[var(--border-hairline)]/60 transition hover:bg-[var(--accent-primary)]/40"
              >
                <div className="h-8 w-0.5 rounded-full bg-[var(--border-strong)] group-hover:bg-[var(--accent-primary)]" />
              </div>
            ) : null}

            <div className="min-w-0 flex-1 overflow-hidden">
              <ReportCanvas
                turn={canvasTurn}
                fullscreen={canvasFullscreen}
                onToggleFullscreen={() => setCanvasFullscreen((f) => !f)}
                onClose={() => {
                  setCanvasTurn(null);
                  setCanvasFullscreen(false);
                }}
              />
            </div>
          </>
        ) : null}
      </div>
    </div>
  );
}
