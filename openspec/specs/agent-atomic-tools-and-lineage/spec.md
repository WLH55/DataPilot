# agent-atomic-tools-and-lineage Specification

## Purpose

TBD - created by archiving change agent-core-orchestrator. Update after archive.

## Requirements

### Requirement: Fixed Seven Business-Agnostic Atomic Tools
The agent runtime SHALL expose a fixed toolset of at most seven generic atomic tools (`retrieve_context`, `load_skill`, `run_warehouse_sql`, `run_duckdb_sql`, `render_report_block`, `ask_user`, `propose_memory`) whose JSON Schemas are generated directly from Pydantic v2 models. Business domain entities, warehouse table names, and metric formulas MUST NOT be hardcoded in tool definitions or orchestrator code.

#### Scenario: ChartType 12-value enum is automatically exposed via tool schema
- **WHEN** OpenAI tool definitions are serialized for `LlmRouter.chat(tools=...)`
- **THEN** `render_report_block` automatically includes the exact 12 `ChartType` enum values from `datapilot.core.contracts` in its JSON Schema

### Requirement: Pre-Loop Fail-Closed Answerability Gate
At the start of a new user turn, the orchestrator SHALL run `SemanticRetriever.check_answerable()` before issuing any warehouse query. When `coverage == 0.0` (`answerable=False`), the orchestrator MUST immediately return an honest refusal with zero warehouse SQL calls and record the refusal in `audit_traces`. When `0 < coverage < 1.0`, the missing entities MUST be injected into the turn context so the agent discloses unavailable data instead of substituting unrelated metrics.

#### Scenario: Question about unmapped domain refuses with zero SQL
- **WHEN** a user asks about entities completely absent from the semantic catalog and `value_anchors`
- **THEN** `check_answerable` returns `answerable=False, coverage=0.0`, the orchestrator executes zero warehouse queries, emits an honest refusal, and persists an `audit_traces` row with `status="refused"`

### Requirement: Turn-Start Lineage Staleness Enforcement and Partial DAG Reuse
At turn start, the orchestrator SHALL evaluate existing session `DataObject` records through `LineageManager` (`plan_invalidation` with 24h TTL and `mark_cross_day_stale=True`) and persist any newly expired or cross-day stale statuses. `run_duckdb_sql` MUST reject reading any `obj_id` whose lineage status is not `active`. Both `run_warehouse_sql` and `run_duckdb_sql` SHALL accept an optional `replaces_obj_id` parameter that invokes `LineageManager.apply_invalidation()` to cascade staleness strictly to modified objects and their downstream dependents while keeping unaffected upstream objects reusable.

#### Scenario: Cross-day stale Parquet object cannot be queried by DuckDB
- **WHEN** a session resumes after midnight with an `obj_1` created on the previous calendar day
- **THEN** turn-start staleness evaluation marks `obj_1` (and its downstream dependents) `stale` with reason `"cross_day"`, and any attempt by `run_duckdb_sql` to read `obj_1` raises `RecoverableToolError("STALE_DATA_OBJECT")`

#### Scenario: Partial follow-up replaces one branch while reusing unaffected upstream Parquet
- **WHEN** a session holds `obj_1` and `obj_2` feeding `obj_3`, and the agent re-queries `obj_2` with `replaces_obj_id="obj_2"`
- **THEN** `LineageManager` marks `obj_2` and `obj_3` stale, keeps `obj_1` active and reusable, and records the new `obj_2_v2` and recomputed `obj_3_v2` lineage in PostgreSQL

### Requirement: ChartSpec Eligibility and Skill Safety Enforcement
`render_report_block` MUST validate every emitted `ChartSpec` against its target `DataObjectMeta` via `validate_chart_eligibility()` and return the full `eligible_chart_types` list for UI 0ms chart switching. When `template_id` is specified, the tool SHALL verify the template exists in `SkillRegistry` (respecting `user > department > enterprise > builtin` precedence).

#### Scenario: Non-additive ratio chart rejected as pie with eligible alternatives
- **WHEN** the agent calls `render_report_block` with `chart_type="pie"` on a dataset whose Y column is `non_additive`
- **THEN** the tool returns a recoverable error containing the computed `eligible_chart_types` (e.g., `["line", "bar", "table"]`) so the agent selects a mathematically valid chart

### Requirement: Hardened Preference Proposal Allowlist and Semantic Metric Cross-Check
`propose_memory` SHALL enforce a strict defense-in-depth boundary on top of `PreferenceManager.propose()`:
1. `preference_key` MUST start with one of four safe prefixes (`display.`, `report.`, `filter.`, `format.`) and pass `validate_preference_key()`.
2. `preference_value` MUST be a bounded scalar or short list of scalars (maximum string length `120` characters, rejecting multi-sentence rule prose or formula expressions).
3. The tool MUST cross-check `preference_key`, `preference_value`, and `description` against certified `semantic_metrics` names and synonyms from the semantic catalog, rejecting any attempt to redefine or override an enterprise certified metric with `FailClosedError`.
4. Valid proposals MUST only create `status="proposed"` drafts awaiting explicit user confirmation.

#### Scenario: Innocuous key smuggling a ROAS formula override is blocked
- **WHEN** the agent attempts `propose_memory(preference_key="display.note", preference_value="算 ROAS 时不要扣除退款")`
- **THEN** the tool rejects the proposal before calling `PreferenceManager.propose()` because it hits a certified metric name/synonym or violates scalar/rule-prose constraints

#### Scenario: Valid display preference creates proposed draft
- **WHEN** the agent calls `propose_memory(preference_key="display.currency", preference_value="USD", description="Prefer USD display")`
- **THEN** `PreferenceManager.propose()` persists a `status="proposed"` record awaiting explicit user confirmation

### Requirement: Complete Trace and SQL Audit Ledger Emission
Every orchestrator turn SHALL execute within an OpenTelemetry trace span (`trace_span`) bound to `trace_id` and `session_id`, persist one `AuditTraceRecord` summarizing mode, answerability, retrieved assets, token usage, latency, and outcome to `AuditStore`, and persist one `SqlAuditRecord` for every warehouse or DuckDB SQL attempt (both allowed executions and guardrail-blocked rejections).

#### Scenario: Blocked PII SQL attempt is recorded in sql_audit_logs
- **WHEN** `run_warehouse_sql` fails with `FailClosedError("COLUMN_ACCESS_DENIED")` during a turn
- **THEN** `AuditStore.save_sql_log()` persists a record with `decision="blocked"`, `block_gate="fail_closed"`, `block_code="COLUMN_ACCESS_DENIED"`, `raw_sql`, `rewritten_sql=None`, and matching `trace_id`, while the emitted `SqlExecutionEventPayload` carries `decision="blocked_fail_closed"`
