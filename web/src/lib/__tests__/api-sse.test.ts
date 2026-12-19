import { NextRequest } from "next/server";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  DELETE as proxyDelete,
  GET as proxyGet,
  PATCH as proxyPatch,
  POST as proxyPost,
  PUT as proxyPut,
} from "@/app/api/[...path]/route";
import {
  api,
  ApiError,
  CSRF_HEADER_NAME,
  CSRF_HEADER_VALUE,
  flushSseBuffer,
  parseSseChunk,
  streamChat,
  streamChatResume,
} from "@/lib/api";
import type { SseEvent } from "@/lib/types";

function makeStream(chunks: string[]): ReadableStream<Uint8Array> {
  const encoder = new TextEncoder();
  return new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of chunks) {
        controller.enqueue(encoder.encode(chunk));
      }
      controller.close();
    },
  });
}

afterEach(() => {
  vi.restoreAllMocks();
});

describe("SSE parser and API client", () => {
  it("parses split SSE chunks, CRLF boundaries, multi-line data, and ignores comment heartbeats", () => {
    const rawStream = [
      ": heartbeat ping\r",
      "\n\r\n",
      "event: session_ready\r\n",
      "id: evt-1\r\n",
      'data: {"session_id":"s1",',
      '\r\ndata: "status":"active"}\r',
      "\n\r\n",
      "event: chart_block\n",
      'data: {"title":"花费',
      '趋势"}\n\n',
      "event: turn_saved\n",
      'data: {"turn_id":"t1"}',
    ];

    let rest = "";
    const collected: SseEvent[] = [];
    for (const chunk of rawStream) {
      const result = parseSseChunk(rest, chunk);
      rest = result.rest;
      collected.push(...result.events);
    }
    collected.push(...flushSseBuffer(rest));

    expect(collected).toHaveLength(3);
    expect(collected[0]).toEqual({
      event: "session_ready",
      id: "evt-1",
      data: { session_id: "s1", status: "active" },
    });
    expect(collected[1]).toEqual({
      event: "chart_block",
      data: { title: "花费趋势" },
    });
    expect(collected[2]).toEqual({
      event: "turn_saved",
      data: { turn_id: "t1" },
    });
  });

  it("sends same-origin credentials and X-Requested-With on mutating requests, and parses ApiError", async () => {
    const fetchMock = vi
      .spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ id: "u1", email: "a@b.com" }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
      )
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ id: "u1", email: "a@b.com" }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
      )
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            detail: {
              code: "ACCOUNT_NOT_ACTIVE",
              message: "账号待管理员审批",
              details: { status: "pending_approval" },
            },
          }),
          {
            status: 403,
            headers: { "Content-Type": "application/json" },
          },
        ),
      );

    await api.getMe();
    const [getUrl, getInit] = fetchMock.mock.calls[0];
    expect(getUrl).toBe("/api/v1/auth/me");
    expect(getInit?.credentials).toBe("same-origin");
    expect(new Headers(getInit?.headers).get(CSRF_HEADER_NAME)).toBeNull();

    await api.login({ email: "a@b.com", password: "password123" });
    const [postUrl, postInit] = fetchMock.mock.calls[1];
    expect(postUrl).toBe("/api/v1/auth/login");
    expect(postInit?.method).toBe("POST");
    expect(postInit?.credentials).toBe("same-origin");
    expect(new Headers(postInit?.headers).get(CSRF_HEADER_NAME)).toBe(CSRF_HEADER_VALUE);

    await expect(api.listSessions()).rejects.toSatisfy((err: unknown) => {
      expect(err).toBeInstanceOf(ApiError);
      const apiErr = err as ApiError;
      expect(apiErr.status).toBe(403);
      expect(apiErr.code).toBe("ACCOUNT_NOT_ACTIVE");
      expect(apiErr.message).toBe("账号待管理员审批");
      expect(apiErr.details).toEqual({ status: "pending_approval" });
      return true;
    });
  });

  it("streams chat and resume SSE events incrementally with CSRF header", async () => {
    const fetchMock = vi
      .spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(
        new Response(
          makeStream([
            'event: mode_selected\ndata: {"mode":"deep"}\n\n',
            'event: outline_interrupt\ndata: {"objective":"分析留存"}\n\n',
          ]),
          {
            status: 200,
            headers: { "Content-Type": "text/event-stream" },
          },
        ),
      )
      .mockResolvedValueOnce(
        new Response(
          makeStream(['event: turn_saved\ndata: {"turn_id":"turn_9"}\n\n']),
          {
            status: 200,
            headers: { "Content-Type": "text/event-stream" },
          },
        ),
      );

    const events: SseEvent[] = [];
    await streamChat({ question: "分析近30天留存", mode: "deep" }, (evt) => events.push(evt));
    expect(events.map((e) => e.event)).toEqual(["mode_selected", "outline_interrupt"]);

    const [, init] = fetchMock.mock.calls[0];
    const reqHeaders = new Headers(init?.headers);
    expect(reqHeaders.get(CSRF_HEADER_NAME)).toBe(CSRF_HEADER_VALUE);
    expect(reqHeaders.get("Accept")).toBe("text/event-stream");

    const resumed: SseEvent[] = [];
    await streamChatResume(
      { session_id: "sess_1", outline_decision: { action: "approve" } },
      (evt) => resumed.push(evt),
    );
    expect(resumed).toEqual([{ event: "turn_saved", data: { turn_id: "turn_9" } }]);
  });
});

