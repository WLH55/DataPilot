// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ObjectRowsResponse } from "@/lib/types";

vi.mock("@/components/workbench/EChartCanvas", () => ({
  EChartCanvas: () => <div data-testid="mock-echart-canvas">Mock EChart</div>,
}));

import { WorkbenchPage } from "./WorkbenchPage";

function sseResponse(events: string[]): Response {
  const encoder = new TextEncoder();
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of events) {
        controller.enqueue(encoder.encode(chunk));
      }
      controller.close();
    },
  });
  return new Response(stream, {
    status: 200,
    headers: { "Content-Type": "text/event-stream" },
  });
}

function jsonEnvelope(data: unknown, status = 200): Response {
  return new Response(JSON.stringify({ code: "OK", message: "ok", data }), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function renderWorkbench(initialPath = "/workbench") {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[initialPath]}>
        <Routes>
          <Route path="/workbench" element={<WorkbenchPage />} />
          <Route path="/workbench/:sessionId" element={<WorkbenchPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const SAMPLE_ROWS_RESPONSE: ObjectRowsResponse = {
  session_id: "sess_deep_1",
  obj_id: "obj_2",
  source: "parquet",
  frozen_at: null,
  columns: [
    {
      key: "country_code",
      display_name: "国家",
      source_kind: "column",
      lane: "green",
      unit: null,
      metric_code: null,
      table_ref: "ds:db.ads",
      column_name: "country_code",
      is_masked: false,
      has_value_anchors: true,
      value_type: "categorical",
      semantic_role: "dimension",
    },
    {
      key: "cost_usd",
      display_name: "总花费 (USD)",
      source_kind: "metric",
      lane: "green",
      unit: "USD",
      metric_code: "ad_spend",
      table_ref: "ds:db.ads",
      column_name: null,
      is_masked: false,
      additivity: "additive",
      value_type: "numeric",
      semantic_role: "measure",
    },
  ],
  rows: [
    { country_code: "US", cost_usd: 1250 },
    { country_code: "JP", cost_usd: 640 },
  ],
  value_labels: { country_code: { US: "美国", JP: "日本" } },
  total_rows: 2,
  offset: 0,
  limit: 500,
  is_truncated: false,
  lane: "green",
  yellow_reasons: [],
  sql: "SELECT country_code, SUM(cost) AS cost_usd FROM db.ads GROUP BY country_code",
};

describe("WorkbenchPage interactive flows", () => {
  const originalFetch = globalThis.fetch;

  beforeEach(() => {
    window.HTMLElement.prototype.scrollIntoView = vi.fn();
    sessionStorage.clear();
    localStorage.clear();
  });

  afterEach(() => {
    cleanup();
    globalThis.fetch = originalFetch;
    vi.restoreAllMocks();
  });

  it("switches to deep mode, renders waiting_user outline, resumes, replaces chart, and shows judge banner", async () => {
    const user = userEvent.setup();
    const askBodies: Array<Record<string, unknown>> = [];
    const pendingAskPayload = {
      tool_call_id: "ask_1",
      turn_question: "分析上周美区花费波动原因",
      question: "是否按以下两步展开深度分析？",
      mode: "deep",
      enable_visualization: true,
      outline: ["1. 拆解各国家花费趋势", "2. 对比单次点击成本变化"],
      options: ["按此大纲开始分析"],
    };
    const draftBlock = {
      block_id: "b_old",
      kind: "chart",
      title: "初版花费对比（未过滤）",
      obj_id: "obj_1",
      chart_spec: { chart_type: "bar", encodings: { x: "country_code", y: ["cost_usd"] } },
    };
    const revisedBlock = {
      block_id: "b_new",
      kind: "chart",
      title: "修正后各国花费对比",
      obj_id: "obj_2",
      chart_spec: { chart_type: "bar", encodings: { x: "country_code", y: ["cost_usd"] } },
    };
    const judgeReview = {
      status: "revise",
      model: "judge-test",
      issues: [
        {
          category: "filter_omission",
          severity: "high",
          finding: "初版漏过滤无效测试项目",
          suggestion: "补充项目过滤并重画图表",
        },
      ],
      revised: true,
      revision_steps: 2,
      summary: "已修正过滤条件并替换图表",
    };

    globalThis.fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.endsWith("/api/v1/health")) {
        return jsonEnvelope({
          status: "ok",
          env: "dev",
          auth_mode: "dev_anonymous",
          patrol_interval_minutes: 0,
        });
      }
      if (url.includes("/api/v1/semantic/domains")) {
        return jsonEnvelope([]);
      }
      if (url.includes("/api/v1/agent/sessions?") || url.endsWith("/api/v1/agent/sessions")) {
        return jsonEnvelope({ items: [], total: 0, limit: 50, offset: 0 });
      }
      if (url.includes("/api/v1/agent/reports")) {
        return jsonEnvelope({ items: [], total: 0, limit: 50, offset: 0 });
      }
      if (url.includes("/objects/") && url.includes("/rows")) {
        return jsonEnvelope(SAMPLE_ROWS_RESPONSE);
      }
      if (url.includes("/api/v1/agent/sessions/sess_deep_1") && !url.includes("/cancel-ask")) {
        return jsonEnvelope(
          askBodies.length <= 1
            ? {
                session_id: "sess_deep_1",
                actor: "default",
                domain_code: "investment_analysis",
                status: "waiting_user",
                version: 1,
                visible_table_refs: [],
                turns: [],
                data_objects: [],
                pending_ask: pendingAskPayload,
              }
            : {
                session_id: "sess_deep_1",
                actor: "default",
                domain_code: "investment_analysis",
                status: "completed",
                version: 2,
                visible_table_refs: [],
                turns: [
                  {
                    turn_index: 1,
                    user_question: "分析上周美区花费波动原因",
                    assistant_answer: "修正后总花费 US 为 $1,250.00，JP 为 $640.00。",
                    produced_obj_ids: ["obj_2"],
                    report_blocks: [revisedBlock],
                    judge_review: judgeReview,
                  },
                ],
                data_objects: [],
                pending_ask: null,
              },
        );
      }
      if (url.endsWith("/api/v1/agent/ask/stream")) {
        const body = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
        askBodies.push(body);
        if (askBodies.length === 1) {
          return sseResponse([
            `event: waiting_user\ndata: ${JSON.stringify({
              step: 1,
              message: "请确认分析大纲",
              session_id: "sess_deep_1",
              pending_ask: pendingAskPayload,
            })}\n\n`,
          ]);
        }
        return sseResponse([
          `event: report_block\ndata: ${JSON.stringify({ step: 2, block: draftBlock })}\n\n`,
          `event: judge_start\ndata: ${JSON.stringify({ step: 3, message: "独立裁判核查中" })}\n\n`,
          `event: judge_result\ndata: ${JSON.stringify({ step: 3, message: "发现硬错并修正", judge_review: judgeReview })}\n\n`,
          `event: report_block\ndata: ${JSON.stringify({
            step: 4,
            block: revisedBlock,
            replace_previous: true,
          })}\n\n`,
          `event: final\ndata: ${JSON.stringify({
            session_id: "sess_deep_1",
            answer: "修正后总花费 US 为 $1,250.00，JP 为 $640.00。",
            report_blocks: [revisedBlock],
            data_objects: [],
            judge_review: judgeReview,
          })}\n\n`,
        ]);
      }
      return jsonEnvelope({});
    }) as unknown as typeof fetch;

    renderWorkbench();

    await user.click(screen.getByRole("button", { name: "深度分析" }));
    const textarea = screen.getByPlaceholderText(/输入业务分析问题/);
    await user.type(textarea, "分析上周美区花费波动原因");
    await user.click(screen.getByRole("button", { name: "发送" }));

    expect(await screen.findByText(/深度分析大纲确认/)).toBeInTheDocument();
    expect(screen.getByText("1. 拆解各国家花费趋势")).toBeInTheDocument();
    expect(askBodies[0]).toMatchObject({ mode: "deep", enable_visualization: true });

    await user.click(screen.getByRole("button", { name: "按此大纲开始分析" }));

    await waitFor(() => {
      expect(
        screen.getByRole("heading", { level: 4, name: "修正后各国花费对比" }),
      ).toBeInTheDocument();
    });
    expect(screen.queryByText("初版花费对比（未过滤）")).not.toBeInTheDocument();
    expect(screen.getAllByText(/已按独立审稿修正（2 步）/).length).toBeGreaterThanOrEqual(1);
    expect(askBodies[1]).toMatchObject({
      question: "按此大纲开始分析",
      session_id: "sess_deep_1",
      mode: "deep",
    });
  });

  it("cancels a waiting_user pause via cancel-ask endpoint and clears the outline card", async () => {
    const user = userEvent.setup();
    const cancelCalls: string[] = [];

    globalThis.fetch = vi.fn(async (input: RequestInfo | URL) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.endsWith("/api/v1/health")) {
        return jsonEnvelope({
          status: "ok",
          env: "dev",
          auth_mode: "dev_anonymous",
          patrol_interval_minutes: 0,
        });
      }
      if (url.includes("/api/v1/semantic/domains")) return jsonEnvelope([]);
      if (url.includes("/api/v1/agent/sessions?") || url.endsWith("/api/v1/agent/sessions")) {
        return jsonEnvelope({ items: [], total: 0, limit: 50, offset: 0 });
      }
      if (url.includes("/api/v1/agent/reports")) {
        return jsonEnvelope({ items: [], total: 0, limit: 50, offset: 0 });
      }
      if (url.includes("/cancel-ask")) {
        cancelCalls.push(url);
        return jsonEnvelope({ session_id: "sess_cancel", status: "active", cancelled: true });
      }
      if (url.includes("/api/v1/agent/sessions/sess_cancel")) {
        return jsonEnvelope({
          session_id: "sess_cancel",
          actor: "default",
          domain_code: null,
          status: "waiting_user",
          version: 1,
          visible_table_refs: [],
          turns: [],
          data_objects: [],
          pending_ask: {
            tool_call_id: "ask_cancel",
            turn_question: "帮我拆解留存",
            question: "确认拆解维度？",
            mode: "deep",
            enable_visualization: true,
            outline: ["1. 按渠道看 7 日留存"],
            options: ["确认"],
          },
        });
      }
      return jsonEnvelope({});
    }) as unknown as typeof fetch;

    renderWorkbench("/workbench/sess_cancel");

    expect(await screen.findByText(/深度分析大纲确认/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "取消本次分析" }));

    await waitFor(() => {
      expect(cancelCalls).toHaveLength(1);
      expect(screen.queryByRole("button", { name: "取消本次分析" })).not.toBeInTheDocument();
    });
    expect(screen.getByText(/已取消本次深度分析大纲确认/)).toBeInTheDocument();
  });

  it("opens the access token modal when an API call returns HTTP 401", async () => {
    globalThis.fetch = vi.fn(async (input: RequestInfo | URL) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.endsWith("/api/v1/health")) {
        return jsonEnvelope({
          status: "ok",
          env: "dev",
          auth_mode: "token",
          patrol_interval_minutes: 0,
        });
      }
      return new Response(JSON.stringify({ code: "UNAUTHORIZED", message: "令牌无效" }), {
        status: 401,
        headers: { "Content-Type": "application/json" },
      });
    }) as unknown as typeof fetch;

    renderWorkbench();

    expect(await screen.findByText("访问令牌配置")).toBeInTheDocument();
    expect(screen.getByPlaceholderText("输入 Bearer Token")).toBeInTheDocument();
  });

  it("clears streamed preview chart when final payload authoritatively returns empty report_blocks", async () => {
    const user = userEvent.setup();
    const staleBlock = {
      block_id: "b_rolled_back",
      kind: "chart",
      title: "返工中途草稿图表",
      obj_id: "obj_2",
      chart_spec: { chart_type: "bar", encodings: { x: "country_code", y: ["cost_usd"] } },
    };

    globalThis.fetch = vi.fn(async (input: RequestInfo | URL) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.endsWith("/api/v1/health")) {
        return jsonEnvelope({
          status: "ok",
          env: "dev",
          auth_mode: "dev_anonymous",
          patrol_interval_minutes: 0,
        });
      }
      if (url.includes("/api/v1/semantic/domains")) return jsonEnvelope([]);
      if (url.includes("/api/v1/agent/sessions?") || url.endsWith("/api/v1/agent/sessions")) {
        return jsonEnvelope({ items: [], total: 0, limit: 50, offset: 0 });
      }
      if (url.includes("/api/v1/agent/reports")) {
        return jsonEnvelope({ items: [], total: 0, limit: 50, offset: 0 });
      }
      if (url.includes("/objects/") && url.includes("/rows")) {
        return jsonEnvelope(SAMPLE_ROWS_RESPONSE);
      }
      if (url.includes("/api/v1/agent/sessions/sess_rb_1")) {
        return jsonEnvelope({
          session_id: "sess_rb_1",
          actor: "default",
          domain_code: "investment_analysis",
          status: "completed",
          version: 1,
          visible_table_refs: [],
          turns: [
            {
              turn_index: 1,
              user_question: "检查异常返工回滚",
              assistant_answer: "返工已回滚，最终无有效图表。",
              produced_obj_ids: [],
              report_blocks: [],
              judge_review: null,
            },
          ],
          data_objects: [],
          pending_ask: null,
        });
      }
      if (url.endsWith("/api/v1/agent/ask/stream")) {
        return sseResponse([
          `event: report_block\ndata: ${JSON.stringify({ step: 1, block: staleBlock })}\n\n`,
          `event: final\ndata: ${JSON.stringify({
            session_id: "sess_rb_1",
            answer: "返工已回滚，最终无有效图表。",
            report_blocks: [],
            data_objects: [],
          })}\n\n`,
        ]);
      }
      return jsonEnvelope({});
    }) as unknown as typeof fetch;

    renderWorkbench();

    const textarea = screen.getByPlaceholderText(/输入业务分析问题/);
    await user.type(textarea, "检查异常返工回滚");
    await user.click(screen.getByRole("button", { name: "发送" }));

    expect(await screen.findByText(/返工已回滚，最终无有效图表/)).toBeInTheDocument();
    await waitFor(() => {
      expect(screen.queryByText("返工中途草稿图表")).not.toBeInTheDocument();
    });
  });
});
