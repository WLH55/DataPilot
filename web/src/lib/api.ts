import type {
  AdminUserItem,
  ApproveUserRequest,
  AuditTraceItem,
  AuthUser,
  CatalogSummary,
  ChatResumeRequest,
  ChatSessionDetail,
  ChatSessionSummary,
  ChatStreamRequest,
  ChatTurnRecord,
  DatasourceAssetItem,
  DemoAccountHint,
  LoginRequest,
  ObjectRowsResponse,
  PaginatedResponse,
  PreferencesResponse,
  RegisterRequest,
  RejectUserRequest,
  ReportSummary,
  RolePolicyItem,
  SemanticTableAssetItem,
  SqlAuditLogItem,
  SseEvent,
  UpdateUserPermissionsRequest,
  UpdateUserStatusRequest,
  UserPreferenceRecord,
  UserStatus,
} from "./types";

const MUTATING_METHODS = new Set(["POST", "PUT", "PATCH", "DELETE"]);
export const CSRF_HEADER_NAME = "X-Requested-With";
export const CSRF_HEADER_VALUE = "DataPilot";

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly details?: Record<string, unknown>;

  constructor(
    status: number,
    code: string,
    message: string,
    details?: Record<string, unknown>,
  ) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.details = details;
    Object.setPrototypeOf(this, ApiError.prototype);
  }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

async function parseApiError(response: Response): Promise<ApiError> {
  const fallbackMessage = response.statusText || `请求失败 (${response.status})`;
  let code = `HTTP_${response.status}`;
  let message = fallbackMessage;
  let details: Record<string, unknown> | undefined;

  const contentType = response.headers.get("content-type") ?? "";
  if (contentType.includes("application/json")) {
    try {
      const parsed: unknown = await response.json();
      if (isRecord(parsed)) {
        const body = isRecord(parsed.detail) ? parsed.detail : parsed;
        if (typeof body.code === "string" && body.code.trim()) {
          code = body.code;
        }
        if (typeof body.message === "string" && body.message.trim()) {
          message = body.message;
        } else if (typeof parsed.detail === "string" && parsed.detail.trim()) {
          message = parsed.detail;
        }
        if (isRecord(body.details)) {
          details = body.details;
        }
      }
    } catch {
      // Keep status fallback when error JSON is malformed.
    }
  } else {
    try {
      const text = (await response.text()).trim();
      if (text) {
        message = text.slice(0, 300);
      }
    } catch {
      // Ignore unreadable body.
    }
  }

  return new ApiError(response.status, code, message, details);
}

function buildQueryString(
  params?: Record<string, string | number | boolean | null | undefined>,
): string {
  if (!params) {
    return "";
  }
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== null && value !== "") {
      search.set(key, String(value));
    }
  }
  const encoded = search.toString();
  return encoded ? `?${encoded}` : "";
}

export interface RequestOptions {
  method?: "GET" | "POST" | "PUT" | "PATCH" | "DELETE";
  body?: unknown;
  signal?: AbortSignal;
  headers?: Record<string, string>;
}

export async function apiFetch<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const method = (options.method ?? "GET").toUpperCase();
  const headers = new Headers(options.headers);
  headers.set("Accept", "application/json");

  if (MUTATING_METHODS.has(method)) {
    headers.set(CSRF_HEADER_NAME, CSRF_HEADER_VALUE);
  }

  let body: string | undefined;
  if (options.body !== undefined) {
    headers.set("Content-Type", "application/json");
    body = JSON.stringify(options.body);
  }

  const response = await fetch(path, {
    method,
    credentials: "same-origin",
    headers,
    body,
    signal: options.signal,
  });

  if (!response.ok) {
    throw await parseApiError(response);
  }

  if (response.status === 204) {
    return undefined as T;
  }

  const text = await response.text();
  if (!text.trim()) {
    return undefined as T;
  }
  return JSON.parse(text) as T;
}

