# structured-runtime-logging Specification

## Purpose

Provides DataPilot's unified `structlog`-based structured runtime logging subsystem with automatic context propagation, secret redaction, dual-file daily/size-capped gzip log rotation, core request/Agent/LLM/SQL/patrol instrumentation, and the `datapilot logs` CLI timeline inspector.

## Requirements

### Requirement: Unified structlog runtime pipeline and environment configuration
The system SHALL configure a `structlog` logging pipeline in `src/datapilot/observability/` via `ApiSettings` (`DATAPILOT_LOG_LEVEL`, `DATAPILOT_LOG_DIR`, `DATAPILOT_LOG_FORMAT`, `DATAPILOT_LOG_MAX_BYTES`, `DATAPILOT_LOG_RETENTION_DAYS`). It SHALL unify stdlib and Uvicorn logs without duplicating `uvicorn.access`, render colored console lines in `dev` and UTF-8 JSONL (`ensure_ascii=False`) in `prod` and files, and forbid DB or API imports inside `observability/`.

#### Scenario: Dev and prod console versus file formatting
- **WHEN** `configure_logging` runs with `log_format="auto"` under `env="dev"` and `env="prod"`
- **THEN** `dev` emits human-readable console output while writing UTF-8 JSONL to files, and `prod` emits UTF-8 JSONL to both stdout and files with unescaped Chinese characters

#### Scenario: Test environment and empty log directory disable file writes
- **WHEN** `ApiSettings` resolves with `env="test"` and `DATAPILOT_LOG_DIR` unset, or with `DATAPILOT_LOG_DIR=""` in any environment
- **THEN** file handlers SHALL NOT be created and logging SHALL emit to console stream only

#### Scenario: Architecture boundary blocks upward or DB imports in observability
- **WHEN** offline architecture boundary tests scan `src/datapilot/observability/`
- **THEN** any import of `fastapi`, `starlette`, `sqlalchemy`, `psycopg`, `datapilot.db`, `datapilot.api`, `datapilot.agent`, `datapilot.data`, `datapilot.semantic`, `datapilot.llm`, or `datapilot.memory` SHALL fail the test

### Requirement: Dual-file daily and size-capped gzip log rotation
When file logging is enabled, the system SHALL write `INFO+` records to `<log_dir>/app.jsonl` and `WARNING+` records to `<log_dir>/error.jsonl` (default `.datapilot_data/logs/`). Each handler SHALL lazily roll over at local midnight or before exceeding `max_bytes` (default 50 MB), gzip-compress archives to `<stem>.<YYYY-MM-DD>[.<seq>].jsonl.gz`, prune files older than `retention_days` (default 14), and fail open to stderr on `OSError`.

#### Scenario: Midnight date rollover compresses previous day archive
- **WHEN** an event is logged after the local calendar date changes from `2026-12-30` to `2026-12-31`
- **THEN** the previous `app.jsonl` is archived as `app.2026-12-30.jsonl.gz` and new events write to a fresh `app.jsonl`

#### Scenario: Size limit triggers indexed same-day rollover
- **WHEN** writing a new record would cause `app.jsonl` to exceed `max_bytes` on the same calendar day
- **THEN** the handler rolls and compresses the active file to `app.<YYYY-MM-DD>.1.jsonl.gz` (incrementing sequence on subsequent rollovers) and opens a fresh `app.jsonl`

#### Scenario: Retention pruning and fail-open disk error handling
- **WHEN** archived `.jsonl.gz` files exceed `retention_days` or a rollover encounters an `OSError`
- **THEN** expired archives are removed automatically, and any filesystem error falls back to stderr without interrupting the active request

### Requirement: Automatic secret redaction and bounded field truncation
The logging processor chain SHALL recursively redact sensitive keys (`password`, `secret`, `api_key`, `token`, `authorization`, `cookie`, `credential`, `encrypted_password`) and inline secret patterns (Bearer tokens, provider API key prefixes, URL credentials) to `***` across all fields including exceptions. It SHALL truncate `question` to 200 characters and `sql`/`rewritten_sql` to 1,000 characters, and SHALL NEVER log raw warehouse or DuckDB query result rows.

#### Scenario: Inline tokens and sensitive keys are redacted before output
- **WHEN** a log event or exception contains `api_key="sk-secret12345678901234567890"`, `Authorization: Bearer tok_abc`, or a DSN `postgresql://user:pass123@host/db`
- **THEN** the rendered console and JSONL output replaces every secret value with `***` while preserving non-secret structure

#### Scenario: Long question and SQL fields are bounded
- **WHEN** an event logs a `question` longer than 200 characters or a `sql` longer than 1,000 characters
- **THEN** the emitted JSONL record truncates them with a `...(truncated)` marker and retains full error context

### Requirement: End-to-end context propagation and core runtime instrumentation
The system SHALL propagate `request_id` and `path` via `structlog.contextvars` from `RequestIdMiddleware` (including SSE background tasks), bind `session_id`/`actor`/`mode` across Agent turns, and mint `cli_*`/`patrol_*` IDs for CLI and patrol runs. Core checkpoints SHALL emit timed events for HTTP (`http.request.done`, skipping `200` `/api/v1/health`), Agent turns/steps/grounding/judge/failures, LLM calls/retries/tokens, SQL/DuckDB execution, and background patrols.

#### Scenario: HTTP and SSE Agent turns share request_id and path across steps
- **WHEN** a client calls `POST /api/v1/agent/ask/stream` with `X-Request-ID: req_trace01`
- **THEN** `http.request.done`, `agent.turn.start`, `llm.call.done`, `sql.executed`, and `agent.turn.done` (or `agent.turn.failed` on error) all include `request_id="req_trace01"` and `path="/api/v1/agent/ask/stream"`

#### Scenario: Failed Agent turn and LLM retry emit actionable diagnostics
- **WHEN** an upstream LLM call retries on HTTP 429 and later fails mid-turn
- **THEN** `llm.call.retry` (`WARNING`), `llm.call.failed` (`ERROR`), and `agent.turn.failed` (`ERROR` with `step`, `duration_ms`, and redacted exception) are written to both `app.jsonl` and `error.jsonl`

#### Scenario: CLI JSON mode keeps stdout unpolluted
- **WHEN** a user runs `uv run datapilot ask "..." --json`
- **THEN** console logs route to `stderr` while structured file logs still record the `cli_*` run, keeping `stdout` valid JSON

### Requirement: CLI log timeline inspector (`datapilot logs`)
The CLI SHALL expose `datapilot logs` reading live `.jsonl` and archived `.jsonl.gz` files from the configured log directory via streaming line iteration. It SHALL support filtering by `--request-id`, `--session-id`, `--errors`, `--level`, `--event`, `--min-ms`, `--days` (default `7`), `--limit` (default `100`), `--log-dir`, and `--json`, rendering chronological human-readable timelines with unescaped multiline tracebacks by default.

#### Scenario: Inspecting a request across live and gzipped log files
- **WHEN** an operator runs `datapilot logs --request-id req_trace01` against a directory containing both `app.jsonl` and `app.2026-12-30.jsonl.gz`
- **THEN** the command streams matching records from both files in chronological order and prints readable timestamps, levels, events, key fields, and indented tracebacks

#### Scenario: Scanning recent errors and slow operations
- **WHEN** an operator runs `datapilot logs --errors --limit 20` or `datapilot logs --min-ms 10000`
- **THEN** `--errors` scans `error*.jsonl*` for the latest 20 `WARNING+` entries and `--min-ms 10000` returns only entries with numeric `duration_ms >= 10000`
