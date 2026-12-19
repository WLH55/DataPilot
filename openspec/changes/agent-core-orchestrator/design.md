## Context

Step 1 (`data-execution-and-guardrails`) delivered Layer 2 unbypassable SQL guardrails, read-only Doris/MySQL adapters, Zstd Parquet storage, stateless `:memory:` DuckDB, and 0-Token `answer_numbers` provenance verification (`src/datapilot/data/`). Step 2 (`db-semantic-and-llm-foundation`) delivered PostgreSQL 17 persistence (`db/`), standard OpenTelemetry + PG audit tables (`observability/`), the 4-role OpenAI-compatible gateway + real `tiktoken` budget (`llm/`), generic semantic catalog/DDL drafter/per-collection RRF retrieval/pure-data skills (`semantic/`, `skills/`), and lineage + explicit scoped preferences (`memory/`).

Step 3 (`agent-core-orchestrator`) builds the Layer 3 orchestration brain (`src/datapilot/agent/`) plus a thin PostgreSQL checkpointer bridge (`src/datapilot/db/checkpointer.py`) that integrates Layers 1, 2, and 4 into a resumable, auditable, business-agnostic Data Agent engine ready for Step 4's FastAPI SSE and Web UI.

**Hard Architectural Constraints:**
- `tests/unit/test_architecture_boundaries.py` strictly forbids importing `langchain`, `asyncpg`, or `sqlalchemy.orm` anywhere, and strictly forbids importing `datapilot.db`, `psycopg`, `sqlalchemy`, `pymysql`, `aiomysql`, `fastapi`, or `starlette` inside `src/datapilot/agent/`.
- Zero hardcoded business metrics, rules, or warehouse tables inside `src/datapilot/agent/` or `skills/`.
- All code must satisfy `ruff check`, `ruff format`, `mypy` (`disallow_untyped_defs = true`), and offline `pytest` isolation.

## Goals / Non-Goals

**Goals:**
- Implement a minimal, transparent LangGraph `StateGraph` ReAct core with PostgreSQL 17 checkpoint persistence (`AsyncPostgresSaver`) injected via `BaseCheckpointSaver` so `agent/` stays decoupled from DB drivers.
- Support crash recovery via `reconcile_dangling_tool_calls()`, explicit-first Fast/Deep mode selection with lightweight `auto` intent routing, and 5 external pure-function hard brakes driven by `HarnessPolicy`.
- Implement a 3-segment KV-cache-friendly `PromptComposer` and 60% 3-tier `ContextCompactor` (Parquet offloading, 0-Token observation masking, `Fast`-model structured rolling summary).
- Implement fixed 7 atomic tools (`retrieve_context`, `load_skill`, `run_warehouse_sql`, `run_duckdb_sql`, `render_report_block`, `ask_user`, `propose_memory`) with fail-closed `check_answerable`, turn-start TTL/cross-day lineage staleness guard, `replaces_obj_id` partial DAG invalidation, 12-type `ChartSpec` validation, and hardened `propose_memory` 4-category allowlist + `semantic_metrics` cross-check.
- Implement Deep-mode grounded HITL `interrupt()` outline confirmation (`approve` / `revise` / `cancel` + `auto_approve_outline=True`), real-time SQL-transparent `AgentEvent` streaming, mandatory 0-Token number grounding for Fast & Deep, and Deep-only independent-context `Self-Judge` with visible risk-banner fallback.
- Provide full L1 offline tests (Fake LLM + `MemorySaver`), L2 real PG 17 + MySQL + Doris integration tests, and an optional CLI smoke script (`scripts/run_agent_smoke.py`).

**Non-Goals:**
- On-demand Docker Python container sandbox (`run_python_sandbox` / `sandbox/`), `Explore` read-only subagent, and `Parallel Worker` multi-section concurrent fan-out (deferred post-MVP).
- FastAPI REST/SSE endpoints, session auth, Next.js Web workbench (Step 4).
- Modifying Step 2 `memory/preferences.py` storage schema or pre-seeding domain-specific `tianji_bi` business formulas.

## Decisions

### 1. Isolate `AsyncPostgresSaver` in `src/datapilot/db/checkpointer.py`
- **Choice**: Create `PostgresCheckpointerManager` / `create_postgres_checkpointer()` in `src/datapilot/db/checkpointer.py` using `langgraph-checkpoint-postgres` + `psycopg_pool.AsyncConnectionPool` (calling `ensure_compatible_event_loop_policy()` for Windows compatibility and `await saver.setup()` for LangGraph checkpoint tables). Inject any `BaseCheckpointSaver` into `AgentOrchestrator` (defaulting to `InMemorySaver` in offline tests).
- **Rationale**: `AGENT_FORBIDDEN_IMPORTS` forbids `datapilot.db` and `psycopg` in `src/datapilot/agent/`. Dependency injection preserves strict boundary compliance and makes L1 unit tests 100% offline.
- **Alternative Considered**: Putting `AsyncPostgresSaver` directly inside `agent/` (rejected: violates `test_architecture_boundaries.py` and couples orchestration to PG).

