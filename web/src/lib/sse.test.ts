import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError, setUnauthorizedHandler } from "./api";
import { SseStreamParser, streamAgentAsk } from "./sse";
import type { AgentStreamEvent } from "./types";

describe("SseStreamParser", () => {
  it("handles partial TCP chunks, : ping heartbeats, CRLF, and structured error events", () => {
    const parser = new SseStreamParser();
    const received: AgentStreamEvent[] = [];

    received.push(
      ...parser.push(": ping\r\n\r\nevent: thinking\r\ndata: {\"step\":1,\"message\":\"分析"),
    );
    expect(received).toHaveLength(0);

    received.push(
      ...parser.push(
        "问题\"}\r\n\r\nevent: report_block\ndata: {\"step\":2,\"block\":{\"block_id\":\"b1\",\"kind\":\"table\"}}\n\n",
      ),
    );
    expect(received).toHaveLength(2);
    expect(received[0]).toMatchObject({ event: "thinking", step: 1, message: "分析问题" });
    expect(received[1].event).toBe("report_block");
    expect((received[1].data.block as { block_id: string }).block_id).toBe("b1");

    received.push(
      ...parser.push(
        "event: error\ndata: {\"code\":\"SESSION_CONFLICT\",\"message\":\"并发冲突\"}\n\n",
      ),
    );
    expect(received[2]).toMatchObject({
      event: "error",
      message: "并发冲突",
      data: { code: "SESSION_CONFLICT", message: "并发冲突" },
    });
  });

  it("parses flat waiting_user, judge_start, judge_result, and replace_previous report_block", () => {
    const parser = new SseStreamParser();
    const events = parser.push(
      'event: waiting_user\ndata: {"step":1,"message":"确认大纲？","session_id":"s_deep","pending_ask":{"tool_call_id":"ask_1","question":"确认大纲？","outline":["1. 趋势"],"options":["开始"]}}\n\n' +
        'event: judge_start\ndata: {"step":4,"message":"独立裁判核查中"}\n\n' +
        'event: judge_result\ndata: {"step":4,"message":"发现硬错","judge_review":{"status":"revise","issues":[{"category":"formula_mismatch","severity":"high","finding":"漏过滤"}],"revised":false,"revision_steps":0,"summary":"发现硬错"}}\n\n' +
        'event: report_block\ndata: {"step":6,"block":{"block_id":"b_new","kind":"table","obj_id":"obj_2"},"replace_previous":true}\n\n',
    );
    expect(events.map((e) => e.event)).toEqual([
      "waiting_user",
      "judge_start",
      "judge_result",
      "report_block",
    ]);
    expect((events[0].data.pending_ask as { tool_call_id: string }).tool_call_id).toBe("ask_1");
    expect((events[2].data.judge_review as { status: string }).status).toBe("revise");
    expect(events[3].data.replace_previous).toBe(true);
  });
});

describe("streamAgentAsk", () => {
  const originalFetch = globalThis.fetch;

  afterEach(() => {
    globalThis.fetch = originalFetch;
    vi.restoreAllMocks();
  });

  it("streams events via fetch ReadableStream with Authorization & X-Actor headers", async () => {
    const encoder = new TextEncoder();
    const chunks = [
      encoder.encode(": ping\n\nevent: tool_start\ndata: {\"step\":1,\"tool_name\":\"run_sql\"}\n\n"),
      encoder.encode(
        "event: final\ndata: {\"session_id\":\"s1\",\"answer\":\"总花费 $100.00\",\"report_blocks\":[]}\n\n",
      ),
    ];

    const stream = new ReadableStream<Uint8Array>({
      start(controller) {
        for (const chunk of chunks) {
          controller.enqueue(chunk);
        }
        controller.close();
      },
    });

    const mockFetch = vi.fn().mockResolvedValue(
      new Response(stream, {
        status: 200,
        headers: { "Content-Type": "text/event-stream" },
      }),
    );
    globalThis.fetch = mockFetch as unknown as typeof fetch;

    const storage = new Map<string, string>();
    vi.stubGlobal("sessionStorage", {
      getItem: (k: string) => storage.get(`s:${k}`) ?? null,
      setItem: (k: string, v: string) => storage.set(`s:${k}`, v),
      removeItem: (k: string) => storage.delete(`s:${k}`),
    });
    vi.stubGlobal("localStorage", {
      getItem: (k: string) => storage.get(`l:${k}`) ?? null,
      setItem: (k: string, v: string) => storage.set(`l:${k}`, v),
    });
    storage.set("s:datapilot_admin_token", "demo-token-123");
    storage.set("l:datapilot_actor", "analyst_a");

    const events: AgentStreamEvent[] = [];
    await streamAgentAsk(
      { question: "昨天花费多少", enable_visualization: false },
      { onEvent: (ev) => events.push(ev) },
    );

    expect(mockFetch).toHaveBeenCalledTimes(1);
    const [, init] = mockFetch.mock.calls[0] as [string, RequestInit];
    const headers = init.headers as Record<string, string>;
    expect(headers.Authorization).toBe("Bearer demo-token-123");
    expect(headers["X-Actor"]).toBe("analyst_a");
    expect(events).toHaveLength(2);
    expect(events[0]).toMatchObject({ event: "tool_start", tool_name: "run_sql" });
    expect(events[1]).toMatchObject({
      event: "final",
      data: { session_id: "s1", answer: "总花费 $100.00" },
    });
  });

  it("triggers unauthorized handler and throws ApiError on pre-stream HTTP 401", async () => {
    const onUnauth = vi.fn();
    setUnauthorizedHandler(onUnauth);
    globalThis.fetch = vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ code: "UNAUTHORIZED", message: "令牌无效" }), {
        status: 401,
        headers: { "Content-Type": "application/json" },
      }),
    ) as unknown as typeof fetch;

    await expect(
      streamAgentAsk({ question: "test" }, { onEvent: () => {} }),
    ).rejects.toBeInstanceOf(ApiError);
    expect(onUnauth).toHaveBeenCalledTimes(1);
  });
});
