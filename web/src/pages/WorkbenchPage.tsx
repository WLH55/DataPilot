import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { NavLink, useNavigate, useParams } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  BarChart3,
  Calendar,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  Compass,
  Database,
  FileBarChart2,
  KeyRound,
  Loader2,
  MessageSquare,
  PanelRightOpen,
  Plus,
  Send,
  ShieldAlert,
  SlidersHorizontal,
  Sparkles,
  Square,
  Trash2,
  UserCheck,
  XCircle,
  Zap,
} from "lucide-react";
import {
  api,
  ApiError,
  getStoredActor,
  setStoredActor,
  setUnauthorizedHandler,
} from "@/lib/api";
import { streamAgentAsk } from "@/lib/sse";
import type {
  AgentStreamEvent,
  DataObjectMeta,
  ExecutionMode,
  FrozenObjectSnapshot,
  JudgeReview,
  PendingAsk,
  ReportBlock,
  ReportListItem,
  SessionDetail,
  SessionTurnRecord,
} from "@/lib/types";
import { cn, formatDateTime, parseRlsText } from "@/lib/utils";
import { AdminTokenModal } from "@/components/AdminTokenModal";
import { AlertBanner, Badge, Button } from "@/components/ui/primitives";
import { ChatMessageBubble } from "@/components/workbench/ChatMessageBubble";
import { ReportCanvas } from "@/components/workbench/ReportCanvas";

interface ActiveReportFocus {
  turnIndex: number;
  title: string;
  blocks: ReportBlock[];
  frozenObjects?: Record<string, FrozenObjectSnapshot>;
  judgeReview?: JudgeReview | null;
}

interface LiveStepItem {
  id: string;
  kind: AgentStreamEvent["event"];
  step?: number;
  label: string;
}

const SAMPLE_PROMPTS = [
  "对比昨天各渠道的花费和 6 日 ROI 表现",
  "查看近 7 天整体花费趋势并分析异常波动",
  "按国家拆解本月消耗 Top 10 并给出结论",
];

function extractReportBlock(data: Record<string, unknown>): ReportBlock | null {
  if (typeof data.block !== "object" || data.block === null) {
    return null;
  }
  const candidate = data.block as Record<string, unknown>;
  if (
    typeof candidate.block_id === "string" &&
    typeof candidate.kind === "string" &&
    typeof candidate.obj_id === "string"
  ) {
    return candidate as unknown as ReportBlock;
  }
  return null;
}