### 2. Explicit-First Mode Selection + Lightweight `auto` Intent Router
- **Choice**: `AgentTurnRequest.mode` accepts `"fast" | "deep" | "auto"` (default `"auto"`). Explicit `"fast"` / `"deep"` immediately selects `FAST_POLICY` / `DEEP_POLICY`. `"auto"` runs a deterministic keyword/structure heuristic first (catching attribution/root-cause/report phrases like "为什么", "归因", "分析报告", "深入拆解", "对比分析" -> `DEEP_POLICY`, simple lookups/trends -> `FAST_POLICY`), with optional injectable `ModeClassifier` hook for `Fast`-model classification if ambiguous.
- **Rationale**: Respects user agency when toggled explicitly in Web UI while giving smart defaults for zero-click / IM prompts without burning extra LLM latency on obvious requests.

### 3. Deep Mode Grounded HITL Outline After Retrieval
- **Choice**: Under `DEEP_POLICY` (`require_outline_approval=True`), the graph runs `retrieve_context` (and optional skill catalog lookup) BEFORE generating a structured `AnalysisOutline` (`objective`, `planned_steps`, `target_tables`, `target_metrics`, `planned_charts`, `caveats`). If `auto_approve_outline=False`, the outline node calls LangGraph `interrupt({"kind": "outline_approval", "outline": ...})` and persists state to PG. Resuming accepts `{"action": "approve"}`, `{"action": "revise", "feedback": "..."}` (regenerates outline once), or `{"action": "cancel"}`.
- **Rationale**: Grounding the outline in real retrieved tables/metrics/caveats prevents promising nonexistent columns to the user; `auto_approve_outline=True` unblocks headless CLI/eval automation.

### 4. Preference Anti-Tampering Allowlist & Metric Cross-Check in Step 3 `propose_memory` (Q20 Option B)
- **Choice**: Keep Step 2 `src/datapilot/memory/preferences.py` untouched as a general preference store (preserving its 14-namespace blocklist). In Step 3 `agent/tools.py`, wrap `propose_memory` with a strict defense-in-depth guard:
  1. `preference_key` MUST start with `display.`, `report.`, `filter.`, or `format.` and pass `validate_preference_key()`.
  2. `preference_value` MUST be a scalar (`str | int | float | bool`) or short list of scalars (`<= 10` items), with string length `<= 120` chars and rejecting SQL/formula operators or multi-sentence override prose.
  3. Cross-check `preference_key`, `preference_value`, and `description` against certified `semantic_metrics` names and synonyms via an injected `MetricCatalogLookup` (backed by `SemanticStore.export_bundle()` or cached metric names), raising `FailClosedError("PREFERENCE_CANNOT_OVERRIDE_ENTERPRISE_METRIC")` on match.
  4. `PromptComposer` wraps active preferences inside an explicit display/filter-only fence.
- **Rationale**: Closes the innocuous-key (`display.note`) and prose-injection loophole without modifying Step 2 modules or coupling `memory/` to `semantic/`.

### 5. Three-Segment KV-Cache-Friendly Prompt & 60% Three-Tier Compaction
- **Choice**:
  - **Segment 1 (Static Prefix)**: System discipline, active tool rules (dynamically pruned when inactive—zero `run_python_sandbox` text, zero analysis SOP catalog under `FAST_POLICY`), 3-line chart selection guidance, and JSON Schema for active tools (auto-including the 12 `ChartType` values). Byte-stable across turns for provider KV-cache hits.
  - **Segment 2 (Protected Working Board)**: Dynamically populated with ONLY the current session's retrieved certified metrics, active business rules, overlapping events, scope-fenced active preferences, and live `DataObject` lineage manifest (`obj_id`, columns, row_count, upstream_ids, status). Counted as `protected_tokens` and NEVER trimmed.
  - **Segment 3 (Compressible History)**: Dialogue and tool messages. Before each LLM call, `check_context_budget(protected_tokens, history_tokens, max_context_tokens)` checks the 60% threshold. When `should_fold=True`: Tier 2 replaces tool outputs older than `recent_turns_to_keep` (default 3) with single-line deterministic anchors (0 Token); if still `>= 60%`, Tier 3 invokes `ModelRole.FAST` to roll older completed turns into a 4-section structured memo (confirmed constraints, live `obj_id`s & columns, verified findings, open todos), keeping Segment 2 and recent 3 turns verbatim.
- **Rationale**: Eliminates Context Rot and Chinese token undercounting while maximizing KV-cache reuse and preventing amnesia on active caveats/lineages.

### 6. Turn-Start Lineage Staleness Enforcement & `replaces_obj_id` Partial DAG Reuse
- **Choice**: At the entry of every turn, the orchestrator loads existing session `LineageRecord`s, runs `LineageManager.apply_invalidation(session_id, changed_obj_ids=(), mark_cross_day_stale=True)` to mark expired (24h TTL) and cross-day objects stale, and excludes stale objects from DuckDB execution (`run_duckdb_sql` raises `RecoverableToolError("STALE_DATA_OBJECT")` if an input `obj_id` is not `active`). Both `run_warehouse_sql` and `run_duckdb_sql` accept an optional `replaces_obj_id` parameter that cascades staleness via `apply_invalidation(changed_obj_ids=[replaces_obj_id])`, letting unchanged branches (e.g., `obj_1`) stay directly reusable.
- **Rationale**: Deterministic protection against stale Parquet with zero extra LLM intent-parsing hops.

