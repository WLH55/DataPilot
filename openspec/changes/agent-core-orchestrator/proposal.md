## Why

DataPilot already has Layer 2 unbypassable SQL guardrails and Parquet/DuckDB execution (`data/`) as well as Layer 1/4 foundation services (`db/`, `observability/`, `llm/`, `semantic/`, `skills/`, `memory/`), but lacks the Layer 3 Agent orchestrator (`src/datapilot/agent/`) that connects them into an autonomous, resumable, auditable conversational analytics engine. Building this minimal, domain-agnostic LangGraph core now completes the entire backend analytics loop so Step 4 can expose it directly through FastAPI SSE and the Web workbench.

## What Changes

- Add `langgraph` and `langgraph-checkpoint-postgres` dependencies (strictly zero `langchain` imports).
- Add PostgreSQL checkpointer factory in `src/datapilot/db/checkpointer.py` (`AsyncPostgresSaver` over existing `psycopg3` pool/conninfo) so `src/datapilot/agent/` stays 100% free of database driver imports (`AGENT_FORBIDDEN_IMPORTS`).
- Implement `src/datapilot/agent/` core runtime:
  - Resumable LangGraph state graph, `AgentEvent` streaming contract (including transparent AI SQL, executed SQL/RLS metadata, DuckDB SQL, validated `ChartSpec` blocks, HITL interrupts, and post-verified final report), and `reconcile_dangling_tool_calls()` crash recovery.
  - Explicit-first Fast/Deep mode selection with lightweight `auto` intent routing and 5 external pure-function hard brakes driven by `core.policy.HarnessPolicy`.
  - 3-segment KV-cache-friendly `PromptComposer` and 60% 3-tier `ContextCompactor` (Parquet offloading, 0-Token observation masking of old tool outputs, `Fast`-model structured rolling summary protecting core semantic rules, active preferences, and live `DataObject` lineage).
  - Fixed 7 atomic tools (`retrieve_context`, `load_skill`, `run_warehouse_sql`, `run_duckdb_sql`, `render_report_block`, `ask_user`, `propose_memory`) with pre-loop `check_answerable`, turn-start TTL/cross-day staleness enforcement, `replaces_obj_id` partial DAG invalidation, 12-type `ChartType` schema + `validate_chart_eligibility`, and `propose_memory` 4-category allowlist + `semantic_metrics` cross-check.
  - Deep-mode grounded HITL `interrupt()` outline confirmation (`approve` / `revise` / `cancel`, plus `auto_approve_outline=True` for eval/batch) and dual post-delivery quality gates (mandatory 0-Token `answer_numbers` grounding for Fast & Deep + independent-context `Self-Judge` Post-Hook for Deep with 1 revision cycle and visible risk-banner fallback).
- Add L1 offline unit test suite (scripted Fake LLM boundary, zero DB/network), L2 real integration tests (`tests/integration/test_agent_e2e.py` against live PG 17 + MySQL + Doris), and an optional local CLI smoke runner (`scripts/run_agent_smoke.py`) for ad-hoc live API key testing.
- Explicitly defer `run_python_sandbox` container pool, `Explore` subagent, `Parallel Worker` fan-out, and FastAPI/Web UI to subsequent milestones.

## Capabilities

### New Capabilities
- `agent-langgraph-kernel-and-checkpointer`: LangGraph resumable execution graph, PG `AsyncPostgresSaver` factory in `db/`, dangling `tool_calls` crash reconciliation, explicit/`auto` Fast/Deep routing, 5 external pure-function hard brakes, Deep HITL outline `interrupt()` flow, and SQL-transparent `AgentEvent` streaming.
- `agent-prompt-and-context-compaction`: 3-segment KV-cache-friendly `PromptComposer` (dynamic active-tool rule pruning and isolated preference scoping) and 60% 3-tier `ContextCompactor` (0-Token observation masking + `Fast`-role rolling summary preserving protected semantic/lineage buckets).
- `agent-atomic-tools-and-lineage`: Fixed 7 business-agnostic atomic tools, fail-closed `check_answerable` pre-check, turn-start TTL/cross-day staleness guard with `replaces_obj_id` partial DAG reuse, `ChartSpec` 12-type validation, `propose_memory` 4-category allowlist + `semantic_metrics` cross-check, and OTel/`audit_traces`/`sql_audit_logs` emission.
- `agent-quality-gates-and-self-judge`: Mandatory 0-Token `answer_numbers` provenance verification (1 rewrite + deterministic Parquet fallback) for Fast & Deep, plus independent-context `Self-Judge` Post-Hook for Deep (statistical & causal auditing, 1 rewrite, visible audit-risk banner on residual/unavailable status).

### Modified Capabilities
<!-- None: Step 2 memory/preferences.py remains unchanged; preference allowlist and semantic metric cross-check are enforced at the Step 3 propose_memory tool boundary. -->

## Impact

- **Dependencies**: Adds `langgraph` and `langgraph-checkpoint-postgres` to `pyproject.toml` / `uv.lock` (no `langchain`, `asyncpg`, or `sqlalchemy.orm`).
- **Code**: Adds `src/datapilot/db/checkpointer.py`, `src/datapilot/agent/*`, `scripts/run_agent_smoke.py`, `tests/unit/test_agent_*.py`, and `tests/integration/test_agent_e2e.py`.
- **Architecture Boundaries**: Strictly satisfies `tests/unit/test_architecture_boundaries.py` (`agent/` never imports `datapilot.db`, `psycopg`, `sqlalchemy`, `pymysql`, `fastapi`, or `langchain`; zero hardcoded business rules or warehouse tables).
- **Observability & Persistence**: Uses existing PG 17 (`AsyncPostgresSaver` checkpoint tables via `setup()`, plus existing `audit_traces`, `sql_audit_logs`, `data_objects`, `user_preferences`, and `semantic_*` tables).
