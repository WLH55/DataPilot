# Design

## Context

DataPilot currently lacks a unified runtime logging layer: `src/datapilot/observability/__init__.py` is a 1-line placeholder, `pyproject.toml` has no structured logging library, and ~10 scattered stdlib `logging.getLogger(__name__)` calls only emit to stdout (with `INFO` dropped under default Uvicorn root configuration). `RequestIdMiddleware` (`src/datapilot/api/responses.py`) already issues `X-Request-ID` (`req_*`), and PostgreSQL (`agent_turns`, `agent_data_objects`) stores completed turn artifacts, but crashes, SSE disconnects, LLM retries, SQL guardrail rejections, slow warehouse queries, and background patrols leave no unified searchable trail.

See `proposal.md` for scope and `specs/structured-runtime-logging/spec.md` for normative requirements.

## Goals / Non-Goals

**Goals:**
- Provide a single, zero-boilerplate `structlog` runtime logging pipeline in `src/datapilot/observability/` that unifies application logs, stdlib loggers, and Uvicorn output.
- Propagate `request_id`, `path`, `session_id`, `actor`, and `mode` automatically across async tasks (including SSE background `_run_turn` tasks) via `contextvars`.
- Persist UTF-8 JSONL logs under `.datapilot_data/logs/` in both `dev` and `prod` via dual files (`app.jsonl` for `INFO+`, `error.jsonl` for `WARNING+`) with daily midnight + 50 MB dual-trigger rollover, `.gz` compression, and 14-day retention (`test` disables file output by default; `DATAPILOT_LOG_DIR=""` disables file output explicitly).
- Enforce unconditional secret redaction and bounded field truncation (`question` 200 chars, `sql` 1,000 chars) while never logging raw query result rows.
- Instrument key runtime checkpoints (HTTP, Agent turns/steps/grounding/judge, LLM calls/retries/tokens, SQL guardrails/warehouse/DuckDB, CLI `ask`, background patrol) with `duration_ms`.
- Ship a streaming CLI log inspector (`uv run datapilot logs`) working identically on Windows PowerShell and Linux across `.jsonl` and `.jsonl.gz` archives.

**Non-Goals:**
- No new PostgreSQL trace/audit tables or Alembic migrations in this change (deferred until compliance audit or multi-replica trace querying is needed).
- No OpenTelemetry SDK, Langfuse, Jaeger, or Prometheus deployment in this change.
- No frontend Web UI log viewer page (avoids single-node disk coupling and API exposure surface).
- No full LLM prompt/completion body logging at `INFO` level.

## Decisions

### 1. `structlog` + `ProcessorFormatter` unifying stdlib and Uvicorn
- **Choice**: Add pure-Python `structlog` to `pyproject.toml`, configure `structlog.configure(...)` to hand off to `structlog.stdlib.ProcessorFormatter` attached to Python's root logger.
- **Rationale**: Gives clean keyword-argument structured logging (`logger.info("sql.executed", duration_ms=1820)`), native `structlog.contextvars` propagation across `asyncio.create_task`, composable processor pipelines (redaction + truncation), and captures third-party stdlib logs (`uvicorn`, `uvicorn.error`, `sqlalchemy`, `httpx`) into the exact same JSONL files.
- **Uvicorn dedup & startup wiring**:
  - Silence `uvicorn.access` (`handlers=[]`, `propagate=False`) so each HTTP call produces exactly one structured `http.request.done` event from `RequestIdMiddleware` (with `request_id`, `method`, `path`, `status_code`, `duration_ms`).
  - Route `uvicorn` and `uvicorn.error` to root (`handlers=[]`, `propagate=True`), and pass `log_config=None` in `src/datapilot/api/__main__.py` so Uvicorn does not reset configured handlers.
  - Clamp noisy HTTP client loggers (`httpx`, `httpcore`, `openai._base_client`) to `WARNING` unless `DATAPILOT_LOG_LEVEL=DEBUG`.
- **Alternatives considered**: Pure stdlib `logging` (rejected: requires ~150-200 lines of custom JSON/console formatters and clunky `extra={}` dict passing everywhere).