describe("same-origin streaming API proxy route", () => {
  it("preserves Set-Cookie headers and disables buffering for text/event-stream responses", async () => {
    const upstreamHeaders = new Headers({
      "content-type": "text/event-stream; charset=utf-8",
    });
    upstreamHeaders.append("set-cookie", "dp_session=opaque1; HttpOnly; SameSite=Lax; Path=/");
    upstreamHeaders.append("set-cookie", "dp_theme=light; Path=/");

    vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      new Response(makeStream(['event: session_ready\ndata: {"session_id":"s1"}\n\n']), {
        status: 200,
        headers: upstreamHeaders,
      }),
    );

    const req = new NextRequest("http://localhost:3000/api/v1/chat/stream?foo=bar", {
      method: "POST",
      headers: {
        cookie: "dp_session=existing",
        "content-type": "application/json",
        "x-requested-with": "DataPilot",
        origin: "http://localhost:3000",
      },
      body: JSON.stringify({ question: "hello" }),
    });

    const res = await proxyPost(req, {
      params: Promise.resolve({ path: ["v1", "chat", "stream"] }),
    });

    expect(res.status).toBe(200);
    expect(res.headers.get("Cache-Control")).toBe("no-cache, no-transform");
    expect(res.headers.get("X-Accel-Buffering")).toBe("no");
    expect(res.headers.getSetCookie()).toEqual([
      "dp_session=opaque1; HttpOnly; SameSite=Lax; Path=/",
      "dp_theme=light; Path=/",
    ]);
    expect(await res.text()).toContain("session_ready");
  });

  it("returns 502 BACKEND_UNAVAILABLE when upstream FastAPI is unreachable", async () => {
    vi.spyOn(globalThis, "fetch").mockRejectedValueOnce(new TypeError("fetch failed"));

    const req = new NextRequest("http://localhost:3000/api/v1/auth/me", { method: "GET" });
    const res = await proxyGet(req, {
      params: Promise.resolve({ path: ["v1", "auth", "me"] }),
    });

    expect(res.status).toBe(502);
    const body = (await res.json()) as { code: string; message: string };
    expect(body.code).toBe("BACKEND_UNAVAILABLE");
    expect(body.message).toContain("后端服务暂不可用");
  });

  it("supports PUT, PATCH, and DELETE forwarding with query parameters", async () => {
    const fetchMock = vi
      .spyOn(globalThis, "fetch")
      .mockImplementation(async () => new Response(JSON.stringify({ ok: true }), { status: 200 }));

    const ctx = { params: Promise.resolve({ path: ["v1", "admin", "users", "u1", "status"] }) };
    await proxyPut(
      new NextRequest("http://localhost:3000/api/v1/admin/users/u1/status?dry=1", {
        method: "PUT",
        body: JSON.stringify({ status: "active" }),
      }),
      ctx,
    );
    await proxyPatch(
      new NextRequest("http://localhost:3000/api/v1/admin/users/u1/status", {
        method: "PATCH",
        body: JSON.stringify({ status: "disabled" }),
      }),
      ctx,
    );
    await proxyDelete(
      new NextRequest("http://localhost:3000/api/v1/admin/users/u1/status", { method: "DELETE" }),
      ctx,
    );

    expect(fetchMock).toHaveBeenCalledTimes(3);
    expect(String(fetchMock.mock.calls[0][0])).toBe(
      "http://127.0.0.1:8000/api/v1/admin/users/u1/status?dry=1",
    );
    expect(fetchMock.mock.calls[0][1]?.method).toBe("PUT");
    expect(fetchMock.mock.calls[1][1]?.method).toBe("PATCH");
    expect(fetchMock.mock.calls[2][1]?.method).toBe("DELETE");
  });

  it("rejects path traversal, separators, empty segments, and control chars with 400 without calling fetch", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch");
    const invalidPaths: string[][] = [
      ["..", "openapi.json"],
      [".", "v1"],
      ["v1", "a/b"],
      ["v1", "a\\b"],
      ["v1", ""],
      ["v1", "bad\u0000seg"],
      [],
    ];

    for (const segments of invalidPaths) {
      const req = new NextRequest("http://localhost:3000/api/test", { method: "GET" });
      const res = await proxyGet(req, {
        params: Promise.resolve({ path: segments }),
      });

      expect(res.status).toBe(400);
      const body = (await res.json()) as { code: string; message: string };
      expect(body).toEqual({
        code: "INVALID_PROXY_PATH",
        message: "非法的代理路径",
      });
    }

    expect(fetchMock).not.toHaveBeenCalled();
  });
});
