# Design

## Context

DataPilot is pre-production after completing the Semantic Layer and Agent Layer (Specs A–D). See `proposal.md` for full motivation and scope. Because no production user data exists yet, carrying Spec A/B/C transitional fallbacks, phantom aliases, dead stubs, and duplicated helpers adds unnecessary cognitive load for human line-by-line review and has already caused two live P0 bugs (`judge.py` `value_anchors` `"raw"` mismatch + `expand_table` missing `table_ref`, and governance UI React Query cache-key collisions).

## Goals / Non-Goals

**Goals:**
- Fix both P0 bugs (`value_anchors` contract across `tools.py`/`judge.py` and frontend React Query cache-key isolation) and eliminate prompt mode conflicts (`messages[0]` vs `turn_ctx`).
- Enforce single-source-of-truth contracts across Python and TypeScript: non-null `ColumnDisplayMeta.value_type`/`semantic_role` with defaults, strongly typed `SessionTurnRecord`/`SessionDetail`, complete `SessionStore` protocol, unified flat SSE frames, and strict `access_scope_hash` matching.
- Remove zero-consumer contracts (`VisibilityWhitelist`), dead stubs (`ChatClient.stream`), and un-wired islands (Decision 2 Option A) without breaking architecture import boundaries.
- Deduplicate repeated helpers (`GuardrailContext` loading, SQL read-only comment/function scanners, `InMemorySessionStore` extraction, frontend `parseRlsText`/error parsing/token modal) and close `.github/risk-rules.json` blind spots.

**Non-Goals:**
- Do NOT introduce new product features (no SSO, no preference memory, no `skills/`, no `evolution/`).
- Do NOT squash existing `rev_0001`–`rev_0008` Alembic migrations right now—defer optional migration squashing until pre-1.0 release freeze so per-phase DDL files remain readable while additional layers are still being built and local PostgreSQL databases require no reset.
- Do NOT remove legitimate runtime/external boundaries: `JSONB(none_as_null=True)`, `validate_asset(..., ignore_extra=True)` on immutable release reads, `PasswordCipher` MultiFernet rotation, LLM `tool_choice` vendor fallback, or Gemini Proto3 `index=0` handling.
- Do NOT wire the 3 half-built islands (`recheck_table_on_error`, `mark_objects_invalidated`/`list_expired_objects`, `EvalCase.expected_lane`/`min_rows`)—per user decision, delete them cleanly now and implement end-to-end only when prioritized.

## Decisions

### Decision 1: Safe `InMemorySessionStore` Extraction Without `agent/` -> `sqlalchemy` Leakage
- **Choice**: Extract `InMemorySessionStore` from `src/datapilot/agent/runner.py` into `src/datapilot/agent/memory_store.py` (zero DB/SQLAlchemy imports), complete the `SessionStore` Protocol in `src/datapilot/core/contracts.py`, move the 4 shared pure serialization helpers (`serialize_column_display_meta`, `serialize_pending_ask`, `truncate_session_title`, `extract_frozen_at`) into `src/datapilot/core/contracts.py`, and strongly type `SessionTurnRecord.judge_review: JudgeReview | None` and `SessionDetail.pending_ask: PendingAsk | None`.
- **Rationale / Alternatives**: Moving `InMemorySessionStore` into `datapilot/memory/in_memory.py` would trigger `datapilot/memory/__init__.py`'s eager import of `PgSessionStore` -> `sqlalchemy` + `db/tables.py`, violating the `agent/` architecture boundary test. Keeping `InMemorySessionStore` in `agent/memory_store.py` (and passing it explicitly in `evals/runner.py` instead of mutating `active_services.session_store = None`) cuts ~280 lines from `runner.py` with zero boundary risk.

