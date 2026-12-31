# Proposal

## Why

DataPilot currently has no unified runtime logging pipeline (`src/datapilot/observability/__init__.py` is a 1-line placeholder and `pyproject.toml` declares no structured logging library). Scattered stdlib `logger` calls only print to stdout, `INFO` logs are dropped under default Uvicorn logging, and `X-Request-ID` is not propagated across modules—leaving failed agent turns, slow SQL/LLM calls, guardrail rejections, and background patrols invisible when diagnosing issues.

## What Changes

- Introduce a `structlog`-based structured runtime logging subsystem under `src/datapilot/observability/` with automatic `contextvars` propagation (`request_id`, `path`, `session_id`, `actor`, `mode`), secret redaction, text truncation, and unified stdlib/Uvicorn log capture.
- Add configurable dual-file JSONL log rotation under `.datapilot_data/logs/` (`app.jsonl` for `INFO+`, `error.jsonl` for `WARNING+`) using daily midnight + 50 MB dual-trigger rollover, automatic `.gz` compression, and 14-day retention (`dev` and `prod` enabled by default; `test` disabled by default; empty `DATAPILOT_LOG_DIR` switches to stdout-only).
- Instrument key runtime checkpoints with timing and structured metadata: HTTP request access & error logging (`RequestIdMiddleware` replacing duplicate `uvicorn.access`), Agent turn lifecycle & per-step execution, LLM chat calls/retries/token usage, warehouse SQL guardrail/execution & DuckDB sandbox execution, CLI `ask` runs, and background patrol cycles—never logging raw query result rows or secrets.
- Add a lightweight CLI log inspector subcommand (`uv run datapilot logs`) supporting `--request-id`, `--session-id`, `--errors`, `--min-ms`, `--days`, and `--limit` across live `.jsonl` and archived `.jsonl.gz` files, rendering readable timelines and formatted tracebacks on Windows and Linux.
- Add `observability/` import boundary enforcement in `tests/unit/test_architecture_boundaries.py` so `observability/` remains free of `fastapi`, `sqlalchemy`, `datapilot.db`, and `datapilot.api` dependencies.

## Capabilities

### New Capabilities
- `structured-runtime-logging`: Unified `structlog` runtime logging pipeline with context propagation, secret redaction, dual-file daily/size-capped gzip log rotation, core request/Agent/LLM/SQL/patrol instrumentation, and `datapilot logs` CLI timeline inspection.

### Modified Capabilities
<!-- None: existing API response envelopes, Agent orchestration semantics, and guardrail behavior remain unchanged. -->

## Impact

- **Dependencies**: Add pure-Python `structlog` to `pyproject.toml` and `uv.lock`.
- **Configuration**: Add `DATAPILOT_LOG_LEVEL`, `DATAPILOT_LOG_DIR`, `DATAPILOT_LOG_FORMAT`, `DATAPILOT_LOG_MAX_BYTES`, and `DATAPILOT_LOG_RETENTION_DAYS` to `src/datapilot/api/settings.py` and `.env.example`.
- **Backend Modules**: Implement `src/datapilot/observability/` (`logging.py`, `rotation.py`, `redaction.py`, `query.py`); wire initialization and structured events into `api/app.py`, `api/__main__.py`, `api/responses.py`, `api/deps.py`, `api/routes/agent.py`, `api/scheduler.py`, `api/cli.py`, `agent/runner.py`, `agent/judge.py`, `agent/budget.py`, `llm/chat.py`, `data/executor.py`, `data/duckdb_executor.py`, and `data/parquet_store.py`.
- **Tests & CI**: Add unit tests for logging setup, context propagation, redaction/truncation, dual-trigger gzip rotation, CLI log inspection, and `observability/` architecture import boundaries; zero database schema migrations or frontend changes.
