# Design: Step 2 — PG 17 Persistence, Generic Semantic Layer, LLM Gateway, Memory & Skills

## Context

DataPilot already enforces strict module boundaries (`tests/unit/test_architecture_boundaries.py`):
- `core/` has zero external framework imports;
- `agent/` forbids importing `datapilot.db`, `psycopg`, `sqlalchemy`, `pymysql`, or `fastapi`;
- Global forbidden imports: `asyncpg`, `langchain`, `sqlalchemy.orm`.

Step 2 builds all remaining backend foundations beneath `agent/` and `api/`: `db/`, `observability/`, `llm/`, `semantic/` (including `SkillRegistry` and built-in `skills/`), and `memory/`.

## Goals / Non-Goals

### Goals
- Single PostgreSQL 17 instance (`pgvector/pgvector:pg17`) via `deploy/docker-compose.yml` covering application metadata, hybrid search (`halfvec` + `pg_trgm` + `value_anchors`), lineage, preferences, dynamic skills, and OTel/SQL audit logs.
- 100% SQLAlchemy 2.0 Core + `psycopg3` (`postgresql+psycopg://`), with Windows selector-loop safety handled cleanly.
- Zero hardcoded business formulas or `tianji_bi` rules anywhere in source code or built-in `skills/`.
- Smooth degradation when no `Embed` model is configured (`pg_trgm` + `value_anchors` + compact catalog directory for `<= 50` tables) while supporting full 3-way RRF hybrid retrieval when `Embed` is configured.
- Direct translation from `semantic` table/metric metadata to Step 1's `TableGuardrailSpec`, proven end-to-end against live PG 17 + MySQL + Doris.

### Non-Goals
- No LangGraph Agent loop (`agent/` is Step 3).
- No FastAPI HTTP/SSE routes or frontend (`api/` and `web/` are Step 4).
- No Docker Python code sandbox, IM bots, MCP server, or Governance Admin UI.
- No pre-seeded `tianji_bi` business metrics or eval dataset edits.

## Key Architectural Decisions

### 1. Single-Source SQLAlchemy Core Schema (`src/datapilot/db/tables.py`)
- Use opaque text UUID primary keys (`Text`) to stay immune to invalid-UUID cast exceptions and interoperate cleanly with external import IDs.
- Use unfixed-dimension `pgvector.sqlalchemy.HALFVEC()` on `semantic_embeddings.embedding` paired with an integer `dimensions` column so users can switch between 1024-, 1536-, 2048-, or 3072-dim embedding models without destructive migrations.
- Create `pg_trgm` GIN indexes (`gin_trgm_ops`) in Alembic migration `0001_initial_foundation.py` on searchable text columns (`semantic_tables`, `semantic_terms`, `semantic_metrics`, `value_anchors`).
- Keep `audit_traces` (1 row per request/turn) and `sql_audit_logs` (1 row per SQL guardrail/execution attempt, linked by `trace_id`) strictly separated so blocked SQL attempts and multi-SQL deep reports are fully auditable.
- On Windows, `psycopg3` async mode requires `asyncio.WindowsSelectorEventLoopPolicy`; `db/engine.py` exposes an explicit helper (`ensure_compatible_event_loop_policy()`) and supports both sync (for Alembic / simple scripts) and async engines cleanly.

### 2. Standard OpenTelemetry Interface with PG Default (`src/datapilot/observability/`)
- Program against `opentelemetry.trace` (`TracerProvider`, `SpanExporter`, `SimpleSpanProcessor` / `BatchSpanProcessor`).
- Provide a thin `PostgresSpanExporter` writing normalized span summaries to `AuditStore`, alongside direct structured recording methods for `AuditTraceRecord` and `SqlAuditRecord`.
- Bind `trace_id` and `session_id` via `structlog.contextvars`.

### 3. Unified Four-Role LLM Gateway (`src/datapilot/llm/`)
- `LlmSettings` reads `DATAPILOT_LLM_BASE_URL`, `DATAPILOT_LLM_API_KEY`, `DATAPILOT_LLM_MODEL` as defaults for `REASONING`, `FAST`, and `JUDGE`, with optional role-specific env overrides (`DATAPILOT_LLM_<ROLE>_*`).
- `EMBED` is intentionally **opt-in** (`DATAPILOT_LLM_EMBED_MODEL` must be explicitly configured) so a chat model name is never accidentally sent to `/embeddings`.
- `LlmRouter` wraps `AsyncOpenAI` via an injectable client factory (enabling deterministic offline unit tests), retries transient network/429/5xx errors via `tenacity` (`RetryableTransientError`), and hides internal HTTP calls behind double-underscore private methods per `AGENTS.md` Section 5.1.
- `TokenCounter` uses `tiktoken` (`encoding_for_model` with `cl100k_base` fallback) to compute exact context window utilization and trigger history folding above 60% while protecting core semantic/metric buckets.

