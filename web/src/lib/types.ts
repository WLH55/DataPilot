export type AssetType =
  | "domain"
  | "table"
  | "column"
  | "value_anchor"
  | "join"
  | "metric"
  | "rule"
  | "verified_query";

export type AssetStatus = "active" | "disabled";
export type WarehouseEngine = "doris" | "mysql";
export type ProposalType = "metric" | "join" | "rule" | "verified_query";
export type ProposalStatus = "pending" | "approved" | "rejected";

export interface HealthResponse {
  status: "ok";
  env?: "dev" | "test" | "prod";
  auth_mode: "token" | "dev_anonymous" | "unconfigured";
  patrol_interval_minutes: number;
}

export interface DatasourceOptions {
  query_timeout_sec?: number | null;
  exec_mem_limit?: number;
  workload_group?: string | null;
  connect_timeout_sec?: number;
  max_concurrency?: number;
}

export interface DatasourceItem {
  code: string;
  name: string;
  engine: WarehouseEngine;
  host: string;
  port: number;
  database_name: string;
  username: string;
  options: DatasourceOptions;
  status: AssetStatus;
  updated_by: string;
  updated_at: string;
}

export interface DatasourceTestResult {
  ok: boolean;
  code: string;
  engine: WarehouseEngine | null;
  database_name: string | null;
  elapsed_ms: number;
  message: string;
}

export interface PhysicalColumnInfo {
  column_name: string;
  data_type: string;
  raw_type: string;
  is_nullable: boolean;
  is_key: boolean;
  db_comment: string;
}

export interface TableStateSnapshot {
  table_ref: string;
  schema_fingerprint: string;
  columns_snapshot: PhysicalColumnInfo[];
  key_model: string | null;
  suggested_grain: string | null;
  watermark_date: string | null;
  schema_synced_at: string | null;
  watermark_checked_at: string | null;
}

export interface TableSyncDiff {
  table_ref: string;
  state_snapshot: TableStateSnapshot;
  fingerprint_changed: boolean;
  draft_table: Record<string, unknown> | null;
  draft_columns: Record<string, unknown>[];
  columns_to_disable: string[];
  preserved_column_count: number;
  added_physical_columns: string[];
  dropped_physical_columns: string[];
  type_changed_columns: Array<{ column_name: string; old_type: string; new_type: string }>;
}

export interface TableSyncResponse {
  preview: boolean;
  datasource_code: string;
  database_name: string;
  table_count: number;
  created_table_count: number;
  created_column_count: number;
  columns_to_disable_count: number;
  tables: TableSyncDiff[];
}

export interface DriftIssueItem {
  id: number;
  domain_code: string | null;
  asset_type: AssetType;
  asset_key: string;
  table_ref: string;
  column_name: string | null;
  drift_kind: string;
  status: "incompatible" | "resolved";
  detail: string;
  detected_at: string;
  resolved_at: string | null;
}

export interface DriftPatrolReport {
  checked_tables: number;
  changed_tables: string[];
  missing_tables: string[];
  opened_issues: DriftIssueItem[];
  resolved_count: number;
}

export interface DomainSummary {
  code: string;
  name: string;
  description: string;
  synonyms: string[];
  table_refs: string[];
  status: AssetStatus;
  updated_by: string;
  updated_at: string;
  active_version: number | null;
  active_release_id: number | null;
  published_at: string | null;
  published_by: string | null;
  asset_counts: {
    table: number;
    column: number;
    value_anchor: number;
    join: number;
    metric: number;
    rule: number;
    verified_query: number;
  };
  open_drift_count: number;
  pending_proposal_count: number;
}

export interface StoredAsset {
  id: number;
  asset_type: AssetType;
  asset_key: string;
  domain_code: string | null;
  table_ref: string | null;
  content: Record<string, unknown>;
  status: AssetStatus;
  updated_by: string;
  updated_at: string;
}

export interface ImpactReport {
  target_type: AssetType;
  target_key: string;
  items: Array<{
    asset_type: AssetType;
    asset_key: string;
    domain_code: string | null;
    reason: string;
    direct: boolean;
  }>;
}

export interface JoinProbeResult {
  join_key: string;
  left_table_ref: string;
  right_table_ref: string;
  declared_cardinality: string;
  probe_mode: string;
  fanout_detected: boolean;
  matches_declared: boolean;
  message: string;
  right_total_rows: number | null;
  right_distinct_keys: number | null;
  right_null_key_rows: number | null;
  right_key_unique: boolean | null;
}

export interface LintReport {
  domain_code: string;
  ok: boolean;
  has_errors: boolean;
  error_count: number;
  warning_count: number;
  issues: Array<{
    severity: "error" | "warning";
    category: string;
    code: string;
    asset_type: AssetType;
    asset_key: string;
    message: string;
  }>;
}

export interface SmokePreviewReport {
  domain_code: string;
  compared_against_version: number | null;
  skipped_unchanged_count: number;
  items: Array<{
    metric_code: string;
    metric_name: string;
    metric_kind: "single" | "composite";
    change_type: "added" | "modified";
    status: string;
    table_ref: string | null;
    partition_date: string | null;
    value: unknown;
    unit: string | null;
    row_count: number | null;
    message: string;
  }>;
}

