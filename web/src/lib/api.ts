import type {
  AssetType,
  DatasourceItem,
  DatasourceTestResult,
  DomainSummary,
  DriftIssueItem,
  DriftPatrolReport,
  GuardedQueryResult,
  GuardrailDecision,
  HealthResponse,
  ImpactReport,
  JoinProbeResult,
  LintReport,
  ObjectRowsResponse,
  ProposalItem,
  ProposalStatus,
  ProposalType,
  ReleaseSnapshot,
  ReleaseSummary,
  ReportListResponse,
  RetrievalResult,
  SessionDetail,
  SessionListResponse,
  SmokePreviewReport,
  StoredAsset,
  TableStateSnapshot,
  TableSyncResponse,
  WarehouseEngine,
  YamlImportResponse,
} from "./types";

const TOKEN_KEY = "datapilot_admin_token";
const ACTOR_KEY = "datapilot_actor";

let onUnauthorizedHandler: (() => void) | null = null;

export function setUnauthorizedHandler(fn: () => void): void {
  onUnauthorizedHandler = fn;
}

export function triggerUnauthorized(): void {
  if (onUnauthorizedHandler) {
    onUnauthorizedHandler();
  }
}

export function getStoredToken(): string {
  return sessionStorage.getItem(TOKEN_KEY) ?? "";
}

export function setStoredToken(token: string): void {
  const cleaned = token.trim();
  if (cleaned) {
    sessionStorage.setItem(TOKEN_KEY, cleaned);
  } else {
    sessionStorage.removeItem(TOKEN_KEY);
  }
}

export function getStoredActor(): string {
  return localStorage.getItem(ACTOR_KEY) || "admin";
}

export function setStoredActor(actor: string): void {
  localStorage.setItem(ACTOR_KEY, actor.trim() || "admin");
}

export class ApiError extends Error {
  status: number;
  code: string;
  issues: string[];
  requestId: string | null;

  constructor(
    status: number,
    message: string,
    issues: string[] = [],
    code = "HTTP_ERROR",
    requestId: string | null = null,
  ) {
    super(message);
    this.status = status;
    this.code = code;
    this.issues = issues;
    this.requestId = requestId;
  }
}

export function parseApiErrorResponse(
  res: Response,
  rawText: string,
  fallbackMessage: string,
): ApiError {
  const headerRequestId = res.headers.get("X-Request-ID");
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
  const requestId =
    typeof parsed.request_id === "string" && parsed.request_id
      ? parsed.request_id
      : headerRequestId;
  const code = typeof parsed.code === "string" && parsed.code ? parsed.code : "HTTP_ERROR";
  const message =
    typeof parsed.message === "string" && parsed.message ? parsed.message : fallbackMessage;
  const issues = Array.isArray(parsed.issues) ? parsed.issues.map(String) : [];
  return new ApiError(res.status, message, issues, code, requestId);
}

async function request<T>(
  path: string,
  options: {
    method?: string;
    body?: unknown;
    params?: Record<string, string | number | boolean | undefined>;
  } = {},
): Promise<T> {
  const url = new URL(path, window.location.origin);
  if (options.params) {
    for (const [key, val] of Object.entries(options.params)) {
      if (val !== undefined && val !== "") {
        url.searchParams.set(key, String(val));
      }
    }
  }

  const headers: Record<string, string> = {
    Accept: "application/json",
    "X-Actor": encodeURIComponent(getStoredActor()),
  };
  const token = getStoredToken();
  if (token) {
    headers.Authorization = `Bearer ${token}`;
  }
  if (options.body !== undefined) {
    headers["Content-Type"] = "application/json";
  }

  const res = await fetch(url.pathname + url.search, {
    method: options.method ?? "GET",
    headers,
    body: options.body !== undefined ? JSON.stringify(options.body) : undefined,
  });

  if (res.status === 401 && onUnauthorizedHandler) {
    onUnauthorizedHandler();
  }

  const headerRequestId = res.headers.get("X-Request-ID");
  const rawText = await res.text();
  if (!res.ok) {
    throw parseApiErrorResponse(res, rawText, `请求失败 (HTTP ${res.status})`);
  }

  let parsed: Record<string, unknown> = {};
  if (rawText) {
    try {
      const decoded: unknown = JSON.parse(rawText);
      if (typeof decoded === "object" && decoded !== null && !Array.isArray(decoded)) {
        parsed = decoded as Record<string, unknown>;
      }
    } catch {
      parsed = {};
    }
  }

  const requestId =
    typeof parsed.request_id === "string" && parsed.request_id
      ? parsed.request_id
      : headerRequestId;

  if (typeof parsed.code === "string" && parsed.code !== "OK") {
    throw parseApiErrorResponse(res, rawText, `请求失败 (HTTP ${res.status})`);
  }

  if (parsed.code === "OK" && "data" in parsed) {
    return parsed.data as T;
  }

  throw new ApiError(
    res.status,
    "响应格式异常：缺少统一信封字段",
    [],
    "INVALID_RESPONSE",
    requestId,
  );
}