export function WorkbenchPage() {
  const { sessionId: routeSessionId } = useParams<{ sessionId?: string }>();
  const navigate = useNavigate();
  const queryClient = useQueryClient();

  const [sidebarTab, setSidebarTab] = useState<"sessions" | "reports">("sessions");
  const [scopeBarOpen, setScopeBarOpen] = useState(false);

  // Pre-SSO scope, RLS & auth state
  const [domainCode, setDomainCode] = useState<string>("");
  const [rlsInput, setRlsInput] = useState<string>("");
  const [rlsBypass, setRlsBypass] = useState<boolean>(false);
  const [referenceDate, setReferenceDate] = useState<string>("");
  const [actor, setActorState] = useState<string>(() => getStoredActor());
  const [tokenModalOpen, setTokenModalOpen] = useState(false);

  // Composer & dual-mode switcher (fast default | deep analysis; AI decides visuals autonomously)
  const [question, setQuestion] = useState("");
  const [mode, setMode] = useState<ExecutionMode>("fast");

  // Active session, HITL pause state & report canvas focus
  const [activeSessionId, setActiveSessionId] = useState<string | null>(routeSessionId ?? null);
  const [localTurns, setLocalTurns] = useState<SessionTurnRecord[]>([]);
  const [localDataObjects, setLocalDataObjects] = useState<DataObjectMeta[]>([]);
  const [pendingAsk, setPendingAsk] = useState<PendingAsk | null>(null);
  const [cancellingAsk, setCancellingAsk] = useState(false);
  const [activeReport, setActiveReport] = useState<ActiveReportFocus | null>(null);
  const [pendingFocusTurnIndex, setPendingFocusTurnIndex] = useState<number | null>(null);

  // Live SSE streaming state
  const [isStreaming, setIsStreaming] = useState(false);
  const [pendingQuestion, setPendingQuestion] = useState<string | null>(null);
  const [liveSteps, setLiveSteps] = useState<LiveStepItem[]>([]);
  const [streamNotice, setStreamNotice] = useState<{
    tone: "rose" | "amber" | "indigo";
    text: string;
  } | null>(null);
  const abortControllerRef = useRef<AbortController | null>(null);
  const messagesEndRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    setUnauthorizedHandler(() => setTokenModalOpen(true));
  }, []);

  useEffect(() => {
    setActiveSessionId(routeSessionId ?? null);
    if (!routeSessionId) {
      setLocalTurns([]);
      setLocalDataObjects([]);
      setPendingAsk(null);
      setActiveReport(null);
    }
  }, [routeSessionId]);

  const healthQuery = useQuery({
    queryKey: ["health"],
    queryFn: api.health,
    retry: false,
  });

  const domainsQuery = useQuery({
    queryKey: ["domains"],
    queryFn: api.listDomains,
    retry: false,
  });

  const sessionsQuery = useQuery({
    queryKey: ["agent-sessions", actor],
    queryFn: () => api.listAgentSessions({ limit: 50, offset: 0 }),
    retry: false,
  });

  const reportsQuery = useQuery({
    queryKey: ["agent-reports", actor],
    queryFn: () => api.listAgentReports({ limit: 50, offset: 0 }),
    retry: false,
  });

  const sessionDetailQuery = useQuery({
    queryKey: ["agent-session-detail", activeSessionId, actor],
    queryFn: () => api.getAgentSession(activeSessionId!),
    enabled: Boolean(activeSessionId) && !isStreaming,
    retry: false,
  });

  // Sync loaded SessionDetail into local state & auto-focus requested report turn
  useEffect(() => {
    const detail: SessionDetail | undefined = sessionDetailQuery.data;
    if (!detail) return;
    setLocalTurns(detail.turns ?? []);
    setLocalDataObjects(detail.data_objects ?? []);
    setPendingAsk(detail.status === "waiting_user" ? (detail.pending_ask ?? null) : null);

    if (pendingFocusTurnIndex !== null) {
      const targetTurn = detail.turns.find((t) => t.turn_index === pendingFocusTurnIndex);
      if (targetTurn && targetTurn.report_blocks && targetTurn.report_blocks.length > 0) {
        setActiveReport({
          turnIndex: targetTurn.turn_index,
          title: targetTurn.report_blocks[0]?.title || targetTurn.user_question,
          blocks: targetTurn.report_blocks,
          frozenObjects: targetTurn.frozen_objects,
          judgeReview: targetTurn.judge_review ?? null,
        });
      }
      setPendingFocusTurnIndex(null);
    } else if (activeReport) {
      const updatedTurn = detail.turns.find((t) => t.turn_index === activeReport.turnIndex);
      if (updatedTurn) {
        if (updatedTurn.report_blocks && updatedTurn.report_blocks.length > 0) {
          setActiveReport({
            turnIndex: updatedTurn.turn_index,
            title: updatedTurn.report_blocks[0]?.title || updatedTurn.user_question,
            blocks: updatedTurn.report_blocks,
            frozenObjects: updatedTurn.frozen_objects,
            judgeReview: updatedTurn.judge_review ?? null,
          });
        } else {
          setActiveReport(null);
        }
      }
    }
  }, [sessionDetailQuery.data, pendingFocusTurnIndex]);

  useEffect(() => {
    messagesEndRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [localTurns.length, liveSteps.length, pendingQuestion, pendingAsk]);

  const publishedDomains = useMemo(
    () => (domainsQuery.data ?? []).filter((d) => d.active_version !== null),
    [domainsQuery.data],
  );

  const parsedRls = useMemo(() => parseRlsText(rlsInput), [rlsInput]);
  const rlsCount = Object.keys(parsedRls).length;

  const handleActorChange = (val: string) => {
    setActorState(val);
    setStoredActor(val);
    void queryClient.invalidateQueries({ queryKey: ["agent-sessions"] });
    void queryClient.invalidateQueries({ queryKey: ["agent-reports"] });
  };

  const handleNewChat = () => {
    if (isStreaming) {
      abortControllerRef.current?.abort();
    }
    setActiveSessionId(null);
    setLocalTurns([]);
    setLocalDataObjects([]);
    setPendingAsk(null);
    setActiveReport(null);
    setStreamNotice(null);
    setLiveSteps([]);
    setPendingQuestion(null);
    navigate("/workbench");
  };

  const handleSelectSession = (sid: string) => {
    setStreamNotice(null);
    setActiveReport(null);
    setPendingAsk(null);
    setPendingFocusTurnIndex(null);
    setActiveSessionId(sid);
    navigate(`/workbench/${encodeURIComponent(sid)}`);
  };

  const handleCancelPendingAsk = async () => {
    if (!activeSessionId || cancellingAsk || isStreaming) return;
    setCancellingAsk(true);
    setStreamNotice(null);
    try {
      await api.cancelAgentPendingAsk(activeSessionId);
      setPendingAsk(null);
      setStreamNotice({
        tone: "indigo",
        text: "已取消本次深度分析大纲确认，你可以直接发起新的提问。",
      });
      void queryClient.invalidateQueries({ queryKey: ["agent-sessions"] });
      void queryClient.invalidateQueries({
        queryKey: ["agent-session-detail", activeSessionId],
      });
    } catch (err) {
      setStreamNotice({
        tone: "rose",
        text: err instanceof Error ? err.message : "取消待确认状态失败",
      });
    } finally {
      setCancellingAsk(false);
    }
  };

  const handleDeleteSession = async (sid: string) => {
    try {
      await api.deleteAgentSession(sid);
      if (activeSessionId === sid) {
        handleNewChat();
      }
      void queryClient.invalidateQueries({ queryKey: ["agent-sessions"] });
      void queryClient.invalidateQueries({ queryKey: ["agent-reports"] });
    } catch (err) {
      setStreamNotice({
        tone: "rose",
        text: err instanceof Error ? err.message : "删除会话失败",
      });
    }
  };

  const handleSelectHistoricalReport = (item: ReportListItem) => {
    setStreamNotice(null);
    setPendingFocusTurnIndex(item.turn_index);
    if (activeSessionId === item.session_id && sessionDetailQuery.data) {
      const targetTurn = sessionDetailQuery.data.turns.find(
        (t) => t.turn_index === item.turn_index,
      );
      if (targetTurn?.report_blocks?.length) {
        setActiveReport({
          turnIndex: targetTurn.turn_index,
          title: targetTurn.report_blocks[0]?.title || item.title,
          blocks: targetTurn.report_blocks,
          frozenObjects: targetTurn.frozen_objects,
          judgeReview: targetTurn.judge_review ?? null,
        });
        setPendingFocusTurnIndex(null);
        return;
      }
    }
    setActiveSessionId(item.session_id);
    navigate(`/workbench/${encodeURIComponent(item.session_id)}`);
  };

  const handleStopStreaming = () => {
    abortControllerRef.current?.abort();
  };

  const runAskStream = useCallback(
    async (promptText: string, options?: { forceVisualization?: boolean; overrideMode?: ExecutionMode }) => {
      const trimmed = promptText.trim();
      if (!trimmed || isStreaming) return;

      const resumingAsk = pendingAsk;
      const effectiveMode: ExecutionMode =
        options?.overrideMode ?? (resumingAsk ? resumingAsk.mode : mode);
      const forceViz = Boolean(options?.forceVisualization);
      const controller = new AbortController();
      abortControllerRef.current = controller;

      setIsStreaming(true);
      setPendingAsk(null);
      setPendingQuestion(resumingAsk ? `${resumingAsk.turn_question}\n（补充确认：${trimmed}）` : trimmed);
      setStreamNotice(null);
      setLiveSteps([
        {
          id: "init",
          kind: "thinking",
          label:
            effectiveMode === "deep"
              ? "正在启动深度分析引擎..."
              : "正在连接极速问数引擎...",
        },
      ]);

      const streamedBlocks: ReportBlock[] = [];
      let resolvedSessionId = activeSessionId;
      let sawErrorEvent = false;
      const nextTurnIndex = localTurns.length + 1;

      try {
        await streamAgentAsk(
          {
            question: trimmed,
            domain_code: domainCode || null,
            session_id: activeSessionId,
            rls_filters: parsedRls,
            rls_bypass: rlsBypass,
            reference_date: referenceDate || null,
            mode: effectiveMode,
            enable_visualization: true,
            force_visualization: forceViz,
          },
          {
            signal: controller.signal,
            onEvent: (ev) => {
              if (ev.event === "thinking") {
                setLiveSteps((prev) => [
                  ...prev,
                  {
                    id: `think-${prev.length}`,
                    kind: "thinking",
                    step: ev.step,
                    label: ev.message || `第 ${ev.step ?? prev.length} 步思考中...`,
                  },
                ]);
              } else if (ev.event === "tool_start") {
                setLiveSteps((prev) => [
                  ...prev,
                  {
                    id: `ts-${prev.length}`,
                    kind: "tool_start",
                    step: ev.step,
                    label: `调用工具 ${ev.tool_name || "tool"}${ev.message ? `：${ev.message}` : ""}`,
                  },
                ]);
              } else if (ev.event === "tool_result") {
                setLiveSteps((prev) => [
                  ...prev,
                  {
                    id: `tr-${prev.length}`,
                    kind: "tool_result",
                    step: ev.step,
                    label: ev.message || `工具 ${ev.tool_name || ""} 执行完成`,
                  },
                ]);
              } else if (ev.event === "judge_start") {
                setLiveSteps((prev) => [
                  ...prev,
                  {
                    id: `js-${prev.length}`,
                    kind: "judge_start",
                    step: ev.step,
                    label: ev.message || "正在由独立裁判核查报告口径与证据链...",
                  },
                ]);
              } else if (ev.event === "judge_result") {
                setLiveSteps((prev) => [
                  ...prev,
                  {
                    id: `jr-${prev.length}`,
                    kind: "judge_result",
                    step: ev.step,
                    label: `独立审稿：${ev.message || "审稿完成"}`,
                  },
                ]);
              } else if (ev.event === "waiting_user") {
                const paSid =
                  typeof ev.data.session_id === "string" && ev.data.session_id
                    ? ev.data.session_id
                    : resolvedSessionId;
                resolvedSessionId = paSid;
                const rawPa = ev.data.pending_ask as PendingAsk | undefined;
                if (rawPa && typeof rawPa.question === "string") {
                  setPendingAsk(rawPa);
                }
                if (paSid && paSid !== activeSessionId) {
                  setActiveSessionId(paSid);
                  navigate(`/workbench/${encodeURIComponent(paSid)}`, { replace: true });
                }
              } else if (ev.event === "report_block") {
                const block = extractReportBlock(ev.data);
                if (block) {
                  if (ev.data.replace_previous === true) {
                    streamedBlocks.length = 0;
                  }
                  streamedBlocks.push(block);
                  setLiveSteps((prev) => [
                    ...prev,
                    {
                      id: `rb-${block.block_id}-${prev.length}`,
                      kind: "report_block",
                      step: ev.step,
                      label: `已生成可视化模块：${block.title}`,
                    },
                  ]);
                  setActiveReport({
                    turnIndex: nextTurnIndex,
                    title: streamedBlocks[0]?.title || trimmed,
                    blocks: [...streamedBlocks],
                  });
                }
              } else if (ev.event === "error") {
                sawErrorEvent = true;
                const errCode = typeof ev.data.code === "string" ? ev.data.code : "";
                const errMsg =
                  ev.message ||
                  (typeof ev.data.message === "string" ? ev.data.message : "流式执行失败");
                setStreamNotice({
                  tone: "rose",
                  text: errCode ? `[${errCode}] ${errMsg}` : errMsg,
                });
              } else if (ev.event === "final") {
                const payload = ev.data;

                const finalSid =
                  typeof payload.session_id === "string" && payload.session_id
                    ? payload.session_id
                    : resolvedSessionId;
                resolvedSessionId = finalSid;

                const finalAnswer =
                  typeof payload.answer === "string" ? payload.answer : "";
                const finalObjects = Array.isArray(payload.data_objects)
                  ? (payload.data_objects as DataObjectMeta[])
                  : [];
                const finalBlocks = Array.isArray(payload.report_blocks)
                  ? (payload.report_blocks as ReportBlock[])
                  : streamedBlocks;
                const finalJudge =
                  typeof payload.judge_review === "object" && payload.judge_review !== null
                    ? (payload.judge_review as JudgeReview)
                    : null;

                const newTurn: SessionTurnRecord = {
                  turn_index: nextTurnIndex,
                  user_question: resumingAsk ? resumingAsk.turn_question : trimmed,
                  assistant_answer: finalAnswer,
                  grounding_severity:
                    typeof payload.grounding_severity === "string"
                      ? payload.grounding_severity
                      : "pass",
                  produced_obj_ids: finalObjects.map((o) => o.obj_id),
                  report_blocks: finalBlocks,
                  judge_review: finalJudge,
                  created_at: new Date().toISOString(),
                };

                setPendingAsk(null);
                setLocalTurns((prev) => [...prev, newTurn]);
                if (finalObjects.length > 0) {
                  setLocalDataObjects((prev) => {
                    const merged = new Map(prev.map((o) => [o.obj_id, o]));
                    for (const obj of finalObjects) merged.set(obj.obj_id, obj);
                    return Array.from(merged.values());
                  });
                }

                if (finalBlocks.length > 0) {
                  setActiveReport({
                    turnIndex: nextTurnIndex,
                    title: finalBlocks[0]?.title || newTurn.user_question,
                    blocks: finalBlocks,
                    judgeReview: finalJudge,
                  });
                } else {
                  setActiveReport((prev) => (prev?.turnIndex === nextTurnIndex ? null : prev));
                }

                if (finalSid && finalSid !== activeSessionId) {
                  setActiveSessionId(finalSid);
                  navigate(`/workbench/${encodeURIComponent(finalSid)}`, { replace: true });
                }
              }
            },
          },
        );
      } catch (err) {
        if (err instanceof DOMException && err.name === "AbortError") {
          setStreamNotice({
            tone: "amber",
            text: "已停止前端流读取。若后端仍在执行本轮分析，可稍后刷新会话查看完整结果。",
          });
        } else if (!sawErrorEvent) {
          setStreamNotice({
            tone: "rose",
            text:
              err instanceof ApiError
                ? `${err.message}${err.code ? ` (${err.code})` : ""}`
                : err instanceof Error
                  ? err.message
                  : "请求执行失败",
          });
        }
      } finally {
        abortControllerRef.current = null;
        setIsStreaming(false);
        setPendingQuestion(null);
        setLiveSteps([]);
        void queryClient.invalidateQueries({ queryKey: ["agent-sessions"] });
        void queryClient.invalidateQueries({ queryKey: ["agent-reports"] });
        if (resolvedSessionId) {
          void queryClient.invalidateQueries({
            queryKey: ["agent-session-detail", resolvedSessionId],
          });
        }
      }
    },
    [
      isStreaming,
      mode,
      pendingAsk,
      activeSessionId,
      localTurns.length,
      domainCode,
      parsedRls,
      rlsBypass,
      referenceDate,
      navigate,
      queryClient,
    ],
  );

  const handleSubmit = () => {
    const text = question.trim();
    if (!text || isStreaming) return;
    setQuestion("");
    void runAskStream(text);
  };

  const handleConvertToReport = (objIds: string[]) => {
    const targetList = objIds.join("、");
    const convertPrompt = `请直接基于当前会话已有的数据对象（${targetList}），无需重复查询数仓，调用 render_report_block 为上述结果生成一套完整的可视化分析报告（包含核心 KPI 指标卡、合规图表与明细表）。`;
    void runAskStream(convertPrompt, { forceVisualization: true, overrideMode: "fast" });
  };

  const lastReportTurn = useMemo(
    () =>
      [...localTurns]
        .reverse()
        .find((t) => t.report_blocks && t.report_blocks.length > 0) ?? null,
    [localTurns],
  );

  const isCanvasOpen = Boolean(activeReport && activeReport.blocks.length > 0);
  const sessions = sessionsQuery.data?.items ?? [];
  const reports = reportsQuery.data?.items ?? [];

  return (
    <div className="flex h-screen flex-col overflow-hidden bg-slate-50 text-slate-900">
      {/* Top Global Bar */}
      <header className="z-20 shrink-0 border-b border-slate-200 bg-white">
        <div className="flex items-center justify-between gap-3 px-4 py-2.5">
          <div className="flex items-center gap-3">
            <div className="flex h-8 w-8 items-center justify-center rounded-xl bg-indigo-600 text-white shadow-xs">
              <Sparkles className="h-4 w-4" />
            </div>
            <div className="hidden sm:block">
              <div className="text-sm font-semibold tracking-tight text-slate-900">DataPilot</div>
            </div>

            {/* Global Mode Switcher */}
            <div className="inline-flex items-center rounded-lg border border-slate-200 bg-slate-100/80 p-0.5">
              <span className="inline-flex items-center gap-1.5 rounded-md bg-white px-2.5 py-1 text-xs font-semibold text-indigo-700 shadow-2xs">
                <Sparkles className="h-3.5 w-3.5" />
                <span>智能问数工作台</span>
              </span>
              <NavLink
                to="/domains"
                className="inline-flex items-center gap-1.5 rounded-md px-2.5 py-1 text-xs font-medium text-slate-600 transition-colors hover:text-slate-900"
              >
                <Database className="h-3.5 w-3.5" />
                <span>语义治理台</span>
              </NavLink>
            </div>
          </div>

          <div className="flex items-center gap-2">
            {/* Collapsible Pre-SSO Scope/RLS Trigger */}
            <button
              type="button"
              onClick={() => setScopeBarOpen((o) => !o)}
              className={cn(
                "inline-flex cursor-pointer items-center gap-1.5 rounded-lg border px-2.5 py-1.5 text-xs font-medium transition-colors",
                scopeBarOpen
                  ? "border-indigo-300 bg-indigo-50 text-indigo-700"
                  : "border-slate-200 bg-slate-50 text-slate-700 hover:bg-slate-100",
              )}
            >
              <SlidersHorizontal className="h-3.5 w-3.5" />
              <span>范围与权限</span>
              <span className="hidden text-[11px] text-slate-500 md:inline">
                ({domainCode || "自动路由"}
                {rlsCount > 0 ? ` · RLS ${rlsCount}` : ""}
                {rlsBypass ? " · 跳过RLS" : ""} · {actor})
              </span>
              {scopeBarOpen ? (
                <ChevronUp className="h-3.5 w-3.5" />
              ) : (
                <ChevronDown className="h-3.5 w-3.5" />
              )}
            </button>

            {!isCanvasOpen && lastReportTurn && (
              <Button
                variant="outline"
                size="sm"
                onClick={() =>
                  setActiveReport({
                    turnIndex: lastReportTurn.turn_index,
                    title:
                      lastReportTurn.report_blocks?.[0]?.title || lastReportTurn.user_question,
                    blocks: lastReportTurn.report_blocks ?? [],
                    frozenObjects: lastReportTurn.frozen_objects,
                    judgeReview: lastReportTurn.judge_review ?? null,
                  })
                }
              >
                <PanelRightOpen className="h-3.5 w-3.5" />
                <span>打开画布</span>
              </Button>
            )}

            <Button
              variant="outline"
              size="sm"
              onClick={() => setTokenModalOpen(true)}
              title="配置访问令牌"
            >
              <KeyRound className="h-3.5 w-3.5" />
              <span>
                {healthQuery.data?.auth_mode === "dev_anonymous" ? "开发免密" : "访问令牌"}
              </span>
            </Button>
          </div>
        </div>

        {/* Collapsible Pre-SSO Scope / RLS / Reference Date / Actor Bar (collapsed by default) */}
        {scopeBarOpen && (
          <div className="border-t border-slate-100 bg-slate-50/90 px-4 py-3">
            <div className="grid grid-cols-1 gap-3 md:grid-cols-2 lg:grid-cols-5">
              <label className="space-y-1">
                <span className="text-[11px] font-medium text-slate-600">业务模块 (Domain)</span>
                <select
                  aria-label="业务模块"
                  value={domainCode}
                  onChange={(e) => setDomainCode(e.target.value)}
                  className="h-8 w-full rounded-lg border border-slate-300 bg-white px-2.5 text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
                >
                  <option value="">自动路由（全部已发布模块）</option>
                  {publishedDomains.map((d) => (
                    <option key={d.code} value={d.code}>
                      {d.name} ({d.code} · v{d.active_version})
                    </option>
                  ))}
                </select>
              </label>

              <label className="space-y-1 lg:col-span-2">
                <span className="text-[11px] font-medium text-slate-600">
                  行级权限 RLS 过滤（格式：key=v1,v2；分号分隔多维度）
                </span>
                <input
                  aria-label="RLS 过滤条件"
                  value={rlsInput}
                  onChange={(e) => setRlsInput(e.target.value)}
                  placeholder="例如：project_id=101,102; region=US"
                  className="h-8 w-full rounded-lg border border-slate-300 bg-white px-2.5 text-xs text-slate-900 placeholder:text-slate-400 focus:border-indigo-500 focus:outline-none"
                />
              </label>

              <label className="space-y-1">
                <span className="flex items-center gap-1 text-[11px] font-medium text-slate-600">
                  <Calendar className="h-3 w-3" />
                  <span>基准日期 (Reference Date)</span>
                </span>
                <input
                  type="date"
                  aria-label="基准日期"
                  value={referenceDate}
                  onChange={(e) => setReferenceDate(e.target.value)}
                  className="h-8 w-full rounded-lg border border-slate-300 bg-white px-2.5 text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
                />
              </label>

              <div className="flex items-end justify-between gap-2">
                <label className="min-w-0 flex-1 space-y-1">
                  <span className="flex items-center gap-1 text-[11px] font-medium text-slate-600">
                    <UserCheck className="h-3 w-3" />
                    <span>X-Actor 署名</span>
                  </span>
                  <input
                    aria-label="X-Actor 署名"
                    value={actor}
                    onChange={(e) => handleActorChange(e.target.value)}
                    className="h-8 w-full rounded-lg border border-slate-300 bg-white px-2.5 text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
                  />
                </label>

                <label className="mb-1 flex shrink-0 cursor-pointer items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-xs">
                  <input
                    type="checkbox"
                    checked={rlsBypass}
                    onChange={(e) => setRlsBypass(e.target.checked)}
                    className="h-3.5 w-3.5 accent-amber-600"
                  />
                  <span className={cn("font-medium", rlsBypass ? "text-amber-700" : "text-slate-600")}>
                    rls_bypass
                  </span>
                </label>
              </div>
            </div>
            {rlsBypass && (
              <div className="mt-2 flex items-center gap-1.5 text-[11px] text-amber-700">
                <ShieldAlert className="h-3.5 w-3.5" />
                <span>已开启 rls_bypass 管理员跳过行级权限模式，仅限本地排查与授权管理员使用。</span>
              </div>
            )}
          </div>
        )}
      </header>

      {/* Main Split Workspace */}
      <div className="flex min-h-0 flex-1 overflow-hidden">
        {/* Left Sidebar: New Chat + [全部对话 | 历史报告] */}
        <aside className="flex w-68 shrink-0 flex-col border-r border-slate-200 bg-white">
          <div className="space-y-2.5 border-b border-slate-100 p-3">
            <Button variant="primary" className="w-full" onClick={handleNewChat}>
              <Plus className="h-4 w-4" />
              <span>新建对话</span>
            </Button>

            <div className="grid grid-cols-2 rounded-lg bg-slate-100 p-0.5 text-xs font-medium">
              <button
                type="button"
                onClick={() => setSidebarTab("sessions")}
                className={cn(
                  "flex cursor-pointer items-center justify-center gap-1 rounded-md py-1.5 transition-colors",
                  sidebarTab === "sessions"
                    ? "bg-white text-indigo-700 shadow-2xs"
                    : "text-slate-600 hover:text-slate-900",
                )}
              >
                <MessageSquare className="h-3.5 w-3.5" />
                <span>全部对话</span>
              </button>
              <button
                type="button"
                onClick={() => setSidebarTab("reports")}
                className={cn(
                  "flex cursor-pointer items-center justify-center gap-1 rounded-md py-1.5 transition-colors",
                  sidebarTab === "reports"
                    ? "bg-white text-indigo-700 shadow-2xs"
                    : "text-slate-600 hover:text-slate-900",
                )}
              >
                <FileBarChart2 className="h-3.5 w-3.5" />
                <span>历史报告</span>
              </button>
            </div>
          </div>

          <div className="flex-1 overflow-y-auto p-2">
            {sidebarTab === "sessions" ? (
              sessionsQuery.isLoading ? (
                <div className="flex items-center justify-center gap-2 py-8 text-xs text-slate-400">
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                  <span>加载会话...</span>
                </div>
              ) : sessions.length === 0 ? (
                <div className="px-3 py-8 text-center text-xs text-slate-400">
                  暂无历史对话，开始你的第一次问数吧
                </div>
              ) : (
                <div className="space-y-1">
                  {sessions.map((item) => {
                    const isCurrent = item.session_id === activeSessionId;
                    return (
                      <div
                        key={item.session_id}
                        className={cn(
                          "group flex items-start justify-between gap-1.5 rounded-lg px-2.5 py-2 transition-colors",
                          isCurrent
                            ? "bg-indigo-50 text-indigo-900"
                            : "text-slate-700 hover:bg-slate-100/80",
                        )}
                      >
                        <button
                          type="button"
                          onClick={() => handleSelectSession(item.session_id)}
                          className="min-w-0 flex-1 cursor-pointer text-left"
                        >
                          <div className="truncate text-xs font-medium">
                            {item.title || "未命名对话"}
                          </div>
                          <div className="mt-1 flex items-center gap-1.5 text-[10px] text-slate-400">
                            <span>{item.turn_count} 轮</span>
                            {item.status === "waiting_user" && (
                              <span className="inline-flex items-center rounded bg-amber-100 px-1 text-amber-800">
                                待确认
                              </span>
                            )}
                            {item.has_reports && (
                              <span className="inline-flex items-center gap-0.5 rounded bg-indigo-100 px-1 text-indigo-700">
                                <BarChart3 className="h-2.5 w-2.5" />
                                报告
                              </span>
                            )}
                            {item.updated_at && (
                              <span className="truncate">{formatDateTime(item.updated_at)}</span>
                            )}
                          </div>
                        </button>
                        <button
                          type="button"
                          aria-label={`删除会话 ${item.title}`}
                          onClick={() => void handleDeleteSession(item.session_id)}
                          className="cursor-pointer rounded p-1 text-slate-400 opacity-0 transition-opacity hover:bg-rose-50 hover:text-rose-600 group-hover:opacity-100"
                        >
                          <Trash2 className="h-3.5 w-3.5" />
                        </button>
                      </div>
                    );
                  })}
                </div>
              )
            ) : reportsQuery.isLoading ? (
              <div className="flex items-center justify-center gap-2 py-8 text-xs text-slate-400">
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
                <span>加载历史报告...</span>
              </div>
            ) : reports.length === 0 ? (
              <div className="px-3 py-8 text-center text-xs text-slate-400">
                暂无定格可视化报告。AI 自主生成图表或点击「一键转可视化报告」后将永久沉淀于此。
              </div>
            ) : (
              <div className="space-y-1.5">
                {reports.map((rep) => {
                  const isFocused =
                    activeSessionId === rep.session_id &&
                    activeReport?.turnIndex === rep.turn_index;
                  return (
                    <button
                      key={`${rep.session_id}-${rep.turn_index}`}
                      type="button"
                      onClick={() => handleSelectHistoricalReport(rep)}
                      className={cn(
                        "w-full cursor-pointer rounded-lg border p-2.5 text-left transition-all",
                        isFocused
                          ? "border-indigo-400 bg-indigo-50/80"
                          : "border-slate-200/80 bg-white hover:border-indigo-200 hover:bg-slate-50",
                      )}
                    >
                      <div className="flex items-start justify-between gap-2">
                        <span className="line-clamp-2 text-xs font-semibold text-slate-900">
                          {rep.title}
                        </span>
                        <Badge tone="indigo" className="shrink-0 px-1.5 py-0 text-[10px]">
                          {rep.block_count} 块
                        </Badge>
                      </div>
                      <div className="mt-1.5 flex items-center justify-between text-[10px] text-slate-400">
                        <span>第 {rep.turn_index} 轮定格</span>
                        <span>{formatDateTime(rep.frozen_at ?? rep.created_at)}</span>
                      </div>
                    </button>
                  );
                })}
              </div>
            )}
          </div>
        </aside>

        {/* Center Chat Column (Centered when canvas closed, split left when open) */}
        <section
          className={cn(
            "flex min-w-0 flex-1 flex-col transition-all",
            isCanvasOpen ? "max-w-[48%] min-w-[360px]" : "w-full",
          )}
        >
          <div className="flex-1 overflow-y-auto px-4 py-6">
            <div className={cn("mx-auto w-full space-y-6", isCanvasOpen ? "max-w-none" : "max-w-3xl")}>
              {healthQuery.data?.auth_mode === "unconfigured" && (
                <AlertBanner
                  tone="amber"
                  title="后端尚未配置访问令牌（DATAPILOT_ADMIN_TOKEN），请在后端环境变量配置或开启本地开发免密模式。"
                />
              )}

              {streamNotice && <AlertBanner tone={streamNotice.tone} title={streamNotice.text} />}

              {localTurns.length === 0 && !pendingQuestion && !pendingAsk && (
                <div className="py-12 text-center">
                  <div className="mx-auto flex h-12 w-12 items-center justify-center rounded-2xl bg-indigo-600 text-white shadow-sm">
                    <Sparkles className="h-6 w-6" />
                  </div>
                  <h1 className="mt-4 text-xl font-bold tracking-tight text-slate-900">
                    DataPilot 智能问数工作台
                  </h1>
                  <p className="mx-auto mt-1.5 max-w-lg text-sm text-slate-500">
                    支持「极速问数」与「深度分析」双模式，全程受 SQL 护栏与 0-Token 数字核查保护；AI 会按需自主生成交互式可视化报告，深度模式支持大纲确认与独立卷宗审稿。
                  </p>
                  <div className="mt-6 flex flex-wrap justify-center gap-2">
                    {SAMPLE_PROMPTS.map((sample) => (
                      <button
                        key={sample}
                        type="button"
                        onClick={() => setQuestion(sample)}
                        className="cursor-pointer rounded-full border border-slate-200 bg-white px-3.5 py-1.5 text-xs text-slate-700 shadow-2xs transition-colors hover:border-indigo-300 hover:bg-indigo-50/50 hover:text-indigo-700"
                      >
                        {sample}
                      </button>
                    ))}
                  </div>
                </div>
              )}

              {localTurns.map((turn) => (
                <ChatMessageBubble
                  key={`${activeSessionId ?? "local"}-${turn.turn_index}`}
                  sessionId={activeSessionId ?? ""}
                  turn={turn}
                  isActiveReport={activeReport?.turnIndex === turn.turn_index}
                  isStreaming={isStreaming}
                  onOpenReport={(turnIndex, blocks) =>
                    setActiveReport({
                      turnIndex,
                      title: blocks[0]?.title || turn.user_question,
                      blocks,
                      frozenObjects: turn.frozen_objects,
                      judgeReview: turn.judge_review ?? null,
                    })
                  }
                  onConvertToReport={handleConvertToReport}
                />
              ))}

              {/* Inline waiting_user Outline Confirmation Card (survives page reload & restart) */}
              {pendingAsk && !isStreaming && (
                <div className="space-y-4">
                  <div className="flex justify-end">
                    <div className="max-w-[85%] rounded-2xl rounded-tr-sm bg-indigo-600 px-4 py-2.5 text-sm text-white shadow-2xs">
                      <div className="whitespace-pre-wrap">{pendingAsk.turn_question}</div>
                    </div>
                  </div>
                  <div className="rounded-2xl border border-amber-200 bg-amber-50/70 p-4 shadow-2xs">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex items-center gap-2 text-xs font-semibold text-amber-900">
                        <Compass className="h-4 w-4 text-amber-600" />
                        <span>深度分析大纲确认（等待你的回复，刷新或重启后仍可续跑）</span>
                      </div>
                      <Button
                        variant="outline"
                        size="sm"
                        disabled={cancellingAsk}
                        onClick={() => void handleCancelPendingAsk()}
                      >
                        {cancellingAsk ? (
                          <Loader2 className="h-3.5 w-3.5 animate-spin" />
                        ) : (
                          <XCircle className="h-3.5 w-3.5" />
                        )}
                        <span>取消本次分析</span>
                      </Button>
                    </div>

                    <p className="mt-2.5 text-sm font-medium text-slate-900">
                      {pendingAsk.question}
                    </p>

                    {pendingAsk.outline.length > 0 && (
                      <ol className="mt-2.5 space-y-1.5 rounded-xl border border-amber-200/80 bg-white/90 px-3.5 py-2.5 text-xs text-slate-700">
                        {pendingAsk.outline.map((item, idx) => (
                          <li key={idx} className="leading-relaxed">
                            {item}
                          </li>
                        ))}
                      </ol>
                    )}

                    {pendingAsk.options.length > 0 && (
                      <div className="mt-3 flex flex-wrap gap-2">
                        {pendingAsk.options.map((opt) => (
                          <Button
                            key={opt}
                            variant="primary"
                            size="sm"
                            onClick={() => void runAskStream(opt)}
                          >
                            <span>{opt}</span>
                          </Button>
                        ))}
                      </div>
                    )}

                    <p className="mt-2.5 text-[11px] text-amber-800/80">
                      也可以直接在下方输入框输入补充条件（如“排除项目 6，继续分析”）并按 Enter 原位续跑。
                    </p>
                  </div>
                </div>
              )}

              {/* Live Streaming Turn & Step Timeline */}
              {pendingQuestion && (
                <div className="space-y-4">
                  <div className="flex justify-end">
                    <div className="max-w-[85%] rounded-2xl rounded-tr-sm bg-indigo-600 px-4 py-2.5 text-sm text-white shadow-2xs">
                      <div className="whitespace-pre-wrap">{pendingQuestion}</div>
                    </div>
                  </div>
                  <div className="rounded-2xl border border-indigo-200 bg-white p-4 shadow-2xs">
                    <div className="flex items-center justify-between gap-2">
                      <div className="flex items-center gap-2 text-xs font-semibold text-indigo-700">
                        <Loader2 className="h-4 w-4 animate-spin" />
                        <span>正在实时分析与校验数字...</span>
                      </div>
                      <Button variant="outline" size="sm" onClick={handleStopStreaming}>
                        <Square className="h-3 w-3 fill-current" />
                        <span>停止</span>
                      </Button>
                    </div>
                    <ol className="mt-3 space-y-1.5 border-l-2 border-indigo-100 pl-3 text-xs text-slate-600">
                      {liveSteps.map((step, idx) => (
                        <li key={step.id} className="flex items-center gap-2">
                          {idx === liveSteps.length - 1 ? (
                            <span className="h-1.5 w-1.5 rounded-full bg-indigo-500" />
                          ) : (
                            <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-emerald-500" />
                          )}
                          <span className="truncate">{step.label}</span>
                        </li>
                      ))}
                    </ol>
                  </div>
                </div>
              )}
              <div ref={messagesEndRef} />
            </div>
          </div>

          {/* Bottom Composer with Dual-Mode Switcher (Fast | Deep) */}
          <div className="shrink-0 border-t border-slate-200 bg-white px-4 py-3">
            <div className={cn("mx-auto w-full space-y-2", isCanvasOpen ? "max-w-none" : "max-w-3xl")}>
              <div className="flex items-end gap-2 rounded-xl border border-slate-300 bg-white p-2 focus-within:border-indigo-500 focus-within:ring-2 focus-within:ring-indigo-100">
                <textarea
                  rows={2}
                  value={question}
                  onChange={(e) => setQuestion(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" && !e.shiftKey) {
                      e.preventDefault();
                      handleSubmit();
                    }
                  }}
                  placeholder={
                    pendingAsk
                      ? "输入大纲确认或补充要求以继续本次深度分析（Enter 继续，Shift + Enter 换行）..."
                      : "输入业务分析问题（Enter 发送，Shift + Enter 换行）..."
                  }
                  className="max-h-36 flex-1 resize-none bg-transparent px-2 py-1 text-sm text-slate-900 placeholder:text-slate-400 focus:outline-none"
                />
                {isStreaming ? (
                  <Button variant="danger" size="md" onClick={handleStopStreaming}>
                    <Square className="h-3.5 w-3.5 fill-current" />
                    <span>停止</span>
                  </Button>
                ) : (
                  <Button
                    variant="primary"
                    size="md"
                    disabled={!question.trim()}
                    onClick={handleSubmit}
                  >
                    <Send className="h-3.5 w-3.5" />
                    <span>发送</span>
                  </Button>
                )}
              </div>

              <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
                <div className="flex flex-wrap items-center gap-2.5">
                  <div
                    role="group"
                    aria-label="分析模式切换"
                    className="inline-flex items-center rounded-lg border border-slate-200 bg-slate-100 p-0.5"
                  >
                    <button
                      type="button"
                      disabled={isStreaming}
                      onClick={() => setMode("fast")}
                      className={cn(
                        "inline-flex cursor-pointer items-center gap-1 rounded-md px-2.5 py-1 text-xs font-medium transition-colors",
                        mode === "fast"
                          ? "bg-white text-indigo-700 shadow-2xs"
                          : "text-slate-600 hover:text-slate-900",
                      )}
                    >
                      <Zap className="h-3.5 w-3.5" />
                      <span>极速问数</span>
                    </button>
                    <button
                      type="button"
                      disabled={isStreaming}
                      onClick={() => setMode("deep")}
                      className={cn(
                        "inline-flex cursor-pointer items-center gap-1 rounded-md px-2.5 py-1 text-xs font-medium transition-colors",
                        mode === "deep"
                          ? "bg-indigo-600 text-white shadow-2xs"
                          : "text-slate-600 hover:text-slate-900",
                      )}
                    >
                      <Compass className="h-3.5 w-3.5" />
                      <span>深度分析</span>
                    </button>
                  </div>
                  <span className="text-[11px] text-slate-400">
                    {mode === "deep"
                      ? "深度模式：最多 25 步多维归因 · 支持大纲暂停确认与独立卷宗审稿 · AI 自主画图"
                      : "极速模式：快速查数 · AI 按需自主画图（单值查数不弹右栏）"}
                  </span>
                </div>

                {activeSessionId && (
                  <span className="font-mono text-[11px] text-slate-400">
                    会话 {activeSessionId.slice(0, 12)}
                  </span>
                )}
              </div>
            </div>
          </div>
        </section>

        {/* On-Demand Right Report Canvas */}
        {isCanvasOpen && activeReport && (
          <div className="min-w-[440px] flex-1 overflow-hidden">
            <ReportCanvas
              key={`${activeSessionId ?? "local"}-${activeReport.turnIndex}`}
              sessionId={activeSessionId ?? ""}
              title={activeReport.title}
              blocks={activeReport.blocks}
              frozenObjects={activeReport.frozenObjects}
              dataObjects={localDataObjects}
              judgeReview={activeReport.judgeReview}
              isStreaming={isStreaming}
              onClose={() => setActiveReport(null)}
            />
          </div>
        )}
      </div>

      {/* Shared Access Token Modal */}
      <AdminTokenModal
        open={tokenModalOpen}
        onClose={() => setTokenModalOpen(false)}
        onSaved={() => {
          void queryClient.invalidateQueries();
        }}
      />
    </div>
  );
}