function parseSseFrame(frame: string): SseEvent | null {
  let eventName = "message";
  let eventId: string | undefined;
  const dataLines: string[] = [];

  for (const rawLine of frame.split("\n")) {
    if (!rawLine || rawLine.startsWith(":")) {
      continue;
    }
    const colonIdx = rawLine.indexOf(":");
    const field = colonIdx === -1 ? rawLine : rawLine.slice(0, colonIdx);
    let value = colonIdx === -1 ? "" : rawLine.slice(colonIdx + 1);
    if (value.startsWith(" ")) {
      value = value.slice(1);
    }

    if (field === "event") {
      eventName = value || "message";
    } else if (field === "data") {
      dataLines.push(value);
    } else if (field === "id") {
      eventId = value;
    }
  }

  if (dataLines.length === 0) {
    return null;
  }

  const joined = dataLines.join("\n");
  let data: Record<string, unknown>;
  try {
    const parsed: unknown = JSON.parse(joined);
    data = isRecord(parsed) ? parsed : { value: parsed };
  } catch {
    data = { raw: joined };
  }

  return eventId !== undefined
    ? { event: eventName, data, id: eventId }
    : { event: eventName, data };
}

export interface ParsedSseResult {
  events: SseEvent[];
  rest: string;
}

/**
 * Incrementally parses SSE frames from arbitrary chunk boundaries.
 * Preserves a trailing `\r` across chunk splits so `\r\n` never tears in half.
 */
export function parseSseChunk(buffer: string, chunk: string): ParsedSseResult {
  const combined = buffer + chunk;
  const hasTrailingCr = combined.endsWith("\r");
  const processable = hasTrailingCr ? combined.slice(0, -1) : combined;
  const normalized = processable.replace(/\r\n/g, "\n").replace(/\r/g, "\n");
  const frames = normalized.split("\n\n");
  const tail = frames.pop() ?? "";
  const rest = hasTrailingCr ? `${tail}\r` : tail;

  const events: SseEvent[] = [];
  for (const frame of frames) {
    const parsed = parseSseFrame(frame);
    if (parsed !== null) {
      events.push(parsed);
    }
  }
  return { events, rest };
}

export function flushSseBuffer(buffer: string): SseEvent[] {
  const trimmed = buffer.replace(/\r\n/g, "\n").replace(/\r/g, "\n").trim();
  if (!trimmed) {
    return [];
  }
  const parsed = parseSseFrame(trimmed);
  return parsed ? [parsed] : [];
}

async function consumeSseStream(
  path: string,
  payload: unknown,
  onEvent: (event: SseEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  const response = await fetch(path, {
    method: "POST",
    credentials: "same-origin",
    headers: {
      "Content-Type": "application/json",
      Accept: "text/event-stream",
      [CSRF_HEADER_NAME]: CSRF_HEADER_VALUE,
    },
    body: JSON.stringify(payload),
    signal,
  });

  if (!response.ok) {
    throw await parseApiError(response);
  }
  if (!response.body) {
    throw new ApiError(502, "EMPTY_SSE_STREAM", "服务端未返回事件流内容");
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let rest = "";

  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) {
        break;
      }
      const text = decoder.decode(value, { stream: true });
      const parsed = parseSseChunk(rest, text);
      rest = parsed.rest;
      for (const evt of parsed.events) {
        onEvent(evt);
      }
    }

    const tailText = decoder.decode();
    if (tailText) {
      const parsed = parseSseChunk(rest, tailText);
      rest = parsed.rest;
      for (const evt of parsed.events) {
        onEvent(evt);
      }
    }
    for (const evt of flushSseBuffer(rest)) {
      onEvent(evt);
    }
  } finally {
    reader.releaseLock();
  }
}

