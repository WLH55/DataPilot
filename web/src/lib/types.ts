export type ChartType =
  | "line"
  | "bar"
  | "stacked_bar"
  | "stacked_area"
  | "pie"
  | "dual_axis"
  | "funnel"
  | "waterfall"
  | "heatmap"
  | "scatter"
  | "table"
  | "kpi_card";

export const ALL_CHART_TYPES: readonly ChartType[] = [
  "line",
  "bar",
  "stacked_bar",
  "stacked_area",
  "pie",
  "dual_axis",
  "funnel",
  "waterfall",
  "heatmap",
  "scatter",
  "table",
  "kpi_card",
] as const;

export type LogicalDataType = "temporal" | "dimension" | "numeric" | "boolean";

export type Additivity = "additive" | "semi_additive" | "non_additive" | "none";

export interface ColumnMeta {
  name: string;
  data_type: LogicalDataType;
  additivity: Additivity;
}

export interface ChartEncodings {
  x?: string | null;
  y: string[];
  y2?: string[];
  series?: string | null;
}

export interface ChartSpec {
  chart_type: ChartType;
  obj_id: string;
  title: string;
  encodings: ChartEncodings;
  template_id?: string | null;
  note?: string | null;
}

export interface ChartBlockPayload {
  spec: ChartSpec;
  eligible_chart_types: ChartType[];
  template_config?: Record<string, unknown> | null;
  caption?: string;
}

export type RequestedMode = "auto" | "fast" | "deep";
export type ResolvedMode = "fast" | "deep";
export type TurnStatus = "ok" | "refused" | "interrupted" | "cancelled" | "error";
export type JudgeStatus =
  | "skipped"
  | "passed"
  | "revised_passed"
  | "residual_warning"
  | "unavailable";
export type OutlineAction = "approve" | "revise" | "cancel";
export type SqlEventDecision =
  | "allowed"
  | "blocked"
  | "blocked_fail_closed"
  | "blocked_recoverable"
  | "error";

export interface SqlExecutionEventPayload {
  tool_name: "run_warehouse_sql" | "run_duckdb_sql";
  datasource_id?: string | null;
  engine: string;
  raw_sql: string;
  executed_sql?: string | null;
  rls_applied: boolean;
  obj_id?: string | null;
  row_count?: number | null;
  elapsed_ms?: number | null;
  upstream_ids: string[];
  decision: SqlEventDecision;
  error_code?: string | null;
}

export interface AnalysisOutline {
  objective: string;
  planned_steps: string[];
  target_tables: string[];
  target_metrics: string[];
  planned_charts: string[];
  caveats: string[];
}

export interface OutlineDecision {
  action: OutlineAction;
  feedback?: string;
}

export interface AskUserPayload {
  question: string;
  options: string[];
  reason: string;
}

export interface AskUserDecision {
  answer?: string;
  cancelled: boolean;
}

export interface PendingInterrupt {
  kind?: "outline_interrupt" | "ask_user_interrupt" | string;
  event_type?: "outline_interrupt" | "ask_user_interrupt" | string;
  trace_id?: string;
  question?: string;
  outline?: AnalysisOutline | null;
  ask_user?: AskUserPayload | null;
  payload?: Record<string, unknown> | null;
}

export type UserStatus = "pending_approval" | "active" | "rejected" | "disabled";
export type FilterScalar = string | number | boolean;

export interface RowFilterSummary {
  column: string;
  op: string;
  values: FilterScalar[];
}

export interface TableGrantSummary {
  table_fqn: string;
  allowed_columns: string[];
  pii_columns: string[];
  row_filters: RowFilterSummary[];
}

export interface AuthUser {
  id: string;
  email: string;
  display_name: string;
  dept_id: string;
  requested_dept: string;
  apply_reason: string;
  is_admin: boolean;
  status: UserStatus;
  roles: string[];
  table_grants_summary: TableGrantSummary[];
}

export interface DemoAccountHint {
  email: string;
  display_name: string;
  role_label: string;
  scope_summary: string;
  password_hint: string;
}

