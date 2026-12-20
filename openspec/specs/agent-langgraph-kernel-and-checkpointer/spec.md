# agent-langgraph-kernel-and-checkpointer Specification

## Purpose

TBD - created by archiving change agent-core-orchestrator. Update after archive.

## Requirements

### Requirement: LangGraph Core Engine Without LangChain or DB Coupling
The system SHALL implement the Layer 3 Agent orchestrator using `langgraph` and `langgraph-checkpoint-postgres` with strictly zero imports of `langchain`, `datapilot.db`, `psycopg`, `sqlalchemy`, `pymysql`, `aiomysql`, or `fastapi` inside `src/datapilot/agent/`. PostgreSQL checkpointer instantiation MUST be isolated in `src/datapilot/db/checkpointer.py` and injected into the agent orchestrator as a `BaseCheckpointSaver` dependency.

#### Scenario: Offline unit tests inject MemorySaver without PostgreSQL
- **WHEN** the orchestrator is instantiated in offline unit tests with an in-memory `BaseCheckpointSaver`
- **THEN** full multi-turn state transitions, HITL interrupts, and resumptions execute without requiring any running PostgreSQL instance

#### Scenario: Production and integration runs inject AsyncPostgresSaver from db layer
- **WHEN** `create_postgres_checkpointer()` in `src/datapilot/db/checkpointer.py` initializes `AsyncPostgresSaver` against PostgreSQL 17 and passes it into `AgentOrchestrator`
- **THEN** graph checkpoints persist across separate orchestrator instances using the same `session_id` (`thread_id`), and `tests/unit/test_architecture_boundaries.py` passes with zero violations

### Requirement: Crash-Safe Dangling Tool Call Reconciliation
Before invoking the chat model on any resumed or continued thread, the system MUST execute `reconcile_dangling_tool_calls()` to detect any assistant message containing `tool_calls` whose `tool_call_id` lacks a matching `tool` role response message, and synthesize a terminal `tool` response recording an `interrupted` state.

#### Scenario: Process crashes mid-tool execution and session resumes
- **WHEN** a persisted checkpoint ends with an assistant message containing `tool_calls=[call_1, call_2]` where only `call_1` has a tool result
- **THEN** `reconcile_dangling_tool_calls()` appends a deterministic `tool` message for `call_2` marked `status="interrupted"` before calling `LlmRouter.chat()`, preventing OpenAI HTTP 400 dangling-tool protocol errors

#### Scenario: Clean message history is unchanged
- **WHEN** every assistant `tool_call_id` already has a corresponding `tool` response message
- **THEN** `reconcile_dangling_tool_calls()` returns the exact message sequence without injecting duplicate messages

### Requirement: Explicit-First Mode Selection With Auto Intent Routing
The orchestrator SHALL accept a requested mode of `"fast"`, `"deep"`, or `"auto"`. Explicit `"fast"` and `"deep"` requests MUST unconditionally bind `FAST_POLICY` or `DEEP_POLICY` from `datapilot.core.policy`. When `"auto"` is requested, the system SHALL run a lightweight deterministic/fast intent router that selects `DEEP_POLICY` for attribution, root-cause, multi-dimensional comparison, or report generation requests and `FAST_POLICY` for straightforward lookups or trend queries.

#### Scenario: Explicit mode overrides auto classification
- **WHEN** a user submits an attribution question ("为什么上周 ROAS 跌了") with explicit `mode="fast"`
- **THEN** the orchestrator binds `FAST_POLICY` (`max_steps=12`, `require_outline_approval=False`, `enable_self_judge=False`)

#### Scenario: Auto mode routes attribution report requests to DeepPolicy
- **WHEN** a user submits "为什么上周美区 Google 投放 ROAS 跌了？帮我出份分析报告" with `mode="auto"`
- **THEN** the orchestrator selects `DEEP_POLICY` (`max_steps=25`, `require_outline_approval=True`, `enable_self_judge=True`) and emits a `mode_selected` event