### 7. SQL-Transparent Streaming + Post-Verified Final Prose + Independent `Self-Judge`
- **Choice**:
  - `AgentOrchestrator.run_stream()` yields real-time `AgentEvent` items: `mode_selected`, `answerable_checked`, `step_started`, `tool_called`, `sql_executed` (exposing `raw_sql`, `executed_sql`, `engine`, `datasource_id`, `rls_applied`, `obj_id`, `row_count`, `elapsed_ms`, `upstream_ids`), `chart_block` (with `ChartSpec` + `eligible_chart_types`), `compaction_applied`, `outline_interrupt`, `ask_user_interrupt`, `verification_status`, and finally `final_report`.
  - Final prose is withheld until `DataExecutor.verify_answer_numbers()` passes (1 rewrite on mismatch -> deterministic `format_grounded_fallback_summary()` fallback).
  - Under `DEEP_POLICY`, `Self-Judge` runs in a brand-new message list (`ModelRole.JUDGE`, zero main-brain CoT) auditing statistical validity & causal overclaims. On failure, triggers 1 revision (re-verified by 0-Token grounding). If still flagged or if `ModelRole.JUDGE` errors/times out, the 0-Token-verified report and charts are delivered with a mandatory visible top-level `"独立审计风险提示"` banner.
- **Rationale**: Gives analysts full SQL transparency in real time while guaranteeing hallucinated numbers never flash on screen and Deep reports are never silently discarded on transient judge outages.

### 8. Standalone CLI Smoke Script Outside `src/datapilot/agent/`
- **Choice**: Place the optional real-API-key smoke runner at `scripts/run_agent_smoke.py` rather than inside `src/datapilot/agent/`.
- **Rationale**: A CLI wiring real PG 17, Doris/MySQL adapters, and `LlmRouter` must import `datapilot.db`; placing it under `scripts/` preserves zero `datapilot.db` imports inside `src/datapilot/agent/`.

## Module Layout

```text
src/datapilot/
├── db/
│   └── checkpointer.py         # AsyncPostgresSaver factory + setup() over psycopg3
└── agent/
    ├── __init__.py             # Public exports
    ├── state.py                # AgentTurnRequest, AgentEvent, AnalysisOutline, AgentGraphState, ToolRuntimeDeps
    ├── reconcile.py            # reconcile_dangling_tool_calls() crash recovery
    ├── brakes.py               # 5 external pure-function hard brakes consuming HarnessPolicy
    ├── prompt.py               # 3-segment KV-cache-friendly PromptComposer
    ├── context.py              # 60% 3-tier ContextCompactor (0-Token masking + Fast summary)
    ├── tools.py                # Fixed 7 atomic tools + propose_memory guard + SQL/chart/lineage wiring
    ├── judge.py                # Mandatory 0-Token gate controller + Deep independent Self-Judge
    ├── graph.py                # LangGraph StateGraph (check_answerable -> outline HITL -> ReAct -> verify)
    └── orchestrator.py         # AgentOrchestrator facade (run, resume, run_stream, mode routing, audit emission)
scripts/
└── run_agent_smoke.py          # Optional local CLI smoke runner for live LLM API testing
```

## Risks / Trade-offs

- **[LangGraph transitive dependencies]** → Verify during Wave 1 `uv add langgraph langgraph-checkpoint-postgres` that `langgraph` installs cleanly on Python 3.12 + Windows without requiring any `langchain` imports in our source (`test_architecture_boundaries.py` enforces zero `langchain` imports).
- **[Windows `psycopg3` async event loop]** → `db/checkpointer.py` calls `ensure_compatible_event_loop_policy()` (already proven in Step 2) and documents `WindowsSelectorEventLoopPolicy` usage for `AsyncPostgresSaver`.
- **[LangGraph `interrupt()` + `AsyncPostgresSaver` serialization]** → Keep LangGraph graph state strictly JSON/msgpack-serializable (plain dicts/lists/primitives; reconstruct frozen Pydantic contracts at node boundaries) so checkpoint persistence never fails on non-serializable runtime handles (like DB pools or `LlmRouter`, which are passed via closure/context rather than stored in graph state).
- **[Self-Judge latency / JSON parse variance]** → Parse `Self-Judge` structured JSON defensively with explicit fallback to visible audit-risk banner on malformed output or timeout, never crashing an already 0-Token-verified report.

## Open Questions

None. All 7 design branches (mode routing, Deep HITL outline timing, preference allowlist placement, Self-Judge failure fallback, SQL-transparent streaming & post-verified prose, turn-start lineage staleness + `replaces_obj_id`, and subagent/testing scope) were resolved and confirmed with the user.