export interface LoginRequest {
  email: string;
  password: string;
}

export interface RegisterRequest {
  email: string;
  display_name: string;
  password: string;
  requested_dept: string;
  apply_reason: string;
}

export interface ProvenanceEntry {
  token: string;
  value: number;
  source: string;
  obj_id: string;
  column: string;
}

export type DataRow = Record<string, unknown>;

export interface ObjectRowsResponse {
  obj_id: string;
  columns: string[];
  rows: DataRow[];
  total_rows: number;
  offset: number;
  limit: number;
  is_snapshot: boolean;
  snapshot_created_at: string | null;
  truncated: boolean;
}

export type PreferenceScope = "user" | "department";
export type PreferenceStatus = "proposed" | "active" | "superseded" | "dormant";
export type PreferenceSourceLevel = "current_instruction" | "user" | "department";

export interface UserPreferenceRecord {
  id: string;
  scope: PreferenceScope;
  owner_id: string;
  preference_key: string;
  preference_value: unknown;
  description: string;
  status: PreferenceStatus;
  superseded_by: string | null;
  created_at: string;
  confirmed_at: string | null;
  last_used_at: string;
  updated_at: string;
}

export interface ResolvedPreferenceRecord {
  preference_key: string;
  preference_value: unknown;
  source_level: PreferenceSourceLevel;
  preference_id: string | null;
  description: string;
}

export interface PreferencesResponse {
  user_preferences: UserPreferenceRecord[];
  department_preferences: UserPreferenceRecord[];
  resolved: ResolvedPreferenceRecord[];
}

export type ProposedPreferenceItem = string | UserPreferenceRecord;

export interface ChatTurnRecord {
  id: string;
  session_id: string;
  user_id?: string;
  turn_index: number;
  trace_id: string;
  question: string;
  requested_mode: RequestedMode;
  resolved_mode: ResolvedMode;
  status: TurnStatus;
  summary_text: string;
  report_markdown: string;
  is_report: boolean;
  report_title: string;
  judge_status: JudgeStatus;
  risk_banner: string | null;
  sql_events: SqlExecutionEventPayload[];
  chart_blocks: ChartBlockPayload[];
  provenance: ProvenanceEntry[];
  proposed_preferences: ProposedPreferenceItem[];
  active_obj_ids: string[];
  token_usage?: Record<string, number>;
  latency_ms?: number;
  created_at: string;
}

export interface ChatSessionSummary {
  session_id: string;
  title: string;
  last_mode: RequestedMode;
  status: string;
  pending_interrupt?: PendingInterrupt | null;
  turn_count?: number;
  created_at: string;
  updated_at: string;
}

export interface ChatSessionDetail extends ChatSessionSummary {
  dept_id?: string;
  turns: ChatTurnRecord[];
}

export interface ReportSummary {
  turn_id: string;
  session_id: string;
  report_title: string;
  question: string;
  resolved_mode: ResolvedMode;
  judge_status: JudgeStatus;
  risk_banner: string | null;
  chart_count: number;
  has_snapshot?: boolean;
  created_at: string;
}

export interface CatalogTableSummary {
  table_fqn: string;
  display_name: string;
  description: string;
  dialect: string;
  datasource_id?: string;
  row_count_estimate?: number | null;
}

export interface CatalogMetricSummary {
  name: string;
  display_name: string;
  description: string;
  additivity?: Additivity;
  unit?: string | null;
}

export interface CatalogSummary {
  tables: CatalogTableSummary[];
  metrics: CatalogMetricSummary[];
  starter_prompts: string[];
}

export type SseEventName =
  | "session_ready"
  | "mode_selected"
  | "answerable_checked"
  | "step_started"
  | "tool_called"
  | "sql_executed"
  | "chart_block"
  | "compaction_applied"
  | "outline_interrupt"
  | "ask_user_interrupt"
  | "verification_status"
  | "final_report"
  | "turn_saved"
  | "error"
  | (string & {});

