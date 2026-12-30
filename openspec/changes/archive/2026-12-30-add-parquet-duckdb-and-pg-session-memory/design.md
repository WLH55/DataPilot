# Design

## Context

See `proposal.md` for motivation and scope. Current verified codebase baseline (Spec A archived on `dev`):
- **Database**: `src/datapilot/db/tables.py` defines 8 SQLAlchemy 2.0 Core tables (`sqlalchemy.orm` banned), Alembic head is `rev_0005` (`rev_0005_semantic_proposals.py`).
- **Warehouse fetch**: `src/datapilot/data/adapters/base.py:fetch_rows()` caps `1 <= max_rows <= 1000` (default `500` in `SafeQueryExecutor.execute()` and `AgentRunner`) with a single `cursor.fetchmany(max_rows)` call and no truncation signal. Crucially, standard `pymysql.cursors.Cursor` buffers the full result set on the client during `cursor.execute()` unless bounded in SQL.
- **Guardrails & Translator**: `src/datapilot/data/guardrails/` is strictly engine-agnostic (`doris`/`mysql` branches banned). Gate 2.1 currently allows `SELECT NULL` / constant-only queries, and Gate 3 only triggers offline `ValueAnchorAsset` empty suggestions when `len(rows) == 0` (missing ungrouped `SELECT SUM(...)` returning 1 all-NULL row).
- **Agent & Memory**: `src/datapilot/memory/__init__.py` is a 1-line stub; `api/deps.py:build_agent_runner()` uses an ephemeral `InMemorySessionStore`. On Turn 2 resume, `runner.py` currently resets `GuardrailContext` to empty, `tools.py` resets `obj_1` numbering, `budget.py`/`runner.py` only protect `"run_warehouse_sql"`, `grounding.py` renders only `data_objects[-1]`, and `routes/agent.py` does not pass caller `actor`.
- **Dependencies & Boundaries**: `pyproject.toml` does not yet include `duckdb` or `pyarrow`; `tests/unit/test_architecture_boundaries.py` does not yet list `duckdb`/`pyarrow` in `AGENT_FORBIDDEN_IMPORTS`.

## Goals / Non-Goals

**Goals:**
- Materialize masked warehouse and DuckDB results into immutable Zstd Parquet files behind a pluggable `ParquetStore` protocol with deterministic TTL/day/watermark invalidation and zero path-traversal risk.
- Execute secondary analytical SQL in an ephemeral `:memory:` DuckDB physical sandbox (`run_duckdb_sql`) with 4 dedicated guardrails, 3-layer AST column lineage, and strict isolation inside `src/datapilot/data/`.
- Persist multi-turn sessions, lossless raw turns, and `DataObject` lineage in PostgreSQL (`rev_0006`, 3 SQLAlchemy 2.0 Core tables) via `src/datapilot/memory/`, enforcing `actor` ownership, `AccessScope` SHA-256 fingerprint binding, optimistic locking, live `GuardrailContext` rebuild, and Level-2 ~80% `Fast` rolling summarization.
- Keep `dev_tuning` 24-case live regression at `broke == 0` and verify dual-fact-table DuckDB + multi-turn Parquet reuse on live MySQL.

**Non-Goals:**
- Cross-domain `GuardrailContext` or cross-domain DuckDB joins (deferred; Spec B stays single-domain per session while supporting dual-fact-table and multi-datasource within one domain).
- Heavy 3-level dynamic warehouse empty-result SQL probes (pruned due to low ROI relative to existing `ValueAnchorAsset` + `watermark_date` and high SQL-generation risk).
- Mid-turn per-tool PG checkpointing (end-of-turn atomic save with optimistic lock is used; `reconcile_dangling_tool_calls()` remains intact for future Spec D `waiting_user` pauses).
- SSE streaming `on_event` callbacks (Spec C), bounded concurrent read-tool calls (Spec D), and MinIO object storage.

## Decisions

