import { NextRequest, NextResponse } from "next/server";

export const dynamic = "force-dynamic";
export const runtime = "nodejs";

const FORWARDED_REQUEST_HEADERS = [
  "cookie",
  "content-type",
  "accept",
  "x-requested-with",
  "origin",
  "user-agent",
] as const;

const HOP_BY_HOP_RESPONSE_HEADERS = new Set([
  "connection",
  "keep-alive",
  "proxy-authenticate",
  "proxy-authorization",
  "te",
  "trailer",
  "transfer-encoding",
  "upgrade",
  "content-encoding",
  "content-length",
  "set-cookie",
]);

type RouteContext = {
  params: Promise<{ path: string[] }>;
};

function resolveBackendBaseUrl(): string {
  const raw = process.env.BACKEND_URL?.trim() || "http://127.0.0.1:8000";
  return raw.replace(/\/+$/, "");
}

function isValidProxySegment(segment: string): boolean {
  if (!segment || segment === "." || segment === "..") {
    return false;
  }
  for (let i = 0; i < segment.length; i += 1) {
    const code = segment.charCodeAt(i);
    // Reject ASCII control characters (0x00-0x1f, 0x7f), forward slash (0x2f), and backslash (0x5c).
    if (code <= 0x1f || code === 0x7f || code === 0x2f || code === 0x5c) {
      return false;
    }
  }
  return true;
}

function buildUpstreamUrl(req: NextRequest, segments: string[]): string | null {
  if (!Array.isArray(segments) || segments.length === 0) {
    return null;
  }
  if (!segments.every(isValidProxySegment)) {
    return null;
  }

  let base: URL;
  try {
    base = new URL(resolveBackendBaseUrl());
  } catch {
    return null;
  }

  const basePath = base.pathname.replace(/\/+$/, "");
  const expectedPrefix = `${basePath}/api/`;
  const safePath = segments.map((segment) => encodeURIComponent(segment)).join("/");
  const target = new URL(`${expectedPrefix}${safePath}${req.nextUrl.search}`, base);

  if (target.origin !== base.origin || !target.pathname.startsWith(expectedPrefix)) {
    return null;
  }
  return target.toString();
}

function copyRequestHeaders(req: NextRequest): Headers {
  const headers = new Headers();
  for (const name of FORWARDED_REQUEST_HEADERS) {
    const value = req.headers.get(name);
    if (value !== null) {
      headers.set(name, value);
    }
  }
  return headers;
}

function copyResponseHeaders(upstream: Response): Headers {
  const headers = new Headers();
  upstream.headers.forEach((value, key) => {
    if (!HOP_BY_HOP_RESPONSE_HEADERS.has(key.toLowerCase())) {
      headers.append(key, value);
    }
  });

  const setCookies =
    typeof upstream.headers.getSetCookie === "function" ? upstream.headers.getSetCookie() : [];
  for (const cookie of setCookies) {
    headers.append("set-cookie", cookie);
  }

  const contentType = upstream.headers.get("content-type")?.toLowerCase() ?? "";
  if (contentType.includes("text/event-stream")) {
    headers.set("Cache-Control", "no-cache, no-transform");
    headers.set("X-Accel-Buffering", "no");
  }

  return headers;
}

async function proxyRequest(req: NextRequest, context: RouteContext): Promise<Response> {
  const { path } = await context.params;
  const targetUrl = buildUpstreamUrl(req, path);
  if (targetUrl === null) {
    return NextResponse.json(
      {
        code: "INVALID_PROXY_PATH",
        message: "非法的代理路径",
      },
      { status: 400 },
    );
  }
  const method = req.method.toUpperCase();
  const headers = copyRequestHeaders(req);

  let body: ArrayBuffer | undefined;
  if (method !== "GET" && method !== "HEAD") {
    const raw = await req.arrayBuffer();
    if (raw.byteLength > 0) {
      body = raw;
    }
  }

  try {
    const upstream = await fetch(targetUrl, {
      method,
      headers,
      body,
      redirect: "manual",
      cache: "no-store",
      signal: req.signal,
    });

    const responseHeaders = copyResponseHeaders(upstream);
    return new Response(upstream.body, {
      status: upstream.status,
      statusText: upstream.statusText,
      headers: responseHeaders,
    });
  } catch (error) {
    if (req.signal.aborted || (error instanceof Error && error.name === "AbortError")) {
      return new Response(null, { status: 499 });
    }
    return NextResponse.json(
      {
        code: "BACKEND_UNAVAILABLE",
        message: "后端服务暂不可用，请确认 FastAPI 已启动",
      },
      { status: 502 },
    );
  }
}

export async function GET(req: NextRequest, context: RouteContext): Promise<Response> {
  return proxyRequest(req, context);
}

export async function POST(req: NextRequest, context: RouteContext): Promise<Response> {
  return proxyRequest(req, context);
}

export async function PUT(req: NextRequest, context: RouteContext): Promise<Response> {
  return proxyRequest(req, context);
}

export async function PATCH(req: NextRequest, context: RouteContext): Promise<Response> {
  return proxyRequest(req, context);
}

export async function DELETE(req: NextRequest, context: RouteContext): Promise<Response> {
  return proxyRequest(req, context);
}