export interface ReleaseSummary {
  release_id: number;
  domain_code: string;
  version: number;
  published_by: string;
  published_at: string;
  is_active: boolean;
}

export interface ReleaseSnapshot {
  release_id: number;
  domain_code: string;
  version: number;
  published_by: string;
  published_at: string;
  embedding_sync?: {
    status: string;
    embedded_count: number;
    reused_count: number;
    unchanged_count: number;
    error: string | null;
  } | null;
}

export interface YamlImportResponse {
  preview: boolean;
  created_count: number;
  updated_count: number;
  status_change_count: number;
  unchanged_count: number;
  disabled_warning_count: number;
  created: Array<{ asset_type: AssetType; asset_key: string; source: string }>;
  updated: Array<{ asset_type: AssetType; asset_key: string; changed_fields: string[] }>;
  status_changes: Array<{
    asset_type: AssetType;
    asset_key: string;
    old_status: string;
    new_status: string;
  }>;
  disabled_warnings: Array<{ asset_type: AssetType; asset_key: string }>;
}

export interface ProposalItem {
  id: number;
  domain_code: string | null;
  proposal_type: ProposalType;
  title: string;
  payload: Record<string, unknown>;
  source_sql: string | null;
  rationale: string | null;
  status: ProposalStatus;
  proposed_by: string;
  reviewed_by: string | null;
  review_note: string | null;
  applied_asset_key: string | null;
  created_at: string;
  reviewed_at: string | null;
}

export interface RetrievalResult {
  status: string;
  domain: { code: string; name: string } | null;
  release_version: number | null;
  retrieval_mode: string;
  warnings: string[];
  clarification_candidates: Array<{ domain_code: string; name: string; score: number }>;
  metrics: Array<Record<string, unknown>>;
  tables: Array<{ table: Record<string, unknown>; columns: Array<Record<string, unknown>> }>;
  joins: Array<Record<string, unknown>>;
  value_anchors: Array<Record<string, unknown>>;
  rules: Array<Record<string, unknown>>;
  verified_queries: Array<Record<string, unknown>>;
  blocked_assets: Array<Record<string, unknown>>;
}

export interface GuardrailViolation {
  code: string;
  gate: string;
  message: string;
  detail: string | null;
}

export interface GuardrailDecision {
  passed: boolean;
  original_sql: string;
  rewritten_sql: string | null;
  lane: "green" | "yellow";
  yellow_reasons: string[];
  violations: GuardrailViolation[];
  referenced_tables: string[];
}

export type ColumnValueType = "temporal" | "numeric" | "categorical" | "boolean";
export type ColumnSemanticRole = "temporal" | "dimension" | "measure" | "id";
export type Additivity = "additive" | "semi_additive" | "non_additive";

export interface ColumnDisplayMeta {
  key: string;
  display_name: string;
  source_kind: string;
  lane: "green" | "yellow";
  unit: string | null;
  metric_code: string | null;
  table_ref: string | null;
  column_name: string | null;
  is_masked: boolean;
  has_value_anchors?: boolean;
  additivity?: Additivity | null;
  value_type: ColumnValueType;
  semantic_role: ColumnSemanticRole;
}

export type ChartType =
  | "table"
  | "kpi"
  | "bar"
  | "horizontal_bar"
  | "line"
  | "area"
  | "stacked_bar"
  | "stacked_area"
  | "pie"
  | "donut"
  | "dual_axis"
  | "scatter";

export interface KpiMetricItem {
  column_key: string;
  label: string;
  row_index: number;
  delta_column_key?: string | null;
  delta_label?: string | null;
}

export interface ChartEncodings {
  x?: string | null;
  y: string[];
  y2?: string[];
  series?: string | null;
}

export interface ChartSort {
  field: string;
  direction: "asc" | "desc";
}

export interface ChartSpec {
  chart_type: ChartType;
  encodings: ChartEncodings;
  sort_by?: ChartSort | null;
  top_n?: number | null;
  stacked?: boolean;
  smooth?: boolean;
}

export interface KpiReportBlock {
  block_id: string;
  kind: "kpi";
  title: string;
  obj_id: string;
  metrics: KpiMetricItem[];
}

export interface ChartReportBlock {
  block_id: string;
  kind: "chart";
  title: string;
  obj_id: string;
  chart_spec: ChartSpec;
}

export interface TableReportBlock {
  block_id: string;
  kind: "table";
  title: string;
  obj_id: string;
  columns?: string[] | null;
  default_page_size?: number;
}

export type ReportBlock = KpiReportBlock | ChartReportBlock | TableReportBlock;

export interface DataObjectMeta {
  obj_id: string;
  sql: string;
  columns: ColumnDisplayMeta[];
  row_count: number;
  lane: "green" | "yellow";
  yellow_reasons: string[];
  parquet_uri?: string | null;
  parent_obj_ids?: string[];
  referenced_tables?: string[];
  domain_code?: string | null;
  source_kind?: "warehouse" | "duckdb";
  is_truncated?: boolean;
  datasource_code?: string | null;
  watermark_snapshot?: Record<string, string>;
  access_scope_hash?: string | null;
  created_at?: string | null;
  expires_at?: string | null;
  invalidated_at?: string | null;
}