### 1. Warehouse Row Ceiling & Truncation Detection: Top-Level AST `LIMIT max_rows + 1` Clamping
- **Choice**: Raise configurable `max_rows` ceiling to `DATAPILOT_MAX_QUERY_ROWS` (default `10,000`, hard upper bound e.g. `100,000`). In `SafeQueryExecutor` / `SqlGuardrail` rewrite, clamp ONLY the top-level `exp.Select` / `exp.Union` `LIMIT` in AST:
  - If the query has a literal integer `LIMIT <= max_rows` (e.g. `LIMIT 20`): leave untouched -> `is_truncated = False` (preserves business Top-N intent).
  - If the query has no `LIMIT`, a non-integer `LIMIT`, or `LIMIT > max_rows`: set top-level `LIMIT (max_rows + 1)`.
  - After execution, if `len(raw_rows) > max_rows`, drop row `max_rows + 1` and set `is_truncated = True` (`status = "ok"`, zero `sql_failures` charge).
  - **EXPLAIN cost-check SQL separation (`cost_check_sql`)**: Capture `GuardrailDecision.cost_check_sql` after RLS/view rewriting and **before** synthetic `LIMIT max_rows + 1` clamping, and pass `cost_check_sql` to `adapter.check_cost()`. This prevents MySQL 8.2's `LIMIT` optimizer heuristic from inflating `table_scan` cost (e.g. 56k -> 449k) and flipping `access_type="ALL"` into a 4x slower `range` scan that bypasses Gate 2.5's >100k full-scan guard.
  - **Ungrouped pure-aggregate exemption**: Single `exp.Select` queries with top-level non-window, non-subquery aggregate functions and no `GROUP BY` can return at most 1 row, so synthetic `LIMIT max_rows + 1` is skipped in both `cost_check_sql` and `rewritten_sql` to avoid runtime MySQL 8.2 index-selection regressions.
- **Why over alternatives**:
  - Beats `pymysql.cursors.SSCursor` (avoids long-held server threads, unconsumed-packet connection errors, and extra driver branching).
  - Beats derived-table wrapping `SELECT * FROM (<sql>) AS _dp_lim LIMIT ...` (avoids MySQL `Duplicate column name` errors and unnecessary materialization).
  - Beats silent `fetchmany(max_rows)` (prevents truncated upstream objects from silently corrupting downstream DuckDB aggregations).

### 2. Lazy Preview Formatting & Memory-Conscious Parquet Pipeline
- **Choice**: Gate 3 masking operates on masked raw values written directly to Zstd Parquet via PyArrow (preserving `Decimal`, `date`, `datetime`, `int`, `float`, `str`, and empty-table column schemas). `display_rows` formatting runs ONLY on the top `preview_limit` rows (default `40`) instead of building 10,000+ formatted string dicts in RAM.
- **0-Token & Eval compatibility**: For objects with `<= 10,000` rows, `MaterializedDataObject` keeps preview rows plus either in-memory masked rows (when small / eval mode) or streaming column stats / on-demand Parquet read for `build_valid_number_pool()`, keeping peak memory bounded while preserving `evals/graders.py` EX grading untouched.

### 3. Local Zstd `ParquetStore` Protocol & Direct Invalidation (No `[STALE]` Soft State)
- **Choice**: Define `ParquetStore` protocol in `src/datapilot/data/parquet_store.py` with `LocalParquetStore` writing to `<DATAPILOT_PARQUET_DIR>/<session_id>/<obj_id>.parquet` using `.tmp` + atomic `os.replace()`. Validate `session_id` and `obj_id` against strict allowlist regexes (`^[A-Za-z0-9_-]{1,64}$` / `^obj_[1-9][0-9]*$`) and resolve paths inside `base_dir` (never opening arbitrary DB-stored paths).
- **Invalidation rule**: An object is invalidated and its file deleted immediately if ANY holds:
  1. `now_utc >= expires_at` (`DATAPILOT_PARQUET_TTL_HOURS`, default `24`);
  2. `created_at` date in `Asia/Shanghai` != today's date in `Asia/Shanghai`;
  3. Any `table_ref` in `referenced_tables` has a current `warehouse_table_states.watermark_date` != its recorded `watermark_snapshot[table_ref]`.
