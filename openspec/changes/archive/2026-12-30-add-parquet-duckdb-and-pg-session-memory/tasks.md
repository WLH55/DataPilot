# Tasks

## 1. Dependencies, Configuration & Core Contracts

- [x] 1.1 Add `duckdb` and `pyarrow` to `pyproject.toml`, update `uv.lock` (plus minimal scoped `mypy` overrides if required), add `.datapilot_data/` to `.gitignore`, and document the 6 new Spec B env vars in `.env.example`; verify with `uv lock --check` and `uv run python -c "import duckdb, pyarrow"`.
- [x] 1.2 Extend `src/datapilot/core/contracts.py` (`DataObjectMeta`, `SessionState`, `SessionTurnRecord`, `SessionDetail`) and `src/datapilot/api/settings.py` (`max_query_rows=10000`, `parquet_dir`, `parquet_ttl_hours=24`, `duckdb_memory_limit="512MB"`, `duckdb_threads=2`, `duckdb_timeout_seconds=10`) while preserving `core/` zero-framework import whitelist; verify with `uv run mypy src/datapilot/core src/datapilot/api/settings.py`.
- [x] 1.3 Add `"duckdb"` and `"pyarrow"` to `AGENT_FORBIDDEN_IMPORTS` in `tests/unit/test_architecture_boundaries.py` (with self-test coverage for violations); verify with `uv run pytest tests/unit/test_architecture_boundaries.py`.

## 2. Warehouse Row Cap, `LIMIT+1` Probe, Anti-`SELECT NULL` & Ungrouped Empty Detection

- [x] 2.1 Implement Gate 2.1 anti-`SELECT NULL`/constant-only SQL rejection and top-level AST `LIMIT max_rows+1` clamping (preserving smaller integer `LIMIT <= max_rows`) in `src/datapilot/data/guardrails/sql_guardrail.py`, and add unit tests covering `SELECT NULL`, `SELECT 0 FROM tbl`, `COUNT(*)`, `LIMIT 20`, and unbounded queries; verify with `uv run pytest tests/unit/test_sql_guardrail.py`.
- [x] 2.2 Raise configurable `max_rows` ceiling in `src/datapilot/data/adapters/base.py` and `src/datapilot/data/executor.py`, emit `is_truncated: bool` via the `max_rows + 1` probe, and update `src/datapilot/data/guardrails/translator.py` for lazy top-40 `display_rows` formatting and ungrouped single-row all-NULL/`COUNT=0` empty-result detection; verify with unit tests in `tests/unit/test_result_translator.py` and `tests/unit/test_safe_query_executor.py`.

## 3. Immutable Zstd `ParquetStore`, TTL Cleanup & Direct Invalidation

- [x] 3.1 Implement `ParquetStore` protocol and `LocalParquetStore` in `src/datapilot/data/parquet_store.py` (atomic `.tmp` rename, Zstd compression, strict `(session_id, obj_id)` regex & path-containment check, `Decimal`/`date`/`datetime`/0-row schema fidelity, lazy TTL sweep, and deterministic invalidation helper for TTL / `Asia/Shanghai` natural-day rollover / `watermark_date` change); verify with unit tests in `tests/unit/test_parquet_store.py`.
- [x] 3.2 Hook optional Parquet TTL cleanup into `src/datapilot/api/scheduler.py` and expose a `parquet-cleanup` CLI command in `src/datapilot/api/cli.py`; verify with offline unit tests confirming expired files and empty session directories are removed cleanly.

## 4. Ephemeral `:memory:` DuckDB Sandbox, 4 Guardrails & 3-Layer Lineage

- [x] 4.1 Implement `DuckDbExecutor` in `src/datapilot/data/duckdb_executor.py` enforcing all 4 guardrails (read-only `sqlglot(read="duckdb")` AST, active non-truncated `obj_id` whitelist, Python `pyarrow.parquet.read_table` + `conn.register` BEFORE locking `enable_external_access=false`/`lock_configuration=true`/memory/threads/0B temp + worker-thread watchdog `conn.interrupt()`, and cross-object additivity hard-blocking `non_additive` `SUM`/`AVG` & `semi_additive` `SUM`), 3-layer AST column lineage inheritance (anti-laundering `lane="yellow"`), and immutable Parquet output materialization; verify with unit tests in `tests/unit/test_duckdb_executor.py` covering sandbox escape attempts, timeout interruption, truncation blocking, additivity blocking, and lineage inheritance.

