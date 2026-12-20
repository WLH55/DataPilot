## ADDED Requirements

### Requirement: OpenTelemetry 步骤级 Span 采集与持久化
系统 MUST 在应用启动时通过 `setup_telemetry()` 装配标准 OpenTelemetry `PostgresSpanExporter` 并注入 `AgentOrchestrator`，为每轮问数中的关键阶段（语义检索、LLM 推理调用、SQL 护栏与数仓执行）记录 `trace_span`。每轮结束时（含异常退出路径），`AgentOrchestrator._persist_audit_trace` MUST 按 `trace_id` 清空并取出该轮 Spans 写入 `audit_traces.spans_json`（严禁硬编码为空数组 `[]`），以便排查每一步耗时瓶颈。

#### Scenario: 完成一轮问数后 spans_json 记录真实步骤耗时
- **WHEN** `AgentOrchestrator` 执行完成一轮包含检索、LLM 调用与 SQL 执行的问数
- **THEN** 落库的 `audit_traces.spans_json` 非空，且每条 Span 记录包含 `name`、`duration_ms` 与 `status`，同时导出器缓冲中不再残留该 `trace_id` 的 Span

## MODIFIED Requirements

### Requirement: LangGraph Core Engine Without LangChain or DB Coupling
The system SHALL implement the Layer 3 Agent orchestrator as a minimal two-node `langgraph` graph (`model` ⇄ `tools`) with strictly zero imports of `langchain`, `datapilot.db`, `psycopg`, `sqlalchemy`, `pymysql`, `aiomysql`, or `fastapi` inside `src/datapilot/agent/`. The graph MUST compile without a persistent checkpointer by default, and `AgentOrchestrator` MUST accept an optional `BaseCheckpointSaver` parameter as the extension point for future HITL or resume features. Conversation continuity across turns MUST come from prior turns supplied in `AgentTurnRequest` (loaded by the API layer from `chat_turns`), not from graph checkpoints.

#### Scenario: Offline unit tests run the full loop without PostgreSQL
- **WHEN** the orchestrator is instantiated in offline unit tests with a fake LLM, fake adapter, and no checkpointer
- **THEN** a multi-step turn (retrieve → SQL → recoverable error → rewritten SQL → chart → final report) completes without any running PostgreSQL instance

#### Scenario: Prior turns are supplied by the caller
- **WHEN** the API layer passes the last N question/answer pairs of the session in `AgentTurnRequest.history`
- **THEN** the composed prompt includes that history, and `tests/unit/test_architecture_boundaries.py` passes with zero violations

### Requirement: SQL-Transparent Real-Time Event Streaming With Post-Verified Prose
The orchestrator SHALL expose an async event stream (`run_stream`) emitting structured `AgentEvent` objects in real time for lifecycle stages, tool calls, SQL transparency payloads, and validated chart blocks. Every executed warehouse or DuckDB query MUST emit a SQL transparency event containing the AI-generated SQL, executed SQL / RLS status, target engine/datasource, produced `obj_id`, and row count. The final analytical prose MUST NOT be emitted until it passes 0-Token number grounding (with one rewrite attempt, then deterministic fallback). The stream MUST NOT emit interrupt events.

#### Scenario: Warehouse and DuckDB SQL statements stream transparently to UI
- **WHEN** the agent executes `run_warehouse_sql` and `run_duckdb_sql` during a turn
- **THEN** `run_stream` emits `sql_executed` events carrying `raw_sql`, `executed_sql`, `engine`, `rls_applied`, `obj_id`, and `row_count` before the turn finishes

#### Scenario: Final report text is withheld until 0-Token grounding passes
- **WHEN** the model drafts a final answer containing an ungrounded number
- **THEN** `run_stream` does NOT emit the unverified draft text; it performs one rewrite or a deterministic fallback and emits `final_report` only after verification succeeds or the fallback is generated

## REMOVED Requirements

### Requirement: Crash-Safe Dangling Tool Call Reconciliation
**Reason**: Without persistent checkpoints there is no resumed state that can contain dangling `tool_calls`.
**Migration**: Reintroduce together with a checkpointer if resume is ever needed.

### Requirement: Explicit-First Mode Selection With Auto Intent Routing
**Reason**: Fast/Deep modes are removed; a single policy serves all questions.
**Migration**: The `mode` request field is removed; clients stop sending it.

### Requirement: Five External Pure-Function Hard Brakes
**Reason**: Several of the legacy six thresholds overlap or falsely abort multi-table turns (`max_tool_errors`).
**Migration**: See 「单一运行策略与三类防死循环硬刹车契约」 in `agent-harness-and-error-contracts`.

### Requirement: Deep Mode Grounded HITL Outline Confirmation
**Reason**: The outline confirmation adds an extra LLM call and an interrupt round trip, and is not needed for asking questions.
**Migration**: None; the `/chat/resume/stream` endpoint and outline cards are removed.