### Decision 2: Mode-Neutral `messages[0]` and Clean `HarnessPolicy` Hierarchy
- **Choice**: Remove `mode` and `_build_mode_guidance` from `build_system_prompt()` (`src/datapilot/agent/prompts.py`). Express both `fast` and `deep` pacing solely inside `build_turn_context_message()` (`src/datapilot/agent/budget.py`) so `messages[0]` remains byte-identical across turns and never contradicts `mode="deep"`. Make `HarnessPolicy` the clean base dataclass in `src/datapilot/agent/policy.py` with `FastPolicy(HarnessPolicy)` and `DeepPolicy(HarnessPolicy)` as sibling presets (removing the unused `HarnessPolicy = FastPolicy` alias and zero-caller constructor parameters `AgentRunner(..., policy=...)` / `build_agent_runner(..., policy=..., max_sql_rows=...)` so per-turn `mode` + `enable_visualization` is the sole policy selector). Align default `enable_visualization: bool = True` across interactive API & runner while keeping `evals/runner.py` explicitly pinned to `mode="fast", enable_visualization=False`.
- **Rationale**: Fixes the live contradiction where `messages[0]` told deep sessions "尽量用 1~2 条精准 SQL" right before `turn_ctx` asked for multi-step drill-down, eliminates constructor-vs-per-turn mode overlap, and keeps `evals/runner.py` 100% isolated.

### Decision 3: Single-Source `value_anchors` Contract & Zero Phantom Aliases
- **Choice**: Add `_serialize_value_anchor(a)` in `src/datapilot/agent/tools.py` emitting `{"table_ref": a.table_ref, "col": a.column_name, "raw": a.raw_value, "label": a.label}` for both `_run_retrieve_context` and `_run_expand_table`. Update `extract_semantic_evidence_from_messages()` in `src/datapilot/agent/judge.py` to read `"raw"` (and preserve `"raw"` in dossier output) and remove all 8 phantom field aliases (`formula`, `expression`, `required_filters`, `title`, `content`, `severity`, `column`, `val`/`value`). Update `tests/unit/test_self_judge.py` to construct receipts exclusively via `tools.py` serializers.
- **Rationale**: Eliminates the live P0 bug where every `value_anchor` fed to `Self-Judge` had `val=""` and duplicated across `retrieve_context` + `expand_table`.

### Decision 4: Standalone `cancel_pending_ask()` Decoupled from LLM Config
- **Choice**: Move cancel-ask state transition logic into a standalone async function `cancel_pending_ask(session_store: SessionStore, session_id: str, *, actor: str) -> SessionState` (callable directly by `POST /api/v1/agent/sessions/{session_id}/cancel-ask` with `services.session_store` and also exposed via `AgentRunner.cancel_pending_ask` for convenience). Require `services.session_store` to be non-null instead of silently constructing an empty `InMemorySessionStore`.
- **Rationale**: Cancelling a `waiting_user` session only writes PostgreSQL state and must succeed even when LLM environment variables are unconfigured or temporarily disabled.

### Decision 5: Strict `PgSessionStore` Column Reads & Non-Null `ColumnDisplayMeta`
- **Choice**:
  - Leave existing `rev_0001`–`rev_0008` Alembic migrations and local PostgreSQL databases untouched (deferring optional squash until pre-1.0 freeze), while removing redundant `.get()` fallbacks on guaranteed `NOT NULL` columns in `PgSessionStore` and deleting obsolete pre-production compatibility unit tests (`test_pending_ask_serialize_deserialize_compat`, `test_column_meta_serialize_deserialize_backward_compat`).
  - Change `ColumnDisplayMeta.value_type: ColumnValueType = "categorical"` and `semantic_role: ColumnSemanticRole = "dimension"` (non-null defaults), safely map pre-refactor JSON `null` to those defaults while rejecting invalid enum strings with `ValueError` in `deserialize_column_display_meta`, and remove the 4 `None` fallback branches (`session_store.py`, `core/visualization.py`, `duckdb_executor.py`, `web/src/lib/chartEligibility.ts`).
- **Rationale / Alternatives**: Deferring the migration squash avoids unnecessary local DB resets while future layers may still add tables, and using sensible non-null defaults (Option A) removes all runtime `None` branches without forcing churn across ~40 unrelated unit test fixtures.