- **Cleanup triggers**: Lazy sweep on app startup and throttled on Parquet writes (covers CLI and default `scheduler interval=0`), plus optional hook in `BackgroundPatrolScheduler` and CLI cleanup command.
- **Why over alternatives**: Rejected `[STALE]` soft-warning state (prevents LLM from ignoring stale warnings and serving yesterday's numbers); rejected PG `BYTEA` (avoids PG WAL/storage bloat; `ParquetStore` protocol makes swapping to shared disk trivial later).

### 4. Ephemeral `:memory:` DuckDB Physical Sandbox & 4 Guardrails
- **Choice**: Implement `DuckDbExecutor` in `src/datapilot/data/duckdb_executor.py`, and add `"duckdb"` & `"pyarrow"` to `AGENT_FORBIDDEN_IMPORTS` in `tests/unit/test_architecture_boundaries.py`.
- **Exact execution sequence**:
  1. **Guardrail 1 (Read-only AST)**: Parse with `sqlglot.parse(sql, read="duckdb")`; allow single `Select`/`Union` (with CTEs); reject `Command`, DDL/DML, `COPY`, `ATTACH`, `DETACH`, `INSTALL`, `LOAD`, `SET`, `PRAGMA`, `CALL`, and file/network table functions (`read_parquet`, `read_csv`, `read_json`, `glob`, `httpfs`, `sqlite_scan`, etc.).
  2. **Guardrail 2 (`obj_id` Whitelist)**: Extract all non-CTE table identifiers; every referenced table MUST match an active, non-expired, non-invalidated, `AccessScope`-matching, `is_truncated=False` `DataObject` belonging to the current session.
  3. **Guardrail 4 (Cross-object Additivity)**: Map column references through AST to upstream `DataObjectMeta.columns`; hard-block `SUM`/`AVG` on `additivity == "non_additive"` columns and `SUM` on `additivity == "semi_additive"` columns (including weighted expressions like `SUM(roi_6 * cost)` to force exact numerator/denominator queries instead of rounding-error back-calculations).
  4. **Guardrail 3 (Physical Sandbox)**: Open fresh `duckdb.connect(":memory:")`; read ONLY whitelisted Parquets in Python via `pyarrow.parquet.read_table(safe_path)` and `conn.register(obj_id, arrow_table)`; THEN lock `SET enable_external_access = false`, `SET memory_limit = '<cfg>'` (default `512MB`), `SET threads = <cfg>` (default `2`), `SET max_temp_directory_size = '0B'`, `SET lock_configuration = true`. Execute SQL in a worker thread with a `threading.Timer` watchdog calling `conn.interrupt()` after `DATAPILOT_DUCKDB_TIMEOUT_SECONDS` (default `10s`), and close connection in `finally`. Apply `LIMIT max_rows + 1` truncation check to DuckDB output too.
  5. **3-Layer Column Lineage & Anti-Laundering**: (1) Pass-through / same-column agg inherits upstream `ColumnDisplayMeta` (`display_name`, `unit`, `additivity`, `is_masked`, `table_ref`, `column_name`, `has_value_anchors`, and `lane="green"` only if upstream was green); (2) output alias matching official `MetricAsset.code` in `GuardrailContext` borrows official `display_name`, `unit`, `metric_code`, and `additivity` for UX & downstream guardrails while staying `source_kind="derived"`, `lane="yellow"` (blocks alias-spoofing green-lane laundering); (3) new derived expressions force `source_kind="derived"`, `lane="yellow"`, infer `additivity` via AST (division/`AVG`/`COUNT(DISTINCT)` -> `non_additive`), and pick display name by `column_labels[key]` > Chinese SQL alias > raw key. Format preview `display_rows` using current `GuardrailContext.value_anchors_by_col` for inherited `(table_ref, column_name)`. Materialize output as next `obj_m.parquet` with `parent_obj_ids` and unioned ancestor `referenced_tables` + `watermark_snapshot`.
- **Why over alternatives**: Loading Arrow tables via `conn.register()` BEFORE `enable_external_access = false` avoids the DuckDB pitfall where lazy `CREATE TEMP VIEW ... read_parquet(...)` fails once external access is disabled, and eliminates SQL file-path injection. Watchdog `conn.interrupt()` is required because DuckDB Python has no `SET query_timeout`.

### 5. Lightweight Gate 2.1 Anti-`SELECT NULL` & Gate 3 Ungrouped Empty Detection
- **Choice**:
  - In Gate 2.1 (`SqlGuardrail`), after resolving scopes and outer `ColumnLineage`, reject queries where `not referenced_tables` OR every outer projection has empty `referenced_columns` and contains no `COUNT(*)`/`exp.Count` (blocks `SELECT NULL AS total_cost` and `SELECT 0 FROM ads_daily LIMIT 1`).
  - In Gate 3 (`ResultTranslator`), treat a query as empty for offline `ValueAnchorAsset` fuzzy suggestions when `len(rows) == 0` OR (no top-level `GROUP BY` and `len(rows) == 1` and every cell value is `None` or a `COUNT` returning `0`). Return `status = "ok"` without incrementing `sql_failures`.

### 6. PostgreSQL 3-Table `SessionStore` (`rev_0006`) & Multi-Turn Security
- **Schema (`src/datapilot/db/tables.py` + `rev_0006_agent_sessions_and_objects.py`, SQLAlchemy 2.0 Core)**:
```text
agent_sessions (PK: session_id)
  actor, domain_code, status, version (optimistic lock),
  access_scope_hash, visible_table_refs (JSONB),
  working_messages (JSONB), compression_summary (Text),
  created_at, updated_at
    |-- 1:N --> agent_turns (PK: id, FK: session_id ON DELETE CASCADE)
    |             turn_index, user_question, assistant_answer,
    |             grounding_severity, produced_obj_ids (JSONB),
    |             tool_trace (JSONB), token_usage (JSONB), created_at
    `-- 1:N --> agent_data_objects (PK: (session_id, obj_id), FK: session_id ON DELETE CASCADE)
                  turn_index, source_kind, domain_code, datasource_code,
                  sql, columns_meta (JSONB), row_count, is_truncated,
                  lane, yellow_reasons (JSONB), parquet_uri,
                  parent_obj_ids (JSONB), referenced_tables (JSONB),
                  watermark_snapshot (JSONB), access_scope_hash,
                  expires_at (indexed), invalidated_at, created_at
```
- **Repository (`src/datapilot/memory/session_store.py`)**: Implements `SessionStore` (`load`, `save`, plus `get_session_detail`, `mark_objects_invalidated`, `list_expired_objects`). `save()` executes inside one transaction: updates `agent_sessions` with `WHERE session_id = :sid AND version = :expected_version` (raising `ConflictError` -> HTTP `409` on 0 affected rows), inserts the new `agent_turns` row, and upserts new/invalidated `agent_data_objects` rows.
- **Security & State Hygiene**:
  - `compute_access_scope_hash(scope)` hashes canonical sorted JSON of `(allowed_table_refs, can_view_masked, can_view_confidential, rls_filters, rls_bypass)` with SHA-256.
  - API actor helper `resolve_agent_actor(x_actor)` decodes/validates `X-Actor` (defaulting to `"default"` if omitted for backward compatibility with single-turn callers) and ALWAYS rejects loading/reading another actor's `session_id` (`403`/`404`).
  - Turn resume rebuilds `GuardrailContext` live from `(domain_code, visible_table_refs)` against current active release + live `warehouse_table_states` + current `AccessScope`, resets `state.status = "active"`, starts `obj_id` at `max_existing_seq + 1`, cleans failed 0-Token retry draft & synthetic correction prompt upon successful retry, and **lazily loads** active valid historical `DataObject` Parquets (zero disk reads on fresh-SQL turns whose numbers already ground against current-turn objects; on-demand load + top-40 `display_rows` formatting only for pure follow-up turns or unmatched-number checks).

### 7. Level-2 ~80% `Fast` Rolling Context Summarization & Leaf-Table Grounding Fallback
- **Level-2 compression (`src/datapilot/agent/budget.py` + `runner.py`)**:
  - Runs only if estimated prompt tokens remain `>= 80%` effective context limit after Level-1 ~60% folding (and both `"run_warehouse_sql"` & `"run_duckdb_sql"` latest summaries are protected in Level-1).
  - Slicing boundary: keep `[0] system` (which includes a deterministic active `DataObject` manifest injected by code from session metadata) + tail 2 complete user turns (preserving every `assistant(tool_calls)`/`role="tool"` pair intact). Summarize only completed middle turns + prior `compression_summary` via `ModelRouter.complete("fast", temperature=0.0, max_tokens=1500)` using the fixed 5-section no-fabrication template (`用户核心目标与偏好` / `已确认业务口径与表/字段` / `已产出数据对象引用` / `已验证结论与踩过的坑` / `待续事项`, `<= 800` chars). On `fast` error/timeout, log warning and skip compression (fail-open).
- **Leaf-table grounding fallback (`src/datapilot/agent/grounding.py`)**:
  - Helper `_select_display_objects(turn_objects)`: filter out objects with `row_count == 0` and objects whose `obj_id` appears in another current-turn object's `parent_obj_ids`; render all remaining leaf tables (with `【结果 i：obj_id】` headings when `len > 1`).

## Module Layout

- `src/datapilot/core/contracts.py`: Extend `DataObjectMeta` (`source_kind`, `is_truncated`, `datasource_code`, `watermark_snapshot`, `access_scope_hash`, `created_at`, `expires_at`, `invalidated_at`), `SessionState` (`actor`, `domain_code`, `version`, `access_scope_hash`, `visible_table_refs`, `compression_summary`, `turn_count`, `pending_turn`), and `SessionTurnRecord` / `SessionDetail`.
- `src/datapilot/data/parquet_store.py`: `ParquetStore` protocol + `LocalParquetStore` + invalidation/TTL sweep helpers.
- `src/datapilot/data/duckdb_executor.py`: `DuckDbExecutor`, 4 guardrails, 3-layer lineage resolver, physical sandbox + `conn.interrupt()` watchdog.
- `src/datapilot/data/guardrails/`: Anti-`SELECT NULL` in `sql_guardrail.py`, top-level `LIMIT max_rows+1` AST helper, ungrouped empty-result recognition & lazy preview formatting in `translator.py`.
- `src/datapilot/data/adapters/base.py` & `executor.py`: Raise `max_rows` ceiling, return `is_truncated` via `max_rows + 1` probe.
- `src/datapilot/db/tables.py` & `src/datapilot/db/migrations/versions/rev_0006_agent_sessions_and_objects.py`: 3 new SQLAlchemy Core tables + migration.
- `src/datapilot/memory/session_store.py`: `PgSessionStore` + `compute_access_scope_hash` + `ConflictError` optimistic lock.
- `src/datapilot/agent/`: `tools.py` (`run_duckdb_sql` + Parquet materialization + monotonic `obj_id`), `budget.py` (`run_duckdb_sql` protection + Level-2 ~80% `Fast` compression), `grounding.py` (multi-turn active object pool + leaf-table fallback), `runner.py` (turn resume, live `GuardrailContext` rebuild, retry draft cleanup, end-of-turn PG persistence).
- `src/datapilot/api/`: `settings.py` (6 new env vars), `deps.py` (`LocalParquetStore`, `DuckDbExecutor`, `PgSessionStore`, `resolve_agent_actor`), `schemas.py` (`AgentSessionDetailResponse`), `routes/agent.py` (wire PG session + `GET /api/v1/agent/sessions/{session_id}`), `cli.py` (PG session resume + `parquet-cleanup` subcommand), `scheduler.py` (optional Parquet TTL sweep).

## Risks / Trade-offs

- **[Risk] `duckdb` + `pyarrow` increase Docker image size (~150–250MB) and `pyarrow` lacks complete mypy stubs** -> **Mitigation**: Keep versions pinned in `uv.lock`, configure minimal scoped `[[tool.mypy.overrides]]` for `pyarrow.*` only if needed, and verify `uv lock --check` + `mypy` + `scripts/verify.py`.
- **[Risk] Arrow/Parquet type fidelity for `Decimal`, `date`, `datetime`, and 0-row tables** -> **Mitigation**: Normalize schema explicitly when writing Parquet (including preserving declared column names on 0-row tables) and add dedicated round-trip unit tests for `Decimal`/`date`/`None`/0-row types.
- **[Risk] Multi-worker Parquet access in future multi-node deployments** -> **Mitigation**: Abstract `ParquetStore` behind a minimal protocol now; single-node or NFS/PVC shared volume works out of the box via `DATAPILOT_PARQUET_DIR` without introducing MinIO.
- **[Risk] Concurrent writes to the same `session_id` from two browser tabs** -> **Mitigation**: Enforce `version` optimistic lock in `PgSessionStore.save()` and return HTTP `409 Conflict` on mismatch.
- **[Trade-off / Spec C Follow-up] Dynamic active `DataObject` manifest inside `messages[0]`** -> Keeping the small manifest in `messages[0]` is simple in Spec B, but mutating `messages[0]` across turns slightly reduces system-prompt prefix cache hits; once Spec C adds larger Skills prompt blocks, move the dynamic active-object manifest into a trailing per-turn user note to keep `messages[0]` 100% static for Prompt Cache reuse.

## Migration Plan

1. Add `duckdb` and `pyarrow` to `pyproject.toml` and regenerate `uv.lock` (`uv lock`).
2. Add new env defaults to `.env.example` and `ApiSettings`:
   - `DATAPILOT_MAX_QUERY_ROWS=10000`
   - `DATAPILOT_PARQUET_DIR=.datapilot_data/parquet`
   - `DATAPILOT_PARQUET_TTL_HOURS=24`
   - `DATAPILOT_DUCKDB_MEMORY_LIMIT=512MB`
   - `DATAPILOT_DUCKDB_THREADS=2`
   - `DATAPILOT_DUCKDB_TIMEOUT_SECONDS=10`
3. Add `.datapilot_data/` to `.gitignore`.
4. Run `uv run alembic upgrade head` to apply `rev_0006` (reversible via `alembic downgrade 0005` dropping `agent_data_objects`, `agent_turns`, and `agent_sessions` cleanly with zero impact on semantic tables).
