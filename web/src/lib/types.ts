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

export type DepartmentMemberRole = "owner" | "admin" | "member";

export interface DepartmentMembershipSummary {
  dept_id: string;
  dept_key: string;
  display_name: string;
  description: string;
  member_role: DepartmentMemberRole;
  joined_at: string;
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
  departments?: DepartmentMembershipSummary[];
  managed_departments?: DepartmentMembershipSummary[];
}

export interface SetupStatusResponse {
  needs_setup: boolean;
}

export interface SetupAdminRequest {
  email: string;
  display_name: string;
  password: string;
  initial_department_name?: string;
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
  invite_code?: string;
  requested_dept?: string;
  apply_reason?: string;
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
  dept_id?: string | null;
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

// --- Two-Tier Department Governance ---

export interface DepartmentRecord {
  id: string;
  dept_key: string;
  display_name: string;
  description: string;
  created_by: string;
  created_at: string;
  updated_at: string;
}

export interface AdminDepartmentItem extends DepartmentRecord {
  member_count: number;
  table_grant_count: number;
}

export interface MyDepartmentsResponse {
  active_dept_id: string;
  items: DepartmentMembershipSummary[];
}

export interface DepartmentMemberDetail {
  dept_id: string;
  user_id: string;
  email: string;
  display_name: string;
  is_admin: boolean;
  status: UserStatus;
  member_role: DepartmentMemberRole;
  joined_at: string;
  role_ids: string[];
  roles: string[];
}

export interface DepartmentInvitationItem {
  id: string;
  dept_id: string;
  code: string;
  created_by: string;
  max_uses: number | null;
  used_count: number;
  expires_at: string | null;
  revoked_at: string | null;
  created_at: string;
}

export interface DepartmentTableGrantItem {
  id?: string;
  dept_id?: string;
  table_fqn: string;
  allowed_columns: string[];
  pii_columns: string[];
  allow_all_columns: boolean;
  created_at?: string | null;
  updated_at?: string | null;
}

export interface AdminCreateUserRequest {
  email: string;
  display_name: string;
  password: string;
  dept_id?: string;
  is_admin?: boolean;
  role_ids?: string[];
  rls_scopes?: UserRlsScopeInput[];
}

export interface RoleUpsertPayload {
  role_key?: string;
  display_name: string;
  description: string;
  dept_id?: string | null;
  table_grants: RoleTableGrantPolicy[];
}

// --- Datasources ---

export type DatasourceDialect = "doris" | "mysql";

export interface DatasourceItem {
  id: string;
  name: string;
  dialect: DatasourceDialect;
  host: string;
  port: number;
  username: string;
  database: string;
  has_password: boolean;
  connect_timeout_sec: number;
  query_timeout_sec: number;
  exec_mem_limit_bytes: number;
  workload_group: string | null;
  max_partitions: number;
  max_full_scan_rows: number;
  is_active: boolean;
  created_at?: string | null;
  updated_at?: string | null;
}

export interface DatasourceUpsertRequest {
  name: string;
  dialect: DatasourceDialect;
  host: string;
  port: number;
  username: string;
  password?: string | null;
  database: string;
  connect_timeout_sec?: number;
  query_timeout_sec?: number;
  exec_mem_limit_bytes?: number;
  workload_group?: string | null;
  max_partitions?: number;
  max_full_scan_rows?: number;
  is_active?: boolean;
}

export interface DatasourceProbeResponse {
  ok: boolean;
  dialect: DatasourceDialect;
  latency_ms: number;
  table_count: number | null;
  message: string;
}

// --- Unified 4-Role Models ---

export type LlmRoleSlot = "default" | "reasoning" | "fast" | "embed" | "judge";

export interface ModelSlotSummary {
  role_key: LlmRoleSlot;
  enabled: boolean;
  base_url: string | null;
  model: string | null;
  has_api_key: boolean;
  api_key_preview: string | null;
  timeout_sec: number | null;
  max_retries: number | null;
  source: "db" | "env" | "unset";
  effective_enabled: boolean;
  effective_base_url: string | null;
  effective_model: string | null;
  effective_has_api_key: boolean;
  updated_by: string;
  updated_at: string | null;
}

export interface EmbedIndexStatus {
  indexed_models: string[];
  total_vectors: number;
  active_embed_model: string | null;
  embed_rebuild_recommended: boolean;
}

export interface ModelsConfigResponse {
  slots: ModelSlotSummary[];
  embed_index_status: EmbedIndexStatus;
  embed_rebuild_recommended: boolean;
}

export interface ModelSlotInputPayload {
  role_key: LlmRoleSlot;
  enabled: boolean;
  base_url?: string | null;
  api_key?: string | null;
  clear_api_key?: boolean;
  model?: string | null;
  timeout_sec?: number | null;
  max_retries?: number | null;
}

export interface ModelProbeResponse {
  ok: boolean;
  role: string;
  model: string | null;
  latency_ms: number;
  dimensions: number | null;
  message: string;
}

// --- Semantic Catalog Governance ---

export type SemanticStatus = "draft" | "certified" | "incompatible" | "deprecated";

export interface SemanticColumnItem {
  id?: string;
  table_id?: string;
  column_name: string;
  data_type: string;
  logical_type: LogicalDataType;
  description: string;
  synonyms: string[];
  additivity: Additivity;
  is_nullable: boolean;
  is_primary_key: boolean;
  is_partition_key: boolean;
  is_time_column: boolean;
  is_pii: boolean;
  is_forbidden: boolean;
  distinct_ratio?: number | null;
  date_format?: string | null;
  sample_values?: string[];
  ordinal_position?: number;
  status: SemanticStatus;
}

export interface SemanticTableFull {
  id?: string;
  datasource_id: string;
  dialect: string;
  table_fqn: string;
  display_name: string;
  description: string;
  synonyms: string[];
  table_role: "fact" | "dimension";
  storage_model?: string | null;
  primary_key: string[];
  partition_column: string | null;
  partition_format: "date" | "int_yyyymmdd";
  max_partition_span_days: number | null;
  required_filters?: RowFilterSummary[];
  time_columns?: string[];
  row_count_estimate?: number | null;
  schema_fingerprint?: string;
  status: SemanticStatus;
  semantic_version?: string;
  metadata_json: Record<string, unknown>;
  columns: SemanticColumnItem[];
}

export interface MetricRouteItem {
  table_fqn: string;
  priority: number;
  expression: string;
  grain?: string[];
  filters?: RowFilterSummary[];
  notes: string;
}

export interface SemanticMetricItem {
  id?: string;
  name: string;
  display_name: string;
  description: string;
  synonyms: string[];
  expression: string;
  additivity: Additivity;
  unit: string | null;
  routes: MetricRouteItem[];
  required_dimensions?: string[];
  default_filters?: RowFilterSummary[];
  domain: string | null;
  status: SemanticStatus;
  semantic_version?: string;
}

export interface SemanticTermItem {
  id?: string;
  name: string;
  display_name: string;
  description: string;
  synonyms: string[];
  related_tables: string[];
  related_columns: string[];
  domain: string | null;
  status: SemanticStatus;
  semantic_version?: string;
}

export interface SemanticRuleItem {
  id?: string;
  rule_key: string;
  name: string;
  description: string;
  rule_type: string;
  rule_body: string;
  applies_to_tables: string[];
  applies_to_metrics: string[];
  severity: "info" | "warning" | "error";
  status: "active" | "inactive" | "deprecated";
  semantic_version?: string;
}

export interface SemanticFewShotItem {
  id?: string;
  question: string;
  sql: string;
  dialect: string;
  referenced_tables: string[];
  referenced_metrics: string[];
  notes: string;
  status: SemanticStatus;
  semantic_version?: string;
}

export interface ValueAnchorItem {
  id?: string;
  table_id?: string;
  table_fqn: string;
  column_name: string;
  raw_value: string;
  normalized_value?: string;
  display_label: string | null;
  frequency: number;
}

export interface SemanticBundlePayload {
  semantic_version: string;
  tables: SemanticTableFull[];
  terms: SemanticTermItem[];
  metrics: SemanticMetricItem[];
  rules: SemanticRuleItem[];
  events?: Record<string, unknown>[];
  value_anchors: ValueAnchorItem[];
  fewshots: SemanticFewShotItem[];
}

export interface DraftDatasourceResponse {
  datasource_id: string;
  tables_drafted: number;
  columns_drafted: number;
  value_anchors_upserted: number;
  drifted_tables: number;
  errors: string[];
}

export interface SemanticImportResponse {
  dry_run: boolean;
  counts: Record<string, number>;
  warnings: string[];
  embedding_result?: RebuildEmbeddingsResponse | null;
}

export interface RebuildEmbeddingsResponse {
  model_name: string;
  dimensions: number;
  indexed: number;
  skipped: number;
  total: number;
}