### Requirement: Five External Pure-Function Hard Brakes
The orchestrator MUST enforce all five external pure-function hard brakes configured by `HarnessPolicy` outside LLM prompt compliance: `max_steps`, `max_sql_retries`, `max_consecutive_invalid_args`, `max_tool_errors`, `max_identical_calls`, and `max_consecutive_repeats`. Exceeding any brake MUST deterministically terminate the tool loop with a structured reason rather than looping indefinitely.

#### Scenario: Identical repeated tool call triggers hard brake
- **WHEN** the model emits the exact same tool name and canonicalized arguments exceeding `policy.max_identical_calls`
- **THEN** the brake module halts the loop with brake code `MAX_IDENTICAL_CALLS_EXCEEDED` and transitions cleanly to grounded response or fail-closed termination

#### Scenario: SQL guardrail retries hit policy cap
- **WHEN** `run_warehouse_sql` fails with `RecoverableToolError` exceeding `policy.max_sql_retries`
- **THEN** the orchestrator halts further SQL retries and returns a `Fail-Closed` honest refusal disclosing the unresolved guardrail constraint

### Requirement: Deep Mode Grounded HITL Outline Confirmation
When running under `DEEP_POLICY` with `require_outline_approval=True` and `auto_approve_outline=False`, the graph SHALL first ground itself via `retrieve_context` (and optional `load_skill`), construct a structured `AnalysisOutline` (objective, planned metrics/dimensions, planned charts, and retrieved business caveats), and pause execution via LangGraph `interrupt()`. Resuming MUST support `"approve"`, `"revise"` (with user feedback to regenerate the outline), and `"cancel"`.

#### Scenario: Deep session pauses after semantic grounding and resumes on approval
- **WHEN** a Deep request runs with `auto_approve_outline=False`
- **THEN** execution pauses after semantic retrieval with an `outline_interrupt` payload persisted in the checkpointer; resuming with `{"action": "approve"}` continues multi-step execution on the same `session_id` without repeating initial retrieval

#### Scenario: Deep session supports revision feedback or cancellation
- **WHEN** a paused Deep session is resumed with `{"action": "revise", "feedback": "请增加渠道拆分"}`
- **THEN** the orchestrator regenerates the outline incorporating the feedback before proceeding; resuming with `{"action": "cancel"}` cleanly closes the turn with status `cancelled`

#### Scenario: Headless evaluation bypasses outline pause
- **WHEN** a Deep request runs with `auto_approve_outline=True`
- **THEN** the graph records the generated outline in state and proceeds directly into analysis execution without pausing

### Requirement: SQL-Transparent Real-Time Event Streaming With Post-Verified Prose
The orchestrator SHALL expose an async event stream (`run_stream`) emitting structured `AgentEvent` objects in real time for lifecycle stages, tool calls, SQL transparency payloads, validated chart blocks, and HITL interrupts. Every executed warehouse or DuckDB query MUST emit a SQL transparency event containing the AI-generated SQL, executed SQL / RLS status, target engine/datasource, produced `obj_id`, and row count. The final analytical prose MUST NOT be emitted until it passes post-delivery verification (0-Token number grounding and, in Deep mode, `Self-Judge`).

#### Scenario: Warehouse and DuckDB SQL statements stream transparently to UI
- **WHEN** the agent executes `run_warehouse_sql` and `run_duckdb_sql` during a turn
- **THEN** `run_stream` emits `sql_executed` events carrying `raw_sql`, `executed_sql`, `engine`, `rls_applied`, `obj_id`, and `row_count` before the turn finishes

#### Scenario: Final report text is withheld until 0-Token grounding passes
- **WHEN** the model drafts a final answer containing an ungrounded number
- **THEN** `run_stream` does NOT emit the unverified draft text; it emits verification status events, performs rewrite/fallback, and emits `final_report` only after verification succeeds or deterministic fallback is generated
