# Proposal

## Why

Spec A delivered the Fast Path single-turn Agent loop and 44-case evaluation baseline, but query results currently live only in ephemeral Python memory (capped at 1,000 rows without truncation detection), cross-source or dual-fact-table analytical joins cannot be computed safely after warehouse fetches, and multi-turn sessions lose state across turns or server restarts. Spec B adds immutable Zstd Parquet externalization, an ephemeral `:memory:` DuckDB compute sandbox (`run_duckdb_sql`), and PostgreSQL-backed multi-turn session & lineage memory so DataPilot supports reliable multi-table secondary computation and continuous multi-turn analysis without over-engineering.

## What Changes

- **Warehouse row ceiling & truncation safety**: Raise configurable warehouse fetch ceiling to `10,000` rows (`DATAPILOT_MAX_QUERY_ROWS`), apply top-level AST `LIMIT max_rows + 1` probing (leaving smaller user/AI `LIMIT` intact), emit `is_truncated` on `GuardedQueryResult` / `DataObjectMeta`, lazily format top-40 `display_rows` preview, block zero-table / pure-constant (`SELECT NULL`) queries in Gate 2.1, and recognize ungrouped all-NULL/`COUNT=0` aggregate rows as empty results in Gate 3 so existing offline dictionary and watermark hints apply without forced retries.
- **Immutable Zstd Parquet storage & deterministic invalidation**: Introduce a pluggable `ParquetStore` protocol with a local directory backend (`DATAPILOT_PARQUET_DIR/<session_id>/<obj_id>.parquet`, atomic `.tmp` rename, strict path-traversal guard) and configurable TTL (`DATAPILOT_PARQUET_TTL_HOURS`, default `24h`, lazy startup/write sweep + optional scheduler/CLI cleanup). Expire and directly invalidate/clean up Parquets on TTL expiration, `Asia/Shanghai` natural-day rollover, or `warehouse_table_states.watermark_date` change (no `[STALE]` soft state).
- **Ephemeral `:memory:` DuckDB sandbox & 5th atomic tool (`run_duckdb_sql`)**: Add `duckdb` and `pyarrow` strictly inside `src/datapilot/data/` (and forbid both in `src/datapilot/agent/` via architecture boundary tests). Enforce 4 dedicated DuckDB guardrails (read-only AST, active non-truncated `obj_id` whitelist, physical sandbox via `pyarrow.parquet.read_table` + `conn.register` before locking `enable_external_access=false`/`lock_configuration=true` + resource caps + watchdog `conn.interrupt()`, and cross-object additivity blocking `non_additive` `SUM`/`AVG` and `semi_additive` `SUM`), 3-layer AST column lineage inheritance (anti-laundering `lane="yellow"` for new derived columns), and immutable output materialization with `parent_obj_ids` and inherited ancestor watermarks.
- **PostgreSQL 3-table `SessionStore` & Level-2 ~80% `Fast` compression**: Add Alembic migration `rev_0006` with 3 SQLAlchemy 2.0 Core tables (`agent_sessions` with `version` optimistic lock, `agent_turns` append-only lossless history, `agent_data_objects` Parquet & lineage manifest) and repository in `src/datapilot/memory/`. Save atomically at end of turn; rebuild `GuardrailContext` live from `(domain_code, visible_table_refs)`; enforce `actor` ownership and `AccessScope` SHA-256 fingerprint binding; fix monotonic `obj_id` numbering, 0-Token retry draft cleanup, multi-turn historical grounding pool, and non-empty leaf-table fallback rendering; add Level-2 ~80% `Fast` 5-section rolling context summarization with fail-open fallback.
- **API & CLI multi-turn wiring**: Wire PG `SessionStore` and `actor` resolution into `POST /api/v1/agent/ask` and `uv run datapilot ask --session-id`, and add read-only `GET /api/v1/agent/sessions/{session_id}` returning the unified `ApiResponse` envelope with lossless `turns` and `data_objects` lineage.
- **Explicit Non-Goals (Out of Scope for Spec B)**:
  - Cross-domain session mixing (Spec B stays single-domain per session, supporting dual-fact-table and multi-datasource within one domain).
  - Heavy 3-level dynamic warehouse empty-result SQL probes (pruned due to low ROI given existing `ValueAnchorAsset` and `watermark_date`).
  - SSE streaming `on_event` hooks (deferred to Spec C), bounded concurrent read-tool execution (deferred to Spec D), and MinIO object storage.

## Capabilities

### New Capabilities
- `parquet-duckdb-and-session-memory`: Immutable Zstd Parquet externalization with deterministic TTL/day/watermark invalidation, ephemeral `:memory:` DuckDB physical sandbox (`run_duckdb_sql`) with 4 guardrails and 3-layer column lineage, PostgreSQL 3-table `SessionStore` (`src/datapilot/memory/`) with optimistic locking and `AccessScope` binding, Level-2 ~80% `Fast` context summarization, and `duckdb`/`pyarrow` architecture boundary enforcement.

### Modified Capabilities
- `sql-guardrails-and-translator`: Add Gate 2.1 anti-`SELECT NULL`/constant-only SQL block, Gate 3 ungrouped all-NULL/`COUNT=0` empty-result detection with lazy preview formatting, and `SafeQueryExecutor` configurable `10,000`-row ceiling with AST `LIMIT max_rows+1` truncation probing (`is_truncated`).
- `agent-core-and-llm-gateway`: Add 5th read-only tool `run_duckdb_sql` (sharing `max_sql_retries=3` and 60% folding protection), incorporate active historical `DataObject`s into multi-turn 0-Token grounding, fix fallback/soft-warn rendering to display all non-empty leaf `DataObject`s of the current turn, wire PG `SessionStore` and `actor` ownership into API/CLI, and expose read-only `GET /api/v1/agent/sessions/{session_id}`.

## Impact

- **Dependencies & Build**: Adds `duckdb` and `pyarrow` to `pyproject.toml` and `uv.lock` (affects Docker `linux/amd64` image size and `mypy` type-checking config).
- **Database**: Adds Alembic revision `rev_0006` creating `agent_sessions`, `agent_turns`, and `agent_data_objects` in `src/datapilot/db/tables.py` (total 11 tables, SQLAlchemy 2.0 Core only).
- **Codebase**: Updates `src/datapilot/core/contracts.py`, `src/datapilot/data/` (new `parquet_store.py`, `duckdb_executor.py`, plus `guardrails/`, `adapters/base.py`, `executor.py`), `src/datapilot/memory/session_store.py`, `src/datapilot/agent/` (`tools.py`, `budget.py`, `grounding.py`, `runner.py`, `prompts.py`), `src/datapilot/api/` (`settings.py`, `deps.py`, `schemas.py`, `routes/agent.py`, `cli.py`, `scheduler.py`), `.env.example`, and unit/integration tests.
- **Compatibility**: Backward-compatible for existing single-turn API/CLI callers and `dev_tuning` 24-case evaluation suite (`broke == 0`).
