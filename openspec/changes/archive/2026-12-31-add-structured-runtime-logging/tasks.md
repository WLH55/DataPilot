# Tasks

## 1. Dependency, Settings, and Architecture Boundaries

- [x] 1.1 Add `structlog` to `pyproject.toml`, refresh `uv.lock` via `uv lock` / `uv sync`, and verify `uv run python -c "import structlog; print(structlog.__version__)"` succeeds
- [x] 1.2 Add logging configuration fields (`log_level`, `log_dir`, `log_format`, `log_max_bytes`, `log_retention_days` plus `resolve_log_dir()`) to `src/datapilot/api/settings.py` and document them in `.env.example`; add unit tests verifying `dev`/`prod` default `.datapilot_data/logs`, `test` default disabled, and `DATAPILOT_LOG_DIR=""` disablement
- [x] 1.3 Add `OBSERVABILITY_FORBIDDEN_IMPORTS` checks (and a negative self-test) to `tests/unit/test_architecture_boundaries.py` blocking `fastapi`, `starlette`, `sqlalchemy`, `psycopg`, `datapilot.db`, `datapilot.api`, `datapilot.agent`, `datapilot.data`, `datapilot.semantic`, `datapilot.llm`, and `datapilot.memory` imports inside `src/datapilot/observability/`, and verify `uv run pytest tests/unit/test_architecture_boundaries.py` passes

## 2. Core Observability Pipeline (`src/datapilot/observability/`)

- [x] 2.1 Implement `src/datapilot/observability/redaction.py` (recursive sensitive-key redaction, inline Bearer/API-key/DSN regex scrubbing, and bounded truncation for `question`=200, `sql`/`rewritten_sql`=1,000, generic strings=2,000, `exception`=16,000) and verify unit tests cover nested dicts, inline tokens, DSN passwords, tracebacks, and truncation markers
- [x] 2.2 Implement `src/datapilot/observability/rotation.py` (`DailySizeRotatingFileHandler` supporting lazy midnight rollover, `max_bytes` same-day indexed rollover `<stem>.<YYYY-MM-DD>[.<seq>].jsonl.gz`, `.gz` compression, `retention_days` pruning, and fail-open stderr fallback on `OSError`) and verify unit tests pass for midnight rollover, size rollover, pruning, and `OSError` resilience
- [x] 2.3 Implement `src/datapilot/observability/logging.py` and `src/datapilot/observability/__init__.py` (`LoggingConfig`, idempotent `configure_logging`, `reset_logging`, `get_logger`, `bind_log_context`, `bound_log_context`, `clear_log_context`, UTF-8 `ensure_ascii=False` JSONL, `dev` colored console vs `prod` JSONL, dual `app.jsonl`/`error.jsonl` handlers, and stdlib/Uvicorn capture silencing `uvicorn.access`), and verify unit tests pass for formatting, dual-file level routing, idempotency, and contextvars isolation across async tasks

## 3. Core Runtime Context Propagation & Instrumentation

- [x] 3.1 Wire `configure_logging` into `src/datapilot/api/app.py` (with `app.startup`/`app.shutdown`) and `src/datapilot/api/__main__.py` (`log_config=None`), bind `request_id`/`method`/`path` and emit timed `http.request.done` (skipping `200` `/api/v1/health`) in `src/datapilot/api/responses.py`, bind `actor` and log `api.unhandled_exception` in `src/datapilot/api/deps.py`, and verify API middleware tests confirm `request_id`/`path`/`duration_ms` in emitted records
- [x] 3.2 Instrument `src/datapilot/agent/runner.py`, `src/datapilot/agent/judge.py`, `src/datapilot/agent/budget.py`, and `src/datapilot/api/routes/agent.py` with `bound_log_context(session_id, actor, mode)` and timed events (`agent.turn.start`, `agent.step.done`, `agent.grounding.done`, `agent.judge.done`, `agent.turn.done`, `agent.turn.failed`, `judge.length_retry`, `judge.degraded`, `budget.l2_compression_skipped`), and verify unit tests confirm shared `request_id`/`session_id`/`path` across SSE turns and failed-turn diagnostics in `error.jsonl`
- [x] 3.3 Instrument `src/datapilot/llm/chat.py` (passing `role` from `ModelRouter`: `llm.call.retry`, `llm.call.done`, `llm.call.failed`), `src/datapilot/data/executor.py` (`sql.guardrail.blocked`, `sql.cost.blocked`, `sql.executed`, `sql.execution.failed`), `src/datapilot/data/duckdb_executor.py` (`duckdb.blocked`, `duckdb.executed`, `duckdb.failed`), `src/datapilot/data/parquet_store.py`, and `src/datapilot/api/scheduler.py` (`patrol_*` request ID + `patrol.cycle.done`), and verify unit tests confirm timing/tokens/errors are logged without raw result rows or secrets

## 4. CLI Integration & Log Timeline Inspector (`datapilot logs`)

- [x] 4.1 Implement streaming log reader & timeline renderer in `src/datapilot/observability/query.py` supporting live `.jsonl` and archived `.jsonl.gz` files, `--request-id`, `--session-id`, `--errors`, `--level`, `--event`, `--min-ms`, `--days`, `--limit`, and `--json`, and verify unit tests cover cross-archive chronological ordering, multiline traceback rendering, and bounded-memory streaming filters
- [x] 4.2 Wire `datapilot logs` subcommand and `cli_*` logging setup (routing console logs to `stderr` so `datapilot ask --json` stdout stays clean) in `src/datapilot/api/cli.py`, and verify CLI unit tests pass for both `datapilot ask --json` and `datapilot logs` flags

## 5. End-to-End Verification

- [x] 5.1 Run full local quality gate (`uv run python scripts/verify.py`) and confirm `ruff check`, `ruff format --check`, `mypy`, and offline `pytest` all pass with zero warnings or regressions