export interface SseEvent<T = Record<string, unknown>> {
  event: SseEventName;
  data: T;
  id?: string;
}

export interface ChatStreamRequest {
  session_id?: string | null;
  question: string;
  mode?: RequestedMode;
  auto_approve_outline?: boolean;
  current_instructions?: Record<string, unknown>;
}

export interface ChatResumeRequest {
  session_id: string;
  interrupt_kind?: "outline_interrupt" | "ask_user_interrupt";
  outline_decision?: OutlineDecision;
  ask_user_decision?: AskUserDecision;
}

export interface UserRlsScopeInput {
  table_fqn: string;
  column_name: string;
  op: "eq" | "in";
  values: FilterScalar[];
  allow_all_rows?: boolean;
}

export interface UserRlsScopeItem extends UserRlsScopeInput {
  id: string;
  user_id: string;
  allow_all_rows: boolean;
  created_at?: string;
  updated_at?: string;
}

export interface AdminUserItem {
  id: string;
  email: string;
  display_name: string;
  dept_id: string;
  requested_dept: string;
  apply_reason: string;
  is_admin: boolean;
  status: UserStatus;
  roles: string[];
  role_ids?: string[];
  rls_scopes: UserRlsScopeItem[];
  approved_by?: string | null;
  approved_at?: string | null;
  created_at: string;
  updated_at?: string;
}

export interface ApproveUserRequest {
  dept_id: string;
  role_ids: string[];
  rls_scopes?: UserRlsScopeInput[];
  is_admin?: boolean;
}

export interface RejectUserRequest {
  reason?: string;
}

export interface UpdateUserPermissionsRequest {
  dept_id?: string;
  role_ids?: string[];
  rls_scopes?: UserRlsScopeInput[];
  is_admin?: boolean;
}

export interface UpdateUserStatusRequest {
  status: "active" | "disabled";
}

export interface RoleTableGrantPolicy {
  id?: string;
  table_fqn: string;
  allowed_columns: string[];
  pii_columns: string[];
  required_rls_columns: string[];
  fixed_row_filters: RowFilterSummary[];
  allow_all_rows: boolean;
}

export interface RolePolicyItem {
  id: string;
  role_key: string;
  display_name: string;
  description: string;
  is_system: boolean;
  table_grants: RoleTableGrantPolicy[];
}

export interface SqlAuditLogItem {
  id: string;
  trace_id: string;
  session_id: string;
  user_id: string;
  datasource_id: string | null;
  dialect: string;
  raw_sql: string;
  rewritten_sql: string | null;
  accessed_tables: string[];
  rls_rewritten: boolean;
  decision: "allowed" | "blocked" | "error";
  block_gate: string | null;
  block_code: string | null;
  error_message: string | null;
  row_count: number | null;
  elapsed_ms: number | null;
  created_at: string;
}

export interface AuditTraceItem {
  trace_id: string;
  session_id: string;
  user_id: string;
  dept_id: string;
  request_text: string;
  mode: string;
  status: string;
  error_code: string | null;
  total_tokens: number;
  prompt_tokens: number;
  completion_tokens: number;
  latency_ms: number;
  started_at: string;
  finished_at: string | null;
}

export interface DatasourceAssetItem {
  id: string;
  name: string;
  dialect: string;
  host: string;
  port: number;
  username: string;
  database: string;
  query_timeout_sec: number;
  max_partitions: number;
  max_full_scan_rows: number;
  is_active: boolean;
  created_at?: string;
  updated_at?: string;
}

export interface SemanticTableAssetItem {
  id: string;
  datasource_id: string;
  dialect: string;
  table_fqn: string;
  display_name: string;
  description: string;
  table_role: string;
  partition_column: string | null;
  row_count_estimate: number | null;
  status: string;
  semantic_version: string;
  column_count?: number;
  updated_at?: string;
}

export interface PaginatedResponse<T> {
  items: T[];
  total: number;
  offset: number;
  limit: number;
}
