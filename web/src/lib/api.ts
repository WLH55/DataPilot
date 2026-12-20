import type {
  AdminCreateUserRequest,
  AdminUserItem,
  AuditTraceItem,
  AuthUser,
  CatalogSummary,
  ChatSessionDetail,
  ChatSessionSummary,
  ChatStreamRequest,
  DatasourceItem,
  DatasourceProbeResponse,
  DatasourceUpsertRequest,
  DemoAccountHint,
  DraftCommitRequest,
  DraftCommitResponse,
  DraftDatasourceResponse,
  DraftPreviewResponse,
  LoginRequest,
  ModelProbeResponse,
  ModelProfileSummary,
  ModelProfileUpsertPayload,
  ModelsConfigResponse,
  ModelSlotInputPayload,
  ObjectRowsResponse,
  PaginatedResponse,
  RebuildEmbeddingsResponse,
  RolePolicyItem,
  RoleUpsertPayload,
  SemanticBundlePayload,
  SemanticFewShotItem,
  SemanticImportResponse,
  SemanticMetricItem,
  SemanticRuleItem,
  SemanticTableFull,
  SemanticTermItem,
  SqlAuditLogItem,
  SseEvent,
  UpdateUserPermissionsRequest,
  UpdateUserStatusRequest,
  UserStatus,
  ValueAnchorItem,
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

// --- Auth API ---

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

// --- Sessions, Objects & Catalog API ---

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

// --- Full Admin Users & Roles ---

export function createAdminUser(payload: AdminCreateUserRequest): Promise<AdminUserItem> {
  return apiFetch<AdminUserItem>("/api/v1/admin/users", { method: "POST", body: payload });
}

export function resetAdminUserPassword(
  userId: string,
  newPassword: string,
): Promise<AdminUserItem> {
  return apiFetch<AdminUserItem>(
    `/api/v1/admin/users/${encodeURIComponent(userId)}/reset-password`,
    { method: "POST", body: { new_password: newPassword } },
  );
}

export function createAdminRole(payload: RoleUpsertPayload): Promise<RolePolicyItem> {
  return apiFetch<RolePolicyItem>("/api/v1/admin/roles", { method: "POST", body: payload });
}

export function updateAdminRole(
  roleId: string,
  payload: Omit<RoleUpsertPayload, "role_key" | "dept_id">,
): Promise<RolePolicyItem> {
  return apiFetch<RolePolicyItem>(`/api/v1/admin/roles/${encodeURIComponent(roleId)}`, {
    method: "PUT",
    body: payload,
  });
}

export function deleteAdminRole(roleId: string): Promise<{ status: string }> {
  return apiFetch<{ status: string }>(`/api/v1/admin/roles/${encodeURIComponent(roleId)}`, {
    method: "DELETE",
  });
}

// --- Datasource CRUD & Probe ---

export function listDatasources(signal?: AbortSignal): Promise<DatasourceItem[]> {
  return apiFetch<DatasourceItem[]>("/api/v1/admin/datasources", { signal });
}

export function createDatasource(payload: DatasourceUpsertRequest): Promise<DatasourceItem> {
  return apiFetch<DatasourceItem>("/api/v1/admin/datasources", { method: "POST", body: payload });
}

export function updateDatasource(
  datasourceId: string,
  payload: DatasourceUpsertRequest,
): Promise<DatasourceItem> {
  return apiFetch<DatasourceItem>(
    `/api/v1/admin/datasources/${encodeURIComponent(datasourceId)}`,
    { method: "PUT", body: payload },
  );
}

export function deleteDatasource(datasourceId: string): Promise<{ status: string }> {
  return apiFetch<{ status: string }>(
    `/api/v1/admin/datasources/${encodeURIComponent(datasourceId)}`,
    { method: "DELETE" },
  );
}

export function testUnsavedDatasource(
  payload: DatasourceUpsertRequest,
): Promise<DatasourceProbeResponse> {
  return apiFetch<DatasourceProbeResponse>("/api/v1/admin/datasources/test", {
    method: "POST",
    body: payload,
  });
}

export function testSavedDatasource(datasourceId: string): Promise<DatasourceProbeResponse> {
  return apiFetch<DatasourceProbeResponse>(
    `/api/v1/admin/datasources/${encodeURIComponent(datasourceId)}/test`,
    { method: "POST" },
  );
}

// --- Unified 4-Role Models ---

export function getModelsConfig(signal?: AbortSignal): Promise<ModelsConfigResponse> {
  return apiFetch<ModelsConfigResponse>("/api/v1/admin/models", { signal });
}

export function createModelProfile(
  payload: ModelProfileUpsertPayload,
): Promise<ModelProfileSummary> {
  return apiFetch<ModelProfileSummary>("/api/v1/admin/models/profiles", {
    method: "POST",
    body: payload,
  });
}

export function updateModelProfile(
  profileId: string,
  payload: ModelProfileUpsertPayload,
): Promise<ModelProfileSummary> {
  return apiFetch<ModelProfileSummary>(
    `/api/v1/admin/models/profiles/${encodeURIComponent(profileId)}`,
    { method: "PUT", body: payload },
  );
}

export function deleteModelProfile(profileId: string): Promise<{ status: string }> {
  return apiFetch<{ status: string }>(
    `/api/v1/admin/models/profiles/${encodeURIComponent(profileId)}`,
    { method: "DELETE" },
  );
}

export function testModelProfile(profileId: string): Promise<ModelProbeResponse> {
  return apiFetch<ModelProbeResponse>(
    `/api/v1/admin/models/profiles/${encodeURIComponent(profileId)}/test`,
    { method: "POST" },
  );
}

export function saveModelsConfig(slots: ModelSlotInputPayload[]): Promise<ModelsConfigResponse> {
  return apiFetch<ModelsConfigResponse>("/api/v1/admin/models", {
    method: "PUT",
    body: { slots },
  });
}

export function testModelRole(payload: {
  role: "reasoning" | "fast" | "embed" | "judge";
  profile_id?: string | null;
  base_url?: string | null;
  api_key?: string | null;
  model?: string | null;
  timeout_sec?: number | null;
}): Promise<ModelProbeResponse> {
  return apiFetch<ModelProbeResponse>("/api/v1/admin/models/test", {
    method: "POST",
    body: payload,
  });
}

// --- Semantic Catalog Governance ---

export function draftDatasourceSchema(
  datasourceId: string,
  payload?: { table_names?: string[] | null; sample_limit?: number },
): Promise<DraftDatasourceResponse> {
  return apiFetch<DraftDatasourceResponse>(
    `/api/v1/admin/semantic/datasources/${encodeURIComponent(datasourceId)}/draft`,
    { method: "POST", body: payload ?? {} },
  );
}

export function draftPreviewDatasource(
  datasourceId: string,
  payload?: { table_names?: string[] | null; sample_limit?: number },
): Promise<DraftPreviewResponse> {
  return apiFetch<DraftPreviewResponse>(
    `/api/v1/admin/semantic/datasources/${encodeURIComponent(datasourceId)}/draft-preview`,
    { method: "POST", body: payload ?? {} },
  );
}

export function draftCommitDatasource(
  datasourceId: string,
  payload: DraftCommitRequest,
): Promise<DraftCommitResponse> {
  return apiFetch<DraftCommitResponse>(
    `/api/v1/admin/semantic/datasources/${encodeURIComponent(datasourceId)}/draft-commit`,
    { method: "POST", body: payload },
  );
}

export function getSemanticCatalog(params?: {
  datasource_id?: string;
  domain?: string;
  signal?: AbortSignal;
}): Promise<SemanticBundlePayload> {
  const query = buildQueryString({
    datasource_id: params?.datasource_id,
    domain: params?.domain,
  });
  return apiFetch<SemanticBundlePayload>(`/api/v1/admin/semantic/catalog${query}`, {
    signal: params?.signal,
  });
}

export function upsertSemanticTable(payload: SemanticTableFull): Promise<SemanticTableFull> {
  if (payload.id) {
    return apiFetch<SemanticTableFull>(
      `/api/v1/admin/semantic/tables/${encodeURIComponent(payload.id)}`,
      { method: "PUT", body: payload },
    );
  }
  return apiFetch<SemanticTableFull>("/api/v1/admin/semantic/tables", {
    method: "POST",
    body: payload,
  });
}

export function certifySemanticTable(tableId: string): Promise<SemanticTableFull> {
  return apiFetch<SemanticTableFull>(
    `/api/v1/admin/semantic/tables/${encodeURIComponent(tableId)}/certify`,
    { method: "POST" },
  );
}

export function deleteSemanticTable(tableId: string): Promise<{ status: string }> {
  return apiFetch<{ status: string }>(
    `/api/v1/admin/semantic/tables/${encodeURIComponent(tableId)}`,
    { method: "DELETE" },
  );
}

export function upsertSemanticMetric(payload: SemanticMetricItem): Promise<SemanticMetricItem> {
  return apiFetch<SemanticMetricItem>("/api/v1/admin/semantic/metrics", {
    method: "POST",
    body: payload,
  });
}

export function certifySemanticMetric(metricName: string): Promise<{ status: string }> {
  return apiFetch<{ status: string }>(
    `/api/v1/admin/semantic/metrics/${encodeURIComponent(metricName)}/certify`,
    { method: "POST" },
  );
}

export function deleteSemanticMetric(metricId: string): Promise<{ status: string }> {
  return apiFetch<{ status: string }>(
    `/api/v1/admin/semantic/metrics/${encodeURIComponent(metricId)}`,
    { method: "DELETE" },
  );
}

export function upsertSemanticTerm(payload: SemanticTermItem): Promise<SemanticTermItem> {
  return apiFetch<SemanticTermItem>("/api/v1/admin/semantic/terms", {
    method: "POST",
    body: payload,
  });
}

export function deleteSemanticTerm(termId: string): Promise<{ status: string }> {
  return apiFetch<{ status: string }>(
    `/api/v1/admin/semantic/terms/${encodeURIComponent(termId)}`,
    { method: "DELETE" },
  );
}

export function upsertSemanticRule(payload: SemanticRuleItem): Promise<SemanticRuleItem> {
  return apiFetch<SemanticRuleItem>("/api/v1/admin/semantic/rules", {
    method: "POST",
    body: payload,
  });
}

export function deleteSemanticRule(ruleId: string): Promise<{ status: string }> {
  return apiFetch<{ status: string }>(
    `/api/v1/admin/semantic/rules/${encodeURIComponent(ruleId)}`,
    { method: "DELETE" },
  );
}

export function upsertSemanticFewShot(payload: SemanticFewShotItem): Promise<SemanticFewShotItem> {
  return apiFetch<SemanticFewShotItem>("/api/v1/admin/semantic/fewshots", {
    method: "POST",
    body: payload,
  });
}

export function deleteSemanticFewShot(fewshotId: string): Promise<{ status: string }> {
  return apiFetch<{ status: string }>(
    `/api/v1/admin/semantic/fewshots/${encodeURIComponent(fewshotId)}`,
    { method: "DELETE" },
  );
}

export function upsertValueAnchor(payload: ValueAnchorItem): Promise<ValueAnchorItem> {
  return apiFetch<ValueAnchorItem>("/api/v1/admin/semantic/value-anchors", {
    method: "POST",
    body: payload,
  });
}

export function deleteValueAnchor(anchorId: string): Promise<{ status: string }> {
  return apiFetch<{ status: string }>(
    `/api/v1/admin/semantic/value-anchors/${encodeURIComponent(anchorId)}`,
    { method: "DELETE" },
  );
}

export type SemanticAssetKind =
  | "tables"
  | "metrics"
  | "terms"
  | "rules"
  | "fewshots"
  | "value_anchors";

export function batchDeleteSemanticAssets(payload: {
  asset_type: SemanticAssetKind;
  ids: string[];
}): Promise<{ asset_type: SemanticAssetKind; deleted: number; requested: number }> {
  return apiFetch<{ asset_type: SemanticAssetKind; deleted: number; requested: number }>(
    "/api/v1/admin/semantic/batch-delete",
    {
      method: "POST",
      body: payload,
    },
  );
}

export function importSemanticBundle(payload: {
  content: string;
  dry_run: boolean;
  rebuild_embeddings?: boolean;
}): Promise<SemanticImportResponse> {
  return apiFetch<SemanticImportResponse>("/api/v1/admin/semantic/import", {
    method: "POST",
    body: payload,
  });
}

export async function exportSemanticBundleText(params?: {
  datasource_id?: string;
  domain?: string;
  format?: "yaml" | "json";
}): Promise<string> {
  const query = buildQueryString({
    datasource_id: params?.datasource_id,
    domain: params?.domain,
    format: params?.format ?? "yaml",
  });
  const response = await fetch(`/api/v1/admin/semantic/export${query}`, {
    method: "GET",
    credentials: "same-origin",
  });
  if (!response.ok) {
    throw await parseApiError(response);
  }
  return response.text();
}

export function rebuildSemanticEmbeddings(): Promise<RebuildEmbeddingsResponse> {
  return apiFetch<RebuildEmbeddingsResponse>("/api/v1/admin/semantic/embeddings/rebuild", {
    method: "POST",
  });
}

export const api = {
  login,
  logout,
  getMe,
  getDemoAccounts,
  listSessions,
  getSession,
  deleteSession,
  getObjectRows,
  getCatalogSummary,
  streamChat,
  listAdminUsers,
  createAdminUser,
  resetAdminUserPassword,
  updateAdminUserPermissions,
  updateAdminUserStatus,
  listAdminRoles,
  createAdminRole,
  updateAdminRole,
  deleteAdminRole,
  listDatasources,
  createDatasource,
  updateDatasource,
  deleteDatasource,
  testUnsavedDatasource,
  testSavedDatasource,
  getModelsConfig,
  createModelProfile,
  updateModelProfile,
  deleteModelProfile,
  testModelProfile,
  saveModelsConfig,
  testModelRole,
  draftDatasourceSchema,
  draftPreviewDatasource,
  draftCommitDatasource,
  getSemanticCatalog,
  upsertSemanticTable,
  certifySemanticTable,
  deleteSemanticTable,
  upsertSemanticMetric,
  certifySemanticMetric,
  deleteSemanticMetric,
  upsertSemanticTerm,
  deleteSemanticTerm,
  upsertSemanticRule,
  deleteSemanticRule,
  upsertSemanticFewShot,
  deleteSemanticFewShot,
  upsertValueAnchor,
  deleteValueAnchor,
  batchDeleteSemanticAssets,
  importSemanticBundle,
  exportSemanticBundleText,
  rebuildSemanticEmbeddings,
  listAdminSqlAudit,
  listAdminAuditTraces,
} as const;