### 2. Dual-trigger file rotation (`DailySizeRotatingFileHandler`)
- **Choice**: Implement a compact custom `logging.FileHandler` subclass in `src/datapilot/observability/rotation.py` that checks rollover on every `emit()` under the handler lock:
  1. **Date trigger**: Current local calendar date > active file's tracked date -> compress active file to `<stem>.<YYYY-MM-DD>.jsonl.gz` (or next sequence if a same-day size archive already exists).
  2. **Size trigger**: Active file byte size + incoming encoded record > `max_bytes` (default `52_428_800` = 50 MB) -> compress active file to `<stem>.<YYYY-MM-DD>.<seq>.jsonl.gz` (`seq = 1, 2, ...`).
  3. **Retention pruning**: After rollover, delete `<stem>.<YYYY-MM-DD>[.<seq>].jsonl.gz` whose date is older than `today - timedelta(days=retention_days)` (default 14 days).
  4. **Fail-open resilience**: Wrap rollover/compression/write errors (`OSError`, including Windows file-lock `WinError 32`) to emit a brief warning to `sys.stderr` and never raise into callers.
- **Rationale**: Stdlib `TimedRotatingFileHandler` has no single-file size cap (an error loop could fill disk before midnight), while `RotatingFileHandler` has no calendar-day boundaries for retention/date querying. Combining both in ~110 lines gives predictable naming, bounded disk usage, and easy date-pruned reads for `datapilot logs`.
- **Alternatives considered**: `concurrent-log-handler` third-party dependency (rejected: extra native/locking complexity not needed for single-process dev and stdout-based multi-worker prod).

### 3. Log directory default & environment matrix
- **Choice**: Represent `ApiSettings.log_dir` as `str | None = None`:
  - `DATAPILOT_LOG_DIR` unset + `env in ("dev", "prod")` -> resolves to `.datapilot_data/logs` (already gitignored via `.datapilot_data/`).
  - `DATAPILOT_LOG_DIR` unset + `env == "test"` -> resolves to `None` (no file writes during pytest runs).
  - `DATAPILOT_LOG_DIR=""` (explicit empty string) -> disables file logging in any environment (standard container stdout-only mode).
  - `DATAPILOT_LOG_DIR="<custom>"` -> writes to `<custom>` even in `test` (makes rotation tests explicit and isolated via `tmp_path`).
- **Idempotent setup & teardown**: `configure_logging()` tracks and closes previously attached DataPilot handlers before installing new ones, and exports `reset_logging()` for clean test teardown on Windows (avoiding open file handles blocking `tmp_path` cleanup).

### 4. Redaction, truncation, and data safety pipeline
- **Choice**: Centralize a single `structlog` processor in `src/datapilot/observability/redaction.py`:
  - Recursively walks mappings/lists/tuples (bounded depth) replacing any sensitive key (`password`, `passwd`, `secret`, `api_key`, `apikey`, `token`, `authorization`, `cookie`, `credential`, `encrypted_password`) with `"***"`.
  - Runs compiled regex scrubbers on strings (including `event` and formatted `exception`) for `Bearer <tok>`, high-confidence provider key prefixes (`sk-...`, `AIza...`, `AQ....`, `ghp_/gho_/...`), URL `user:password@host`, and `password=<val>` / `api_key=<val>`.
  - Truncates `question` at 200 chars, `sql` / `rewritten_sql` at 1,000 chars, other non-traceback strings at 2,000 chars, and `exception` at 16,000 chars with `...(truncated)`.
  - Instrumentation points only emit counts/metadata (`row_count`, `is_truncated`, `lane`, `parent_obj_ids`), never raw rows or preview rows.