### 4. Generic DDL Drafter, Per-Collection Hybrid Retrieval & Fail-Closed `check_answerable` (`src/datapilot/semantic/`)
- **DDL Drafter**: Queries Doris/MySQL via `WarehouseAdapter.execute_readonly()` (never bypassing adapter timeouts/read-only enforcement). Parses `SHOW CREATE TABLE` for Doris `UNIQUE/AGGREGATE/DUPLICATE KEY` and `PARTITION BY`, and MySQL `PRIMARY KEY`. Runs circuit-broken sampling (max 3 consecutive timeouts, `LIMIT 1000`, skips PII and high-cardinality columns) to populate `distinct_ratio`, strict 100%-sample `strptime` `date_format`, and top `value_anchors`.
- **Per-Collection Same-ID Hybrid Retrieval (NO heterogeneous RRF)**:
  - Never mixes heterogeneous asset IDs (`metric_id`, `table_id`, `value_anchor`) in a single RRF ranking. Instead, retrieves per asset bucket with explicit slot quotas:
    1. **Metrics bucket (`metric_id`)**: Vector (`collection='metric'`) + `pg_trgm` (`semantic_metrics`) -> same-ID RRF -> Top-K metrics.
    2. **Terms bucket (`term_id`)** & **Few-shot bucket (`fewshot_id`)**: Same-ID RRF (`pgvector` + `pg_trgm`) per collection -> Top-K per bucket.
    3. **Tables bucket (`table_id`)**: Projects all three signals onto the **same `table_id` space** — Vector (`collection IN ('table','column')` mapped to owning `table_id`), `pg_trgm` (`semantic_tables`/`semantic_columns` mapped to owning `table_id`), and `value_anchors` matches (mapped to owning `table_id` as high-confidence anchor boost) -> same-ID RRF over `table_id` -> Top-K tables.
    4. **Literal filter hints (`value_anchors` slot)**: Matched `(table_fqn, column_name, raw_value)` anchors are returned in their own dedicated `value_anchors` slot for exact `WHERE` clause grounding.
  - **Deterministic expansion**: Pulls `routes[]` tables for matched metrics, active `semantic_rules` matching final tables/metrics, and `semantic_events` overlapping optional query date window; translates tables + metrics to `TableGuardrailSpec`; attaches compact `catalog_directory` when `Embed` is off and table count `<= 50`.
- **`check_answerable`**: Extracts `required_entities` via lightweight LLM JSON extraction (or injectable deterministic extractor in unit tests), fails closed on extractor error, verifies each entity against semantic assets + `value_anchors` literal rescue, and returns exact `coverage`, `covered_entities`, and `missing_entities`.
- **Dual-Layer `SkillRegistry`**: Loads built-in templates from `skills/charts/` and `skills/analysis/` and overlays active PG `skills` rows by priority `user > department > enterprise > builtin`. Every skill (disk or PG) passes strict Pydantic validation forbidding JS functions (`function(`, `=>`, `<script`, `javascript:`, inline `on*=`) and Python execution syntax (`def `, `import `, `exec(`, `eval(`, `__import__`).

### 5. DataObject Lineage & Explicit-Confirmation Preferences (`src/datapilot/memory/`)
- `LineageManager`: Pure DAG traversal (`plan_invalidation`) marks modified `obj_id`s and all transitive descendants stale while preserving untouched upstream branches as reusable; enforces 24h TTL and cross-day calendar staleness; persists/reads `data_objects` in PG.
- `PreferenceManager`: Enforces `proposed -> active` explicit confirmation, `superseded` replacement on key collision within the same `(scope, owner_id)`, automatic 90-day dormancy on read, strict protection against enterprise metric/RLS overrides, and deterministic scoped active retrieval (`user + department`, bounded top-N) with priority `current_instruction > user > department`.

## Risks / Trade-offs

- **Windows `psycopg3` Async Loop**: Default Windows `ProactorEventLoop` fails with `psycopg` async. Mitigation: explicit `WindowsSelectorEventLoopPolicy` setup helper + `pytest` loop fixture + `psycopg` sync/async parity tests.
- **No-Embed Lexical Ceiling**: Without an embedding model, colloquial phrasing with zero lexical overlap can miss pure `pg_trgm`. Mitigation: `synonyms` indexing + `value_anchors` + compact `<= 50`-table catalog directory fallback when Embed is unconfigured, while recommending an Embed model in production.
- **Unindexed Unfixed-Dimension `halfvec`**: PG HNSW index requires fixed dimension on the column, whereas unfixed `halfvec` supports sequential cosine scan (sub-millisecond up to tens of thousands of semantic assets). Mitigation: sufficient for enterprise semantic catalogs (hundreds to low thousands of assets); HNSW expression index per dimension can be added later if catalog exceeds 10k rows.