### Decision 6: Remove `VisibilityWhitelist` & Half-Wired Islands; Unify SQL Read-Only Safety
- **Choice**:
  - Delete `VisibilityWhitelist` and `_build_visibility_whitelist` from `src/datapilot/semantic/retriever.py`; `TableDetailView` already drives `GuardrailContext` completely.
  - Delete the half-wired islands per Decision 2 Option A: `WarehouseSyncStore.recheck_table_on_error`, `PgSessionStore.list_expired_objects` & `mark_objects_invalidated`, `EvalCase.expected_lane` & `min_rows`, `bm25.ValueAnchorSuggestion` & `suggest_value_anchors`, `parquet_store.invalidate_and_cleanup_objects`, and `core/env.apply_env_defaults`.
  - Make `src/datapilot/data/guardrails/_gate_readonly.py` the single source of truth for `has_executable_comment_or_hint` and `_DANGEROUS_FUNCTIONS`, imported by `data/adapters/base.py` (updating `validate_readonly_view_sql` so it also blocks `WITH RECURSIVE` and stops lagging behind `_gate_readonly.py`) and `semantic/linter.py`.
  - Consolidate the 4 duplicated `GuardrailContext.from_release_package` helpers into one shared async builder in `src/datapilot/data/executor.py` (`load_release_guardrail_context`) and remove zero-caller `SafeQueryExecutor.__init__(guardrail=..., translator=...)` injection params.
- **Rationale**: Eliminates security-drift risk between duplicated SQL scanners and strips ~600 lines of zero-consumer code.

### Decision 7: Flat SSE Wire Contract & Frontend Cache/Type Hygiene
- **Choice**:
  - Standardize every SSE event in `src/datapilot/api/routes/agent.py` as a single flat JSON object (no duplicating `block`/`pending_ask`/`judge_review` inside both top-level and `payload["data"]`). Remove unused `StreamAgentAskOptions.endpoint` and double-unwrapping fallbacks (`ev.data.data`, `parsedData.kind`, `parsed.detail`) in `web/src/lib/sse.ts`, `web/src/lib/api.ts`, and `web/src/pages/WorkbenchPage.tsx`, and close `activeReport` when `final.report_blocks` is empty (propagating `replace_previous` on fallback table blocks).
  - Fix React Query `queryKey` collisions by encoding `includeDisabled` in every `listAssets` query key across `TablesPage.tsx`, `JoinsPage.tsx`, `MetricsPage.tsx`, and `RulesPage.tsx`.
  - Fix `DatasourceTestResult` (`engine: WarehouseEngine | null`, `database_name: string | null`), remove phantom `ReportListItem.domain_code` and dead `ApiEnvelope`, remove hardcoded `tianji_bi`/`19030` initial form values in `DomainsPage.tsx`, remove obsolete Spec C checkbox copy in `DataTableView.tsx`/`ReportCanvas.tsx`, remove orphan `RouteDraft.filter` state (not exposed in UI), guard `chartCompiler.ts` so duplicate `(xKey, seriesKey)` cells are summed ONLY when column `additivity === "additive"` (protecting `non_additive`, `semi_additive`, and `null` columns), and extract shared `parseRlsText`, HTTP error parser, and Admin Token Modal.

## Risks / Trade-offs

- **[Risk] Removing `build_system_prompt(mode=...)` alters prompt text for fast-mode evals (`evals/runner.py`)** -> Mitigation: Keep fast-mode pacing guidance concise in `build_turn_context_message()` or preserve exact fast-mode behavior when `mode="fast", enable_visualization=False`, and verify via unit tests + `scripts/verify.py`.
- **[Risk] Changing SSE wire payload to flat shape breaks existing SSE unit tests** -> Mitigation: Update `tests/unit/test_agent_api_and_cli.py`, `web/src/lib/sse.ts`, and `web/src/lib/sse.test.ts` atomically within Batch 4.
- **[Risk] Removing `VisibilityWhitelist` and backward-compat re-exports touches multiple test files** -> Mitigation: Execute in 4 independent, verified batches (`scripts/verify.py` + PG tests + `web` tests passing after each batch).

## Migration Plan

1. Archive completed changes (`harden-verification-and-contract-gates`, `add-visualization-workbench-and-sse-stream`, `add-deep-analysis-hitl-and-self-judge`) in order before archiving `refactor-preprod-architecture-cleanup`.
2. Execute Batches 1 -> 4 sequentially, passing `scripts/verify.py` (with `DATAPILOT_TEST_DATABASE_URL`) at the end of every batch. No PostgreSQL schema reset or data migration is required.
