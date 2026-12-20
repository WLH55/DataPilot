## ADDED Requirements

### Requirement: Four Registered Business-Agnostic Atomic Tools
The agent SHALL expose exactly four default atomic tools through a registry-based `AgentToolExecutor`: `retrieve_context`, `run_warehouse_sql`, `run_duckdb_sql`, and `render_report_block`. Every tool call MUST validate arguments with Pydantic, filter assets and tables by the current `UserContext` authorization intersection, and classify failures as `recoverable` (fed back to the model) or `fail_closed` (terminating the turn). The registry MUST allow additional tools to be registered later without changing the ReAct loop.

#### Scenario: Unknown tool name is rejected as recoverable
- **WHEN** the model calls a tool name that is not registered
- **THEN** the executor returns a recoverable error listing the registered tool names and the loop continues within the step budget

#### Scenario: Retrieval never exposes unauthorized tables
- **WHEN** `retrieve_context` matches a table outside the user's table grants
- **THEN** that table, its columns, and its few-shots are omitted from the tool result and from `visible_tables`

### Requirement: ChartSpec Eligibility Enforcement
`render_report_block` SHALL validate every chart payload against the pure-data `ChartSpec` contract and the additivity-based chart eligibility check before emitting a `chart_block` event, and MUST reject charts that reference unknown columns or an unregistered `obj_id`.

#### Scenario: Ineligible pie chart for a ratio metric is rejected
- **WHEN** the model requests a `pie` chart whose measure column is `non_additive`
- **THEN** the tool returns a recoverable error naming the eligible chart types and no `chart_block` event is emitted

## REMOVED Requirements

### Requirement: Fixed Seven Business-Agnostic Atomic Tools
**Reason**: `load_skill`, `ask_user`, and `propose_memory` serve features removed by this change (skill registry, HITL interrupts, preference memory).
**Migration**: Replaced by "Four Registered Business-Agnostic Atomic Tools"; removed tools can be re-registered via the executor registry when needed.

### Requirement: Pre-Loop Fail-Closed Answerability Gate
**Reason**: It duplicates `retrieve_context`, issues many extra DB queries, and wrongly refuses legitimate questions.
**Migration**: If retrieval returns no authorized table, the model is instructed to answer honestly without SQL; authorization is still enforced by guardrails.

### Requirement: Turn-Start Lineage Staleness Enforcement and Partial DAG Reuse
**Reason**: There is no replacement/invalidation workflow on the main flow; every question queries fresh data.
**Migration**: `DataObjectMeta` is still registered per session for chart and DuckDB lookup (see `memory-lineage-and-preferences`).

### Requirement: ChartSpec Eligibility and Skill Safety Enforcement
**Reason**: Skill templates are removed; only the ChartSpec eligibility part remains.
**Migration**: Replaced by "ChartSpec Eligibility Enforcement".

### Requirement: Hardened Preference Proposal Allowlist and Semantic Metric Cross-Check
**Reason**: Preference memory is removed.
**Migration**: None; user-specific defaults can be reintroduced as a separate change.