### 5. Context propagation & instrumentation map
- **Module boundary**: `src/datapilot/observability/` only imports stdlib, `structlog`, and `datapilot.core`/`datapilot.observability`. Enforced in `tests/unit/test_architecture_boundaries.py`.
- **Context lifecycle**:
  - `RequestIdMiddleware` (`api/responses.py`): `clear_log_context()` + `bind_log_context(request_id=..., method=..., path=...)` on entry; clears in `finally`. Because Python `asyncio.create_task` copies the active `ContextVar` context, SSE `_run_turn()` automatically inherits `request_id`, `method`, `path`, and `actor` without manual threading.
  - `require_actor` / `resolve_agent_actor` (`api/deps.py`): binds `actor`.
  - `AgentRunner.run` (`agent/runner.py`): wraps turn in `bound_log_context(session_id=..., actor=..., mode=...)` (updating `session_id` as soon as a fresh session ID is minted).
  - `api/cli.py` (`ask`): configures logging with console routed to `sys.stderr` (protecting `--json` stdout) and binds `request_id=f"cli_{uuid4().hex[:12]}"`, `path="cli:ask"`, `actor=...`.
  - `api/scheduler.py` (`run_patrol_cycle_once`): wraps tick in `bound_log_context(request_id=f"patrol_{uuid4().hex[:12]}", path="scheduler:patrol")`.
- **Key events**:
  - HTTP: `http.request.done` (skip `200` `/api/v1/health`), `api.unhandled_exception`.
  - Agent: `agent.turn.start`, `agent.step.done`, `agent.grounding.done`, `agent.judge.done`, `agent.turn.done`, `agent.turn.failed`, `judge.length_retry`, `judge.degraded`, `budget.l2_compression_skipped`.
  - LLM (`llm/chat.py`, passing `role` from `ModelRouter`): `llm.call.retry`, `llm.call.done`, `llm.call.failed`.
  - Data (`data/executor.py`, `data/duckdb_executor.py`, `data/parquet_store.py`): `sql.guardrail.blocked`, `sql.cost.blocked`, `sql.executed`, `sql.execution.failed`, `duckdb.blocked`, `duckdb.executed`, `duckdb.failed`, `parquet.cleanup_failed`.
  - Lifecycle & Patrol (`api/app.py`, `api/scheduler.py`): `app.startup`, `app.shutdown`, `patrol.cycle.done`, `patrol.step.failed`.

### 6. Streaming CLI inspector (`uv run datapilot logs`)
- **Choice**: Implement `src/datapilot/observability/query.py` and expose `datapilot logs` in `src/datapilot/api/cli.py`:
  - Uses `error*.jsonl*` when `--errors` is set without `--request-id`/`--session-id`; otherwise uses `app*.jsonl*`.
  - Sorts candidate files chronologically (archived dates/sequences oldest -> newest, active `.jsonl` last), skips archives older than `--days` (default 7; `0` = all).
  - Streams lines via `open()` / `gzip.open()` with zero whole-file loading; keeps bounded memory with `collections.deque(maxlen=limit)` for tail queries (`--errors`, unfiltered), or chronological match collection for targeted `--request-id` / `--session-id` timelines (capped at `--limit`).
  - Renders `HH:MM:SS.mmm [LEVEL] event key=val ...` plus indented unescaped multiline `exception` blocks; `--json` outputs raw matching JSON lines for piping.

## Risks / Trade-offs

- **[Risk] Windows file-lock conflict (`WinError 32`) when running multi-worker Uvicorn with file logging** -> Mitigation: Document that multi-worker production deployments should set `DATAPILOT_LOG_DIR=""` (stdout collection) and wrap rollover/write errors in `DailySizeRotatingFileHandler` to fail open to stderr rather than crashing requests.
- **[Risk] Duplicate log handlers when `create_app()` is invoked repeatedly in tests or ASGI factories** -> Mitigation: Tag DataPilot-installed root handlers and close/replace them idempotently inside `configure_logging()`; keep file logging disabled by default in `env="test"`.
- **[Risk] `uvicorn` CLI overwriting root logging configuration after import** -> Mitigation: Configure logging in `create_app` AND pass `log_config=None` in `src/datapilot/api/__main__.py` (plus document `--no-access-log` or `python -m datapilot.api` for local dev).
- **[Risk] Accidental secret leakage via new exception messages or arbitrary kwargs** -> Mitigation: Apply centralized redaction processor across all event values and formatted `exception` strings, backed by dedicated unit tests covering Bearer tokens, API keys, passwords, and DSNs.