export function streamChat(
  payload: ChatStreamRequest,
  onEvent: (event: SseEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  return consumeSseStream("/api/v1/chat/stream", payload, onEvent, signal);
}

export function streamChatResume(
  payload: ChatResumeRequest,
  onEvent: (event: SseEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  return consumeSseStream("/api/v1/chat/resume/stream", payload, onEvent, signal);
}

// --- Auth API ---

export function register(payload: RegisterRequest): Promise<AuthUser> {
  return apiFetch<AuthUser>("/api/v1/auth/register", { method: "POST", body: payload });
}

export function login(payload: LoginRequest): Promise<AuthUser> {
  return apiFetch<AuthUser>("/api/v1/auth/login", { method: "POST", body: payload });
}

export function logout(): Promise<void> {
  return apiFetch<void>("/api/v1/auth/logout", { method: "POST" });
}

export function getMe(signal?: AbortSignal): Promise<AuthUser> {
  return apiFetch<AuthUser>("/api/v1/auth/me", { signal });
}

export async function getDemoAccounts(signal?: AbortSignal): Promise<DemoAccountHint[]> {
  const result = await apiFetch<
    DemoAccountHint[] | { items?: DemoAccountHint[]; accounts?: DemoAccountHint[] }
  >("/api/v1/auth/demo-accounts", { signal });
  if (Array.isArray(result)) {
    return result;
  }
  return result.items ?? result.accounts ?? [];
}

// --- Sessions, Reports, Objects, Preferences & Catalog API ---

export function listSessions(params?: {
  limit?: number;
  offset?: number;
  signal?: AbortSignal;
}): Promise<PaginatedResponse<ChatSessionSummary>> {
  const query = buildQueryString({ limit: params?.limit, offset: params?.offset });
  return apiFetch<PaginatedResponse<ChatSessionSummary>>(`/api/v1/sessions${query}`, {
    signal: params?.signal,
  });
}

export function getSession(sessionId: string, signal?: AbortSignal): Promise<ChatSessionDetail> {
  return apiFetch<ChatSessionDetail>(`/api/v1/sessions/${encodeURIComponent(sessionId)}`, {
    signal,
  });
}

export function deleteSession(sessionId: string): Promise<void> {
  return apiFetch<void>(`/api/v1/sessions/${encodeURIComponent(sessionId)}`, {
    method: "DELETE",
  });
}

export function listReports(params?: {
  limit?: number;
  offset?: number;
  signal?: AbortSignal;
}): Promise<PaginatedResponse<ReportSummary>> {
  const query = buildQueryString({ limit: params?.limit, offset: params?.offset });
  return apiFetch<PaginatedResponse<ReportSummary>>(`/api/v1/reports${query}`, {
    signal: params?.signal,
  });
}

export function getReport(turnId: string, signal?: AbortSignal): Promise<ChatTurnRecord> {
  return apiFetch<ChatTurnRecord>(`/api/v1/reports/${encodeURIComponent(turnId)}`, { signal });
}

export function getObjectRows(
  objId: string,
  params?: { turn_id?: string; offset?: number; limit?: number; signal?: AbortSignal },
): Promise<ObjectRowsResponse> {
  const query = buildQueryString({
    turn_id: params?.turn_id,
    offset: params?.offset,
    limit: params?.limit,
  });
  return apiFetch<ObjectRowsResponse>(
    `/api/v1/objects/${encodeURIComponent(objId)}/rows${query}`,
    { signal: params?.signal },
  );
}

export function listPreferences(signal?: AbortSignal): Promise<PreferencesResponse> {
  return apiFetch<PreferencesResponse>("/api/v1/preferences", { signal });
}

export function confirmPreference(id: string): Promise<UserPreferenceRecord> {
  return apiFetch<UserPreferenceRecord>(
    `/api/v1/preferences/${encodeURIComponent(id)}/confirm`,
    { method: "POST" },
  );
}

export function deactivatePreference(id: string): Promise<UserPreferenceRecord> {
  return apiFetch<UserPreferenceRecord>(
    `/api/v1/preferences/${encodeURIComponent(id)}/deactivate`,
    { method: "POST" },
  );
}

export function deletePreference(id: string): Promise<void> {
  return apiFetch<void>(`/api/v1/preferences/${encodeURIComponent(id)}`, {
    method: "DELETE",
  });
}

export function getCatalogSummary(signal?: AbortSignal): Promise<CatalogSummary> {
  return apiFetch<CatalogSummary>("/api/v1/catalog/summary", { signal });
}

// --- Admin API ---

export function listAdminUsers(params?: {
  status?: UserStatus;
  limit?: number;
  offset?: number;
  signal?: AbortSignal;
}): Promise<PaginatedResponse<AdminUserItem>> {
  const query = buildQueryString({
    status: params?.status,
    limit: params?.limit,
    offset: params?.offset,
  });
  return apiFetch<PaginatedResponse<AdminUserItem>>(`/api/v1/admin/users${query}`, {
    signal: params?.signal,
  });
}

export function approveAdminUser(
  userId: string,
  payload: ApproveUserRequest,
): Promise<AdminUserItem> {
  return apiFetch<AdminUserItem>(`/api/v1/admin/users/${encodeURIComponent(userId)}/approve`, {
    method: "POST",
    body: payload,
  });
}

export function rejectAdminUser(
  userId: string,
  payload: RejectUserRequest = {},
): Promise<AdminUserItem> {
  return apiFetch<AdminUserItem>(`/api/v1/admin/users/${encodeURIComponent(userId)}/reject`, {
    method: "POST",
    body: payload,
  });
}

export function updateAdminUserPermissions(
  userId: string,
  payload: UpdateUserPermissionsRequest,
): Promise<AdminUserItem> {
  return apiFetch<AdminUserItem>(
    `/api/v1/admin/users/${encodeURIComponent(userId)}/permissions`,
    {
      method: "PATCH",
      body: payload,
    },
  );
}

export function updateAdminUserStatus(
  userId: string,
  payload: UpdateUserStatusRequest,
): Promise<AdminUserItem> {
  return apiFetch<AdminUserItem>(`/api/v1/admin/users/${encodeURIComponent(userId)}/status`, {
    method: "PATCH",
    body: payload,
  });
}

export async function listAdminRoles(signal?: AbortSignal): Promise<RolePolicyItem[]> {
  const result = await apiFetch<RolePolicyItem[] | { items?: RolePolicyItem[] }>(
    "/api/v1/admin/roles",
    { signal },
  );
  return Array.isArray(result) ? result : (result.items ?? []);
}

export function listAdminSqlAudit(params?: {
  decision?: string;
  user_id?: string;
  limit?: number;
  offset?: number;
  signal?: AbortSignal;
}): Promise<PaginatedResponse<SqlAuditLogItem>> {
  const query = buildQueryString({
    decision: params?.decision,
    user_id: params?.user_id,
    limit: params?.limit,
    offset: params?.offset,
  });
  return apiFetch<PaginatedResponse<SqlAuditLogItem>>(`/api/v1/admin/audit/sql${query}`, {
    signal: params?.signal,
  });
}

export function listAdminAuditTraces(params?: {
  status?: string;
  user_id?: string;
  limit?: number;
  offset?: number;
  signal?: AbortSignal;
}): Promise<PaginatedResponse<AuditTraceItem>> {
  const query = buildQueryString({
    status: params?.status,
    user_id: params?.user_id,
    limit: params?.limit,
    offset: params?.offset,
  });
  return apiFetch<PaginatedResponse<AuditTraceItem>>(`/api/v1/admin/audit/traces${query}`, {
    signal: params?.signal,
  });
}

export function listAdminDatasources(params?: {
  limit?: number;
  offset?: number;
  signal?: AbortSignal;
}): Promise<PaginatedResponse<DatasourceAssetItem>> {
  const query = buildQueryString({ limit: params?.limit, offset: params?.offset });
  return apiFetch<PaginatedResponse<DatasourceAssetItem>>(
    `/api/v1/admin/assets/datasources${query}`,
    { signal: params?.signal },
  );
}

export function listAdminSemanticTables(params?: {
  datasource_id?: string;
  status?: string;
  limit?: number;
  offset?: number;
  signal?: AbortSignal;
}): Promise<PaginatedResponse<SemanticTableAssetItem>> {
  const query = buildQueryString({
    datasource_id: params?.datasource_id,
    status: params?.status,
    limit: params?.limit,
    offset: params?.offset,
  });
  return apiFetch<PaginatedResponse<SemanticTableAssetItem>>(
    `/api/v1/admin/assets/tables${query}`,
    { signal: params?.signal },
  );
}

export const api = {
  register,
  login,
  logout,
  getMe,
  getDemoAccounts,
  listSessions,
  getSession,
  deleteSession,
  listReports,
  getReport,
  getObjectRows,
  listPreferences,
  confirmPreference,
  deactivatePreference,
  deletePreference,
  getCatalogSummary,
  streamChat,
  streamChatResume,
  listAdminUsers,
  approveAdminUser,
  rejectAdminUser,
  updateAdminUserPermissions,
  updateAdminUserStatus,
  listAdminRoles,
  listAdminSqlAudit,
  listAdminAuditTraces,
  listAdminDatasources,
  listAdminSemanticTables,
} as const;
