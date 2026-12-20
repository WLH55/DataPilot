"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { useRouter } from "next/navigation";
import { Loader2 } from "lucide-react";
import {
  ChatPane,
  normalizePendingInterrupt,
  type LiveStepItem,
  type LiveStreamState,
  type NormalizedPendingInterrupt,
} from "@/components/ChatPane";
import { DepartmentSwitcherModal } from "@/components/DepartmentSwitcherModal";
import { ReportCanvas } from "@/components/ReportCanvas";
import { WorkbenchSidebar } from "@/components/WorkbenchSidebar";
import { api, ApiError } from "@/lib/api";
import type {
  AskUserDecision,
  AuthUser,
  CatalogSummary,
  ChartBlockPayload,
  ChatSessionSummary,
  ChatTurnRecord,
  OutlineDecision,
  PendingInterrupt,
  PreferencesResponse,
  ProvenanceEntry,
  ReportSummary,
  RequestedMode,
  ResolvedMode,
  SqlExecutionEventPayload,
  SseEvent,
  TurnStatus,
  JudgeStatus,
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
  const [reports, setReports] = useState<ReportSummary[]>([]);
  const [preferences, setPreferences] = useState<PreferencesResponse | null>(null);
  const [catalog, setCatalog] = useState<CatalogSummary | null>(null);

  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const [permissionsModalOpen, setPermissionsModalOpen] = useState(false);
  const [deptModalOpen, setDeptModalOpen] = useState(false);

  const [activeSessionId, setActiveSessionId] = useState<string | null>(null);
  const [turns, setTurns] = useState<ChatTurnRecord[]>([]);
  const [selectedMode, setSelectedMode] = useState<RequestedMode>("auto");
  const [liveStream, setLiveStream] = useState<LiveStreamState | null>(null);
  const [pendingInterrupt, setPendingInterrupt] = useState<NormalizedPendingInterrupt | null>(null);

  const [canvasTurn, setCanvasTurn] = useState<ChatTurnRecord | null>(null);
  const [canvasFullscreen, setCanvasFullscreen] = useState(false);
  const [chatSplitRatio, setChatSplitRatio] = useState(44); // percentage of split area

  const streamAbortRef = useRef<AbortController | null>(null);
  const splitContainerRef = useRef<HTMLDivElement | null>(null);
  const draggingSplitRef = useRef(false);
  const activeSessionIdRef = useRef<string | null>(activeSessionId);
  activeSessionIdRef.current = activeSessionId;

  const refreshSidebarData = useCallback(async () => {
    const [sessRes, repRes, prefRes] = await Promise.allSettled([
      api.listSessions({ limit: 50 }),
      api.listReports({ limit: 50 }),
      api.listPreferences(),
    ]);
    if (sessRes.status === "fulfilled") {
      setSessions(sessRes.value.items);
    }
    if (repRes.status === "fulfilled") {
      setReports(repRes.value.items);
    }
    if (prefRes.status === "fulfilled") {
      setPreferences(prefRes.value);
    }
  }, []);

  const loadSessionById = useCallback(async (sessionId: string) => {
    const detail = await api.getSession(sessionId);
    setActiveSessionId(detail.session_id);
    updateUrlSessionParam(detail.session_id);
    setTurns(detail.turns ?? []);
    setPendingInterrupt(normalizePendingInterrupt(detail.pending_interrupt));
    if (detail.last_mode) {
      setSelectedMode(detail.last_mode);
    }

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

  // Boot: verify auth and load initial workbench context.
  useEffect(() => {
    let active = true;
    const controller = new AbortController();

    async function bootstrap() {
      try {
        const me = await api.getMe(controller.signal);
        if (!active) return;
        if (me.status === "pending_approval") {
          router.replace("/pending");
          return;
        }
        if (me.status !== "active") {
          router.replace("/login");
          return;
        }
        setUser(me);

        const [sessRes, repRes, prefRes, catRes] = await Promise.allSettled([
          api.listSessions({ limit: 50, signal: controller.signal }),
          api.listReports({ limit: 50, signal: controller.signal }),
          api.listPreferences(controller.signal),
          api.getCatalogSummary(controller.signal),
        ]);
        if (!active) return;

        const loadedSessions = sessRes.status === "fulfilled" ? sessRes.value.items : [];
        setSessions(loadedSessions);
        if (repRes.status === "fulfilled") setReports(repRes.value.items);
        if (prefRes.status === "fulfilled") setPreferences(prefRes.value);
        if (catRes.status === "fulfilled") setCatalog(catRes.value);

        // Restore session from URL (?session=...) or any interrupted session after page refresh.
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
      } catch (err) {
        if (!active) return;
        if (err instanceof ApiError && err.status === 401) {
          try {
            const setup = await api.getSetupStatus(controller.signal);
            if (!active) return;
            if (setup.needs_setup) {
              router.replace("/setup");
              return;
            }
          } catch {
            // Fall back to login when setup check fails.
          }
          router.replace("/login");
          return;
        }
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

  // Split divider drag handlers.
  useEffect(() => {
    function handlePointerMove(e: PointerEvent) {
      if (!draggingSplitRef.current || !splitContainerRef.current) return;
      const rect = splitContainerRef.current.getBoundingClientRect();
      if (rect.width <= 0) return;
      const pct = ((e.clientX - rect.left) / rect.width) * 100;
      const clamped = Math.min(62, Math.max(30, pct));
      setChatSplitRatio(clamped);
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
    setPendingInterrupt(null);
    setCanvasTurn(null);
    setCanvasFullscreen(false);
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
    const repRes = await api.listReports({ limit: 50 }).catch(() => null);
    if (repRes) setReports(repRes.items);
  }

  async function handleSelectReport(report: ReportSummary) {
    try {
      const fullTurn = await api.getReport(report.turn_id);
      setCanvasTurn(fullTurn);
      if (report.session_id && report.session_id !== activeSessionId) {
        try {
          const detail = await api.getSession(report.session_id);
          setActiveSessionId(detail.session_id);
          updateUrlSessionParam(detail.session_id);
          setTurns(detail.turns ?? []);
          setPendingInterrupt(normalizePendingInterrupt(detail.pending_interrupt));
        } catch {
          // Even if session cannot be loaded, keep the report open in the canvas.
        }
      }
    } catch {
      // Ignore transient error.
    }
  }

  async function handleConfirmPreference(id: string) {
    await api.confirmPreference(id);
    const updated = await api.listPreferences();
    setPreferences(updated);
  }

  async function handleDeactivatePreference(id: string) {
    await api.deactivatePreference(id);
    const updated = await api.listPreferences();
    setPreferences(updated);
  }

  async function handleDeletePreference(id: string) {
    await api.deletePreference(id);
    const updated = await api.listPreferences();
    setPreferences(updated);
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

  const runSseLifecycle = useCallback(
    async (
      question: string,
      requestedMode: RequestedMode,
      runner: (onEvent: (evt: SseEvent) => void, signal: AbortSignal) => Promise<void>,
      options?: { restoreInterruptOnError?: NormalizedPendingInterrupt | null },
    ) => {
      streamAbortRef.current?.abort();
      const controller = new AbortController();
      streamAbortRef.current = controller;
      const prevInterrupt = options?.restoreInterruptOnError ?? null;
      setPendingInterrupt(null);

      let currentSessionId = activeSessionId;
      let resolvedMode: ResolvedMode = requestedMode === "deep" ? "deep" : "fast";
      const collectedSql: SqlExecutionEventPayload[] = [];
      const collectedCharts: ChartBlockPayload[] = [];
      let finalAnswer = "";
      let finalStatus: TurnStatus = "ok";
      let finalJudgeStatus: JudgeStatus = "skipped";
      let finalRiskBanner: string | null = null;
      let savedTurnFromEvent: ChatTurnRecord | null = null;
      let savedTurnId: string | null = null;
      let savedProvenance: ProvenanceEntry[] = [];
      let interrupted = false;
      const startedAt = Date.now();

      setLiveStream({
        question,
        requestedMode,
        resolvedMode: null,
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

          case "mode_selected": {
            const modeVal = p.resolved_mode ?? p.mode;
            resolvedMode = modeVal === "deep" ? "deep" : "fast";
            const reason = typeof p.reason === "string" ? p.reason : undefined;
            setLiveStream((prev) => (prev ? { ...prev, resolvedMode } : prev));
            appendStep(
              makeStep(
                evt.event,
                `已选定模式：${resolvedMode === "deep" ? "Deep 深度报告" : "Fast 快问"}`,
                reason,
                "done",
              ),
            );
            break;
          }

          case "answerable_checked": {
            const ok = Boolean(p.answerable);
            const cov = typeof p.coverage === "number" ? `${Math.round(p.coverage * 100)}%` : "";
            appendStep(
              makeStep(
                evt.event,
                ok ? "语义与权限可回答性校验通过" : "检测到超出授权或语义边界",
                cov ? `语义覆盖度 ${cov}` : undefined,
                ok ? "done" : "warn",
              ),
            );
            break;
          }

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
              // Smoothly open right Interactive Report Canvas as soon as the first chart arrives!
              setCanvasTurn({
                id: `live-${startedAt}`,
                session_id: currentSessionId ?? "pending",
                turn_index: turns.length + 1,
                trace_id: typeof data.trace_id === "string" ? data.trace_id : "",
                question,
                requested_mode: requestedMode,
                resolved_mode: resolvedMode,
                status: "ok",
                summary_text: "",
                report_markdown: finalAnswer,
                is_report: true,
                report_title: block.spec.title || question,
                judge_status: finalJudgeStatus,
                risk_banner: finalRiskBanner,
                sql_events: [...collectedSql],
                chart_blocks: [...collectedCharts],
                provenance: [],
                proposed_preferences: [],
                active_obj_ids: collectedCharts.map((c) => c.spec.obj_id),
                created_at: new Date().toISOString(),
              });
            }
            break;
          }

          case "compaction_applied":
            appendStep(makeStep(evt.event, "上下文已自动压缩保护", undefined, "done"));
            break;

          case "verification_status": {
            const passed = Boolean(p.grounding_passed);
            appendStep(
              makeStep(
                evt.event,
                passed ? "0-Token 数值核验通过" : "已完成数值复核校正",
                undefined,
                passed ? "done" : "warn",
              ),
            );
            break;
          }

          case "outline_interrupt": {
            const normalized = normalizePendingInterrupt({
              kind: "outline_interrupt",
              payload: p,
              outline: isRecord(p.outline) ? (p.outline as unknown as PendingInterrupt["outline"]) : undefined,
            });
            if (normalized) {
              interrupted = true;
              setPendingInterrupt(normalized);
              appendStep(makeStep(evt.event, "分析大纲已生成，等待您的确认", undefined, "done"));
            }
            break;
          }

          case "ask_user_interrupt": {
            const normalized = normalizePendingInterrupt({
              kind: "ask_user_interrupt",
              payload: p,
            });
            if (normalized) {
              interrupted = true;
              setPendingInterrupt(normalized);
              appendStep(makeStep(evt.event, "需要补充澄清后继续分析", undefined, "done"));
            }
            break;
          }

          case "final_report": {
            if (typeof p.answer_text === "string") finalAnswer = p.answer_text;
            if (
              p.status === "ok" ||
              p.status === "refused" ||
              p.status === "interrupted" ||
              p.status === "cancelled" ||
              p.status === "error"
            ) {
              finalStatus = p.status;
            }
            if (
              p.judge_status === "skipped" ||
              p.judge_status === "passed" ||
              p.judge_status === "revised_passed" ||
              p.judge_status === "residual_warning" ||
              p.judge_status === "unavailable"
            ) {
              finalJudgeStatus = p.judge_status;
            }
            if (typeof p.risk_banner === "string" && p.risk_banner.trim()) {
              finalRiskBanner = p.risk_banner;
            }
            if (collectedCharts.length > 0 || resolvedMode === "deep") {
              setCanvasTurn((prev) =>
                prev
                  ? {
                      ...prev,
                      status: finalStatus,
                      report_markdown: finalAnswer,
                      summary_text: finalAnswer,
                      judge_status: finalJudgeStatus,
                      risk_banner: finalRiskBanner,
                    }
                  : prev,
              );
            }
            appendStep(makeStep(evt.event, "核验结论已就绪", undefined, "done"));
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
            if (Array.isArray(data.provenance)) {
              savedProvenance = data.provenance as ProvenanceEntry[];
            } else if (Array.isArray(p.provenance)) {
              savedProvenance = p.provenance as ProvenanceEntry[];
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
        await runner(handleEvent, controller.signal);

        if (interrupted) {
          setLiveStream(null);
          await refreshSidebarData();
          return;
        }

        // Sync authoritative persisted turn & session state from backend whenever possible.
        if (currentSessionId) {
          try {
            const detail = await api.getSession(currentSessionId);
            setTurns(detail.turns ?? []);
            setPendingInterrupt(normalizePendingInterrupt(detail.pending_interrupt));
            const newest =
              (savedTurnId ? detail.turns.find((t) => t.id === savedTurnId) : null) ??
              detail.turns[detail.turns.length - 1] ??
              savedTurnFromEvent;
            if (newest && (newest.is_report || newest.chart_blocks.length > 0)) {
              setCanvasTurn(newest);
            }
            setLiveStream(null);
            await refreshSidebarData();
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
          requested_mode: requestedMode,
          resolved_mode: resolvedMode,
          status: finalStatus,
          summary_text: finalAnswer,
          report_markdown: finalAnswer,
          is_report: resolvedMode === "deep" || collectedCharts.length > 0,
          report_title: collectedCharts[0]?.spec.title || question,
          judge_status: finalJudgeStatus,
          risk_banner: finalRiskBanner,
          sql_events: collectedSql,
          chart_blocks: collectedCharts,
          provenance: savedProvenance,
          proposed_preferences: [],
          active_obj_ids: collectedCharts.map((c) => c.spec.obj_id),
          latency_ms: Date.now() - startedAt,
          created_at: new Date().toISOString(),
        };

        setTurns((prev) => [...prev, fallbackTurn]);
        if (fallbackTurn.is_report || fallbackTurn.chart_blocks.length > 0) {
          setCanvasTurn(fallbackTurn);
        }
        setLiveStream(null);
        await refreshSidebarData();
      } catch (err) {
        if (controller.signal.aborted) {
          setLiveStream(null);
          return;
        }
        const msg =
          err instanceof ApiError ? err.message : "连接分析服务失败，请稍后重试。";
        if (prevInterrupt && activeSessionIdRef.current === currentSessionId) {
          setPendingInterrupt(prevInterrupt);
        }
        setLiveStream((prev) => (prev ? { ...prev, error: msg } : prev));
      } finally {
        if (streamAbortRef.current === controller) {
          streamAbortRef.current = null;
        }
      }
    },
    [activeSessionId, refreshSidebarData, turns.length],
  );

  async function handleSendQuestion(question: string, mode: RequestedMode) {
    await runSseLifecycle(question, mode, (onEvent, signal) =>
      api.streamChat(
        {
          session_id: activeSessionId ?? undefined,
          question,
          mode,
        },
        onEvent,
        signal,
      ),
    );
  }

  async function handleResumeOutline(decision: OutlineDecision) {
    if (!activeSessionId) return;
    const prevInterrupt = pendingInterrupt;
    const label =
      decision.action === "approve"
        ? "已批准大纲，继续执行深度分析"
        : decision.action === "revise"
          ? `大纲修改意见：${decision.feedback ?? ""}`
          : "取消本次深度分析";
    await runSseLifecycle(
      label,
      "deep",
      (onEvent, signal) =>
        api.streamChatResume(
          {
            session_id: activeSessionId,
            interrupt_kind: "outline_interrupt",
            outline_decision: decision,
          },
          onEvent,
          signal,
        ),
      { restoreInterruptOnError: prevInterrupt },
    );
  }

  async function handleResumeAskUser(decision: AskUserDecision) {
    if (!activeSessionId) return;
    const prevInterrupt = pendingInterrupt;
    const label = decision.cancelled
      ? "取消本次分析"
      : `补充澄清：${decision.answer ?? ""}`;
    await runSseLifecycle(
      label,
      selectedMode,
      (onEvent, signal) =>
        api.streamChatResume(
          {
            session_id: activeSessionId,
            interrupt_kind: "ask_user_interrupt",
            ask_user_decision: decision,
          },
          onEvent,
          signal,
        ),
      { restoreInterruptOnError: prevInterrupt },
    );
  }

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
          reports={reports}
          activeSessionId={activeSessionId}
          activeReportTurnId={canvasTurn?.id ?? null}
          preferences={preferences}
          collapsed={sidebarCollapsed}
          onToggleCollapse={() => setSidebarCollapsed((c) => !c)}
          onNewChat={handleNewChat}
          onSelectSession={(id) => void handleSelectSession(id)}
          onDeleteSession={handleDeleteSession}
          onSelectReport={(rep) => void handleSelectReport(rep)}
          onConfirmPreference={handleConfirmPreference}
          onDeactivatePreference={handleDeactivatePreference}
          onDeletePreference={handleDeletePreference}
          onLogout={handleLogout}
          permissionsModalOpen={permissionsModalOpen}
          onPermissionsModalOpenChange={setPermissionsModalOpen}
          onOpenDepartments={() => setDeptModalOpen(true)}
        />
      ) : null}

      {/* Adaptive Split Workspace */}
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
              pendingInterrupt={pendingInterrupt}
              catalog={catalog}
              userPreferences={preferences?.user_preferences ?? []}
              selectedMode={selectedMode}
              onModeChange={setSelectedMode}
              canvasOpen={canvasOpen}
              activeCanvasTurnId={canvasTurn?.id ?? null}
              onSendQuestion={handleSendQuestion}
              onCancelStream={handleCancelStream}
              onResumeOutline={handleResumeOutline}
              onResumeAskUser={handleResumeAskUser}
              onOpenReport={(t) => setCanvasTurn(t)}
              onConfirmPreference={handleConfirmPreference}
              onOpenPermissions={() => setPermissionsModalOpen(true)}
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
      <DepartmentSwitcherModal
        open={deptModalOpen}
        user={user}
        onClose={() => setDeptModalOpen(false)}
        onUserUpdated={(updated) => {
          setUser(updated);
          void refreshSidebarData();
          void api.getCatalogSummary().then(setCatalog).catch(() => {});
        }}
      />
    </div>
  );
}