## 5. PostgreSQL 3-Table `SessionStore` (`rev_0006`) & `src/datapilot/memory/`

- [x] 5.1 Define `agent_sessions`, `agent_turns`, and `agent_data_objects` (with `expires_at` index and `ON DELETE CASCADE` FKs) in `src/datapilot/db/tables.py` and create Alembic migration `src/datapilot/db/migrations/versions/rev_0006_agent_sessions_and_objects.py` (`down_revision = "0005"`); verify upgrade and downgrade cleanly (`alembic upgrade head` -> `downgrade 0005` -> `upgrade head`) against local PG.
- [x] 5.2 Implement `PgSessionStore` and `compute_access_scope_hash` in `src/datapilot/memory/session_store.py` (exporting via `src/datapilot/memory/__init__.py`) with single-transaction end-of-turn atomic save, `version` optimistic lock (`ConflictError` on mismatch), `actor` ownership check, session detail query, and object invalidation persistence; verify with unit/PG tests in `tests/unit/test_pg_session_store.py`.

## 6. Agent Loop Multi-Turn Integration, `run_duckdb_sql` Tool & Level-2 Compression

- [x] 6.1 Register the 5th read-only atomic tool `run_duckdb_sql` in `src/datapilot/agent/tools.py` (and `AgentPorts`), materialize `run_warehouse_sql` and `run_duckdb_sql` outputs to `ParquetStore` with monotonic `obj_id` (`max_seq + 1`), enforce shared `max_sql_retries=3` budget, and update `src/datapilot/agent/budget.py` & `runner.py` to protect `"run_duckdb_sql"` alongside `"run_warehouse_sql"` in Level-1 ~60% folding; verify with unit tests in `tests/unit/test_agent_core.py`.
- [x] 6.2 Implement Level-2 ~80% `Fast` rolling context summarization in `src/datapilot/agent/budget.py` and wire it into `AgentRunner.run()` (protecting `[0] system`, injected active `DataObject` manifest, and tail 2 complete turns without splitting tool-call pairs; fail-open skip on `fast` error/timeout); verify with unit tests covering slicing boundaries, tool-call pair safety, and fail-open behavior.
- [x] 6.3 Wire multi-turn resume and grounding fixes in `src/datapilot/agent/runner.py` and `src/datapilot/agent/grounding.py`: live `GuardrailContext` rebuild from `(domain_code, visible_table_refs)`, `AccessScope` fingerprint verification forbidding stale/privilege-drifted Parquet reuse, `status="active"` reset, 0-Token retry draft cleanup, active historical `DataObject` pool for multi-turn grounding, and non-empty leaf-table rendering in `render_deterministic_fallback()` / `render_soft_grounding_appendix()`; verify with unit tests in `tests/unit/test_agent_core.py`.

## 7. API & CLI Multi-Turn Wiring and Read-Only Session Inspection

- [x] 7.1 Wire `LocalParquetStore`, `DuckDbExecutor`, `PgSessionStore`, and `resolve_agent_actor` into `src/datapilot/api/deps.py`, `src/datapilot/api/routes/agent.py`, `src/datapilot/api/schemas.py`, and `src/datapilot/api/cli.py`, and add read-only `GET /api/v1/agent/sessions/{session_id}` (unified `ApiResponse` envelope, `require_admin_auth`, `actor` ownership check, `409` optimistic lock handling); verify with tests in `tests/unit/test_agent_api_and_cli.py`.

## 8. End-to-End Integration, Live Regression & Repo Verification

- [x] 8.1 Add a dedicated Spec B live integration test in `tests/integration/test_spec_b_duckdb_and_multiturn.py` verifying dual-fact-table MySQL fetches materialized to Parquet -> `run_duckdb_sql` cross-table computation -> Turn 2 resume with the same `session_id` reusing Parquet without re-querying MySQL -> `GET /api/v1/agent/sessions/{session_id}` returning both raw turns and lineage; verify it passes against local Docker PG17 + MySQL `tianji_bi`.
- [x] 8.2 Run `uv run python -m datapilot.evals run --split dev_tuning --baseline .eval_runs/20261229_093025_773_dev_tuning.json --output-dir .eval_runs` and verify zero regressions (`broke == 0`) while keeping `heldout_golden` untouched.
- [x] 8.3 Update `docs/12-agent-layer-design-and-qa.md` Section 6 Spec B roadmap cell to match finalized Spec B scope and run full repo verification (`uv run python scripts/verify.py`, `uv lock --check`, `openspec validate --specs`).