export const api = {
  health: () => request<HealthResponse>("/api/v1/health"),

  // Domains & Assets
  listDomains: () => request<DomainSummary[]>("/api/v1/semantic/domains"),
  listAssets: (params: {
    asset_type?: AssetType;
    domain_code?: string;
    table_ref?: string;
    include_disabled?: boolean;
  }) => request<StoredAsset[]>("/api/v1/semantic/assets", { params }),
  upsertAsset: (asset_type: AssetType, payload: Record<string, unknown>) =>
    request<StoredAsset>("/api/v1/semantic/assets", {
      method: "POST",
      body: { asset_type, payload },
    }),
  disableAsset: (asset_type: AssetType, asset_key: string) =>
    request<StoredAsset>("/api/v1/semantic/assets/disable", {
      method: "POST",
      body: { asset_type, asset_key },
    }),
  enableAsset: (asset_type: AssetType, asset_key: string) =>
    request<StoredAsset>("/api/v1/semantic/assets/enable", {
      method: "POST",
      body: { asset_type, asset_key },
    }),
  analyzeImpact: (asset_type: AssetType, asset_key: string) =>
    request<ImpactReport>("/api/v1/semantic/impact", { params: { asset_type, asset_key } }),
  probeJoin: (join_key: string) =>
    request<JoinProbeResult>("/api/v1/semantic/joins/probe", {
      method: "POST",
      body: { join_key },
    }),

  // Datasources, Sync, Watermarks & Drift
  listDatasources: () => request<DatasourceItem[]>("/api/v1/semantic/datasources"),
  upsertDatasource: (body: {
    code: string;
    name: string;
    engine: WarehouseEngine;
    host: string;
    port: number;
    database_name: string;
    username: string;
    password?: string | null;
    options?: Record<string, unknown>;
  }) => request<DatasourceItem>("/api/v1/semantic/datasources", { method: "POST", body }),
  testDatasource: (code: string) =>
    request<DatasourceTestResult>(`/api/v1/semantic/datasources/${encodeURIComponent(code)}/test`, {
      method: "POST",
    }),
  toggleDatasource: (code: string, enable: boolean) =>
    request<DatasourceItem>(
      `/api/v1/semantic/datasources/${encodeURIComponent(code)}/${enable ? "enable" : "disable"}`,
      { method: "POST" },
    ),
  syncDatasource: (
    code: string,
    body: {
      database?: string | null;
      tables?: string[] | null;
      prefixes?: string[] | null;
      all_tables: boolean;
      preview: boolean;
    },
  ) =>
    request<TableSyncResponse>(`/api/v1/semantic/datasources/${encodeURIComponent(code)}/sync`, {
      method: "POST",
      body,
    }),
  listTableStates: () => request<TableStateSnapshot[]>("/api/v1/semantic/table-states"),
  refreshWatermarks: (body: { domain_code?: string | null; table_refs?: string[] | null }) =>
    request<{ count: number; items: Array<Record<string, unknown>> }>(
      "/api/v1/semantic/watermarks/refresh",
      { method: "POST", body },
    ),
  patrolDrift: (body: { datasource_code?: string | null; table_refs?: string[] | null } = {}) =>
    request<DriftPatrolReport>("/api/v1/semantic/drift/patrol", { method: "POST", body }),
  listDriftIssues: (domain_code?: string, include_resolved = false) =>
    request<DriftIssueItem[]>("/api/v1/semantic/drift/issues", {
      params: { domain_code, include_resolved },
    }),

  // Releases, Lint, Smoke Preview, YAML & Embeddings
  lintDomain: (domain_code: string) =>
    request<LintReport>(`/api/v1/semantic/domains/${encodeURIComponent(domain_code)}/lint`),
  smokePreview: (domain_code: string) =>
    request<SmokePreviewReport>(
      `/api/v1/semantic/domains/${encodeURIComponent(domain_code)}/smoke-preview`,
      { method: "POST" },
    ),
  publishDomain: (domain_code: string) =>
    request<ReleaseSnapshot>(
      `/api/v1/semantic/domains/${encodeURIComponent(domain_code)}/publish`,
      { method: "POST" },
    ),
  rollbackDomain: (domain_code: string, version: number) =>
    request<ReleaseSnapshot>(
      `/api/v1/semantic/domains/${encodeURIComponent(domain_code)}/rollback`,
      { method: "POST", body: { version } },
    ),
  listReleases: (domain_code: string) =>
    request<ReleaseSummary[]>(
      `/api/v1/semantic/domains/${encodeURIComponent(domain_code)}/releases`,
    ),
  exportYaml: (domain_code: string, include_disabled = false) =>
    request<{ domain_code: string; yaml_text: string }>(
      `/api/v1/semantic/domains/${encodeURIComponent(domain_code)}/yaml/export`,
      { params: { include_disabled } },
    ),
  importYaml: (yaml_text: string, preview: boolean) =>
    request<YamlImportResponse>("/api/v1/semantic/yaml/import", {
      method: "POST",
      body: { yaml_text, preview },
    }),
  syncEmbeddings: (domain_code: string | null, force = false) =>
    request<{ results: Array<Record<string, unknown>>; stale_deleted: number }>(
      "/api/v1/semantic/embeddings/sync",
      { method: "POST", body: { domain_code, force } },
    ),

  // Proposal Inbox
  listProposals: (domain_code?: string, status?: ProposalStatus) =>
    request<ProposalItem[]>("/api/v1/semantic/proposals", { params: { domain_code, status } }),
  createProposal: (body: {
    domain_code: string | null;
    proposal_type: ProposalType;
    title: string;
    payload: Record<string, unknown>;
    source_sql?: string | null;
    rationale?: string | null;
  }) => request<ProposalItem>("/api/v1/semantic/proposals", { method: "POST", body }),
  approveProposal: (
    id: number,
    body: { override_payload?: Record<string, unknown> | null; review_note?: string | null } = {},
  ) =>
    request<{ proposal: ProposalItem; asset: StoredAsset }>(
      `/api/v1/semantic/proposals/${id}/approve`,
      { method: "POST", body },
    ),
  rejectProposal: (id: number, review_note?: string | null) =>
    request<ProposalItem>(`/api/v1/semantic/proposals/${id}/reject`, {
      method: "POST",
      body: { review_note: review_note ?? null },
    }),

  // Playground
  playgroundRetrieve: (query: string, domain_code?: string | null) =>
    request<RetrievalResult>("/api/v1/semantic/playground/retrieve", {
      method: "POST",
      body: { query, domain_code: domain_code || null },
    }),
  playgroundCheckSql: (body: {
    domain_code: string;
    sql: string;
    rls_filters?: Record<string, string[]>;
    rls_bypass?: boolean;
  }) =>
    request<{ dialect: string; decision: GuardrailDecision }>(
      "/api/v1/semantic/playground/check-sql",
      { method: "POST", body },
    ),
  playgroundRunSql: (body: {
    domain_code: string;
    sql: string;
    datasource_code?: string | null;
    rls_filters?: Record<string, string[]>;
    rls_bypass?: boolean;
    max_rows?: number;
  }) =>
    request<GuardedQueryResult>("/api/v1/semantic/playground/run-sql", {
      method: "POST",
      body,
    }),

  // Agent Workbench Sessions, Reports & Paginated Object Rows
  listAgentSessions: (params: { limit?: number; offset?: number } = {}) =>
    request<SessionListResponse>("/api/v1/agent/sessions", { params }),
  getAgentSession: (sessionId: string) =>
    request<SessionDetail>(`/api/v1/agent/sessions/${encodeURIComponent(sessionId)}`),
  deleteAgentSession: (sessionId: string) =>
    request<{ session_id: string; deleted: boolean }>(
      `/api/v1/agent/sessions/${encodeURIComponent(sessionId)}`,
      { method: "DELETE" },
    ),
  cancelAgentPendingAsk: (sessionId: string) =>
    request<{ session_id: string; status: string; cancelled: boolean }>(
      `/api/v1/agent/sessions/${encodeURIComponent(sessionId)}/cancel-ask`,
      { method: "POST" },
    ),
  listAgentReports: (params: { limit?: number; offset?: number } = {}) =>
    request<ReportListResponse>("/api/v1/agent/reports", { params }),
  getObjectRows: (
    sessionId: string,
    objId: string,
    params: {
      offset?: number;
      limit?: number;
      sort_by?: string;
      sort_dir?: "asc" | "desc";
    } = {},
  ) =>
    request<ObjectRowsResponse>(
      `/api/v1/agent/sessions/${encodeURIComponent(sessionId)}/objects/${encodeURIComponent(objId)}/rows`,
      { params },
    ),
};