export interface FrozenObjectSnapshot {
  frozen_at: string;
  columns: ColumnDisplayMeta[];
  rows: Array<Record<string, unknown>>;
  value_labels: Record<string, Record<string, string>>;
  row_count?: number;
  is_truncated?: boolean;
  lane?: "green" | "yellow";
  yellow_reasons?: string[];
  sql?: string;
}

export type ExecutionMode = "fast" | "deep";

export interface PendingAsk {
  tool_call_id: string;
  turn_question: string;
  question: string;
  mode: ExecutionMode;
  enable_visualization: boolean;
  outline: string[];
  options: string[];
  created_at?: string | null;
}

export interface JudgeIssue {
  category: string;
  severity: "high" | "medium";
  finding: string;
  suggestion?: string;
}

export interface JudgeReview {
  status: "pass" | "revise" | "caveat_only" | "degraded";
  model?: string | null;
  issues: JudgeIssue[];
  revised: boolean;
  revision_steps: number;
  summary: string;
  error_message?: string | null;
}

export interface SessionTurnRecord {
  turn_index: number;
  user_question: string;
  assistant_answer: string;
  grounding_severity?: string;
  produced_obj_ids: string[];
  tool_trace?: Array<Record<string, unknown>>;
  token_usage?: Record<string, number>;
  created_at?: string | null;
  report_blocks?: ReportBlock[];
  frozen_objects?: Record<string, FrozenObjectSnapshot>;
  judge_review?: JudgeReview | null;
}

export interface SessionDetail {
  session_id: string;
  actor: string;
  domain_code: string | null;
  status: string;
  version: number;
  access_scope_hash?: string | null;
  visible_table_refs: string[];
  compression_summary?: string | null;
  created_at?: string | null;
  updated_at?: string | null;
  turns: SessionTurnRecord[];
  data_objects: DataObjectMeta[];
  pending_ask?: PendingAsk | null;
}

export interface SessionListItem {
  session_id: string;
  title: string;
  domain_code: string | null;
  turn_count: number;
  has_reports: boolean;
  status: string;
  created_at?: string | null;
  updated_at?: string | null;
}

export interface SessionListResponse {
  items: SessionListItem[];
  total: number;
  limit: number;
  offset: number;
}

export interface ReportListItem {
  turn_id: number;
  session_id: string;
  turn_index: number;
  title: string;
  block_count: number;
  block_kinds: Array<"kpi" | "chart" | "table">;
  frozen_at?: string | null;
  created_at?: string | null;
}

export interface ReportListResponse {
  items: ReportListItem[];
  total: number;
  limit: number;
  offset: number;
}

export interface ObjectRowsResponse {
  session_id: string;
  obj_id: string;
  source: "frozen_snapshot" | "parquet";
  frozen_at: string | null;
  columns: ColumnDisplayMeta[];
  rows: Array<Record<string, unknown>>;
  value_labels: Record<string, Record<string, string>>;
  total_rows: number;
  offset: number;
  limit: number;
  is_truncated: boolean;
  lane: "green" | "yellow";
  yellow_reasons: string[];
  sql: string;
}

export interface AgentAskStreamRequest {
  question: string;
  domain_code?: string | null;
  session_id?: string | null;
  allowed_table_refs?: string[] | null;
  rls_filters?: Record<string, string[]>;
  rls_bypass?: boolean;
  can_view_masked?: boolean;
  can_view_confidential?: boolean;
  reference_date?: string | null;
  mode?: ExecutionMode;
  enable_visualization?: boolean;
  force_visualization?: boolean;
}

export type AgentStreamEventKind =
  | "thinking"
  | "tool_start"
  | "tool_result"
  | "report_block"
  | "waiting_user"
  | "judge_start"
  | "judge_result"
  | "final"
  | "error";

export interface AgentStreamEvent {
  event: AgentStreamEventKind;
  step?: number;
  message?: string;
  tool_name?: string | null;
  tool_call_id?: string | null;
  data: Record<string, unknown>;
}

export interface GuardedQueryResult {
  status: string;
  original_sql: string;
  rewritten_sql: string | null;
  lane: "green" | "yellow";
  yellow_reasons: string[];
  violations: GuardrailViolation[];
  cost_check: {
    passed: boolean;
    reason: string | null;
    max_hit_partitions: number | null;
    scanned_rows_estimate: number | null;
  } | null;
  columns: ColumnDisplayMeta[];
  rows: Array<Record<string, unknown>>;
  display_rows: Array<Record<string, string | null>>;
  row_count: number;
  freshness_notices: Array<{
    table_ref: string;
    table_name: string;
    kind: string;
    watermark_date: string | null;
    lookback_days: number;
    message: string;
  }>;
  empty_result_suggestions?: Array<{ message: string }>;
  error_message?: string | null;
}
