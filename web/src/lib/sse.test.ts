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
        "问题\"}\r\n\r\nevent: report_block\ndata: {\"step\":2,\"data\":{\"block\":{\"block_id\":\"b1\",\"kind\":\"table\"}}}\n\n",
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
