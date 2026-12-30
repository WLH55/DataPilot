/**
 * Fetch + ReadableStream + AbortController SSE client for `POST /api/v1/agent/ask/stream`.
 */

import { ApiError, getStoredActor, getStoredToken, triggerUnauthorized } from "./api";
import type { AgentAskStreamRequest, AgentStreamEvent, AgentStreamEventKind } from "./types";

const KNOWN_EVENTS = new Set<AgentStreamEventKind>([
  "thinking",
  "tool_start",
  "tool_result",
  "report_block",
  "final",
  "error",
]);

function normalizeEventKind(rawEvent: string | null, parsedData: Record<string, unknown>): AgentStreamEventKind {
  const candidate = (rawEvent || (typeof parsedData.kind === "string" ? parsedData.kind : "") || "thinking").trim();
  if (KNOWN_EVENTS.has(candidate as AgentStreamEventKind)) {
    return candidate as AgentStreamEventKind;
  }
  return "thinking";
}

function parseFrame(rawFrame: string): AgentStreamEvent | null {
  const lines = rawFrame.split("\n");
  let eventName: string | null = null;
  const dataLines: string[] = [];

  for (const line of lines) {
    if (!line || line.startsWith(":")) {
      // Comment / heartbeat line (e.g. `: ping`)
      continue;
    }
    const colonIdx = line.indexOf(":");
    const field = colonIdx === -1 ? line : line.slice(0, colonIdx);
    let value = colonIdx === -1 ? "" : line.slice(colonIdx + 1);
    if (value.startsWith(" ")) {
      value = value.slice(1);
    }
    if (field === "event") {
      eventName = value;
    } else if (field === "data") {
      dataLines.push(value);
    }
  }

  if (dataLines.length === 0) {
    return null;
  }

  const rawData = dataLines.join("\n");
  let parsedData: Record<string, unknown>;
  try {
    const decoded: unknown = JSON.parse(rawData);
    if (typeof decoded === "object" && decoded !== null && !Array.isArray(decoded)) {
      parsedData = decoded as Record<string, unknown>;
    } else {
      parsedData = { value: decoded };
    }
  } catch {
    parsedData = { raw: rawData };
  }

  const event = normalizeEventKind(eventName, parsedData);
  const innerData =
    typeof parsedData.data === "object" &&
    parsedData.data !== null &&
    !Array.isArray(parsedData.data) &&
    event !== "final" &&
    event !== "error"
      ? (parsedData.data as Record<string, unknown>)
      : parsedData;

  return {
    event,
    step: typeof parsedData.step === "number" ? parsedData.step : undefined,
    message: typeof parsedData.message === "string" ? parsedData.message : undefined,
    tool_name: typeof parsedData.tool_name === "string" ? parsedData.tool_name : null,
    tool_call_id: typeof parsedData.tool_call_id === "string" ? parsedData.tool_call_id : null,
    data: innerData,
  };
}

export class SseStreamParser {
  private buffer = "";

  push(chunk: string): AgentStreamEvent[] {
    this.buffer += chunk.replace(/\r\n/g, "\n").replace(/\r/g, "\n");
    const events: AgentStreamEvent[] = [];
    let sepIdx = this.buffer.indexOf("\n\n");
    while (sepIdx !== -1) {
      const frame = this.buffer.slice(0, sepIdx);
      this.buffer = this.buffer.slice(sepIdx + 2);
      const parsed = parseFrame(frame);
      if (parsed) {
        events.push(parsed);
      }
      sepIdx = this.buffer.indexOf("\n\n");
    }
    return events;
  }

  flush(): AgentStreamEvent[] {
    if (!this.buffer.trim()) {
      this.buffer = "";
      return [];
    }
    const parsed = parseFrame(this.buffer);
    this.buffer = "";
    return parsed ? [parsed] : [];
  }
}

export interface StreamAgentAskOptions {
  onEvent: (event: AgentStreamEvent) => void;
  signal?: AbortSignal;
  endpoint?: string;
}

export async function streamAgentAsk(
  req: AgentAskStreamRequest,
  options: StreamAgentAskOptions,
): Promise<void> {
  const headers: Record<string, string> = {
    Accept: "text/event-stream",
    "Content-Type": "application/json",
    "X-Actor": encodeURIComponent(getStoredActor()),
  };
  const token = getStoredToken();
  if (token) {
    headers.Authorization = `Bearer ${token}`;
  }

  const res = await fetch(options.endpoint ?? "/api/v1/agent/ask/stream", {
    method: "POST",
    headers,
    body: JSON.stringify(req),
    signal: options.signal,
  });

  if (res.status === 401) {
    triggerUnauthorized();
  }

  if (!res.ok) {
    const headerRequestId = res.headers.get("X-Request-ID");
    const rawText = await res.text();
    let parsed: Record<string, unknown> = {};
    if (rawText) {
      try {
        const decoded: unknown = JSON.parse(rawText);
        if (typeof decoded === "object" && decoded !== null && !Array.isArray(decoded)) {
          parsed = decoded as Record<string, unknown>;
        } else {
          parsed = { message: rawText };
        }
      } catch {
        parsed = { message: rawText };
      }
    }
    const code = typeof parsed.code === "string" && parsed.code ? parsed.code : "HTTP_ERROR";
    const requestId =
      typeof parsed.request_id === "string" && parsed.request_id
        ? parsed.request_id
        : headerRequestId;
    const message =
      typeof parsed.message === "string" && parsed.message
        ? parsed.message
        : typeof parsed.detail === "string" && parsed.detail
          ? parsed.detail
          : `流式请求失败 (HTTP ${res.status})`;
    const issues = Array.isArray(parsed.issues) ? parsed.issues.map(String) : [];
    throw new ApiError(res.status, message, issues, code, requestId);
  }

  if (!res.body) {
    throw new ApiError(500, "浏览器不支持流式响应读取", [], "STREAM_UNSUPPORTED");
  }

  const reader = res.body.getReader();
  const decoder = new TextDecoder("utf-8");
  const parser = new SseStreamParser();

  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) {
        const tailText = decoder.decode();
        if (tailText) {
          for (const ev of parser.push(tailText)) {
            options.onEvent(ev);
          }
        }
        for (const ev of parser.flush()) {
          options.onEvent(ev);
        }
        break;
      }
      if (value) {
        const text = decoder.decode(value, { stream: true });
        for (const ev of parser.push(text)) {
          options.onEvent(ev);
        }
      }
    }
  } finally {
    reader.releaseLock();
  }
}
