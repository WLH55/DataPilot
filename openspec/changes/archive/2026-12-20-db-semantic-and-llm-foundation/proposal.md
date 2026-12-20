# Proposal: Step 2 — PG 17 Persistence, Generic Semantic Layer, LLM Gateway, Memory & Skills

## Why

Step 1 (`data-execution-and-guardrails`) delivered the Layer 2 execution hand-and-shield (`src/datapilot/data/`: five-layer SQL AST guardrails, read-only Doris/MySQL adapters, immutable Zstd Parquet, stateless `:memory:` DuckDB, and 0-Token number grounding). Before building the Layer 3 LangGraph Agent loop, DataPilot needs its persistent application database, observability/audit ledger, four-role OpenAI-compatible LLM gateway, generic metadata/semantic retrieval foundation, lineage/preference memory, and dual-layer pure-data Skill registry.

## What Changes

1. **PostgreSQL 17 Infrastructure, Persistence & OpenTelemetry Observability (`deploy/`, `src/datapilot/db/`, `src/datapilot/observability/`)**:
   - Add `deploy/docker-compose.yml` + `deploy/.env.example` running single-instance `pgvector/pgvector:pg17` (extensions `vector` and `pg_trgm`, port `15432` by default to avoid local conflicts).
   - Implement `src/datapilot/db/` strictly with **SQLAlchemy 2.0 Core + `psycopg3`** (zero ORM, zero `asyncpg`), Alembic initial migration covering all 15 foundation tables (datasources with encrypted credentials, semantic catalog/metrics/rules/events/anchors/fewshots/embeddings, `data_objects`, `user_preferences`, `skills`, `audit_traces`, `sql_audit_logs`), and encrypted `DatasourceRepository`.
   - Implement `src/datapilot/observability/` on standard OpenTelemetry (`opentelemetry-api/sdk`) + `PostgresSpanExporter` + `AuditStore` + `structlog` (zero ClickHouse/Redis).

2. **Four-Role OpenAI-Compatible LLM Gateway & True Token Budget (`src/datapilot/llm/`)**:
   - Implement `LlmSettings` (single default `base_url`/`api_key`/`model` fallback + per-role overrides for `Reasoning`, `Fast`, `Embed`, `Judge`, with explicit `is_embed_configured` guard), `LlmRouter` over `AsyncOpenAI` + `tenacity` transient retries, and `TokenCounter` over real `tiktoken` + context budget status checks.

3. **Generic Semantic Layer, DDL Lightweight Drafter, Hybrid Retrieval & Dual-Layer Skills (`src/datapilot/semantic/`, `skills/`)**:
   - Implement frozen Pydantic v2 contracts and `TableCatalogEntry.to_guardrail_spec()` bridging directly to Layer 2's `TableGuardrailSpec`.
   - Implement `SemanticDrafter` reading Doris `SHOW CREATE TABLE` (`UNIQUE/AGGREGATE/DUPLICATE KEY`, partitions) and MySQL primary keys plus circuit-broken bounded value sampling into PG `draft` tables and `value_anchors` — **zero hardcoded business metrics or `tianji_bi` formulas**.
   - Implement `SemanticStore` (PG upsert preserving certified assets, generic YAML/JSON bundle import/export, schema-fingerprint drift detection), `SemanticRetriever` (per-collection same-ID RRF hybrid retrieval: `pgvector` `halfvec` + `pg_trgm` + `value_anchors` projected onto `table_id` + dedicated literal-filter `value_anchors` slot + graceful no-Embed catalog directory fallback for `<= 50` tables, and Fail-Closed `check_answerable` pre-check).
   - Implement `SkillRegistry` with strict priority `user (PG) > department (PG) > enterprise (PG) > builtin (skills/)`, strict anti-script/anti-XSS Pydantic validation, and generic built-in chart/analysis templates under `skills/charts/` and `skills/analysis/`.

4. **DataObject Lineage & Explicit-Confirmation Preference Memory (`src/datapilot/memory/`)**:
   - Implement `LineageManager` for DAG-based partial invalidation/reuse planning, 24h TTL expiration, and cross-day staleness detection with PG persistence.
   - Implement `PreferenceManager` with explicit `propose -> confirm` lifecycle, scoped active retrieval (`user + department`, bounded count, not vector search), strict priority resolution (`current_instruction > user > department`, blocking enterprise metric/security overrides), `superseded` replacement, and 90-day dormancy.

## Capabilities

### New Capabilities
- `pg-persistence-and-observability`: Single-instance PG 17 (`pgvector` + `pg_trgm`), SQLAlchemy 2.0 Core + `psycopg3` schema & Alembic migrations, encrypted datasource repository, and OTel/PG audit tracing (`audit_traces`, `sql_audit_logs`).
- `llm-gateway-and-token-budget`: Four-role OpenAI-compatible `LlmRouter` with single-default fallback, transient retries, and real `tiktoken` context budget accounting.
- `semantic-catalog-retrieval-and-skills`: Generic DDL drafter, semantic YAML/JSON governance store, 3-way PG hybrid retrieval with graceful no-Embed fallback, Fail-Closed `check_answerable`, and dual-layer pure-data `SkillRegistry`.
- `memory-lineage-and-preferences`: `DataObject` lineage invalidation/reuse planner with TTL/cross-day staleness and explicit-confirmation scoped preference management.

### Modified Capabilities
- None (additive foundation layer integrating with existing `core/` and `data/`).

## Impact

- **Dependencies**: Adds `sqlalchemy`, `psycopg[binary,pool]`, `alembic`, `pgvector`, `openai`, `tenacity`, `tiktoken`, `pyyaml`, `structlog`, `opentelemetry-api`, `opentelemetry-sdk` (+ `types-PyYAML` dev dep).
- **Red-Zone Areas**: `src/datapilot/db/**`, `skills/**`, `pyproject.toml`, `deploy/docker-compose.yml`.
- **Architecture Compliance**: Enforces zero `sqlalchemy.orm`, zero `asyncpg`, zero hardcoded business formulas, zero executable JS/Python in `skills/`, and zero external DB/network dependency in offline L1 unit tests.
- **Verification**: Offline gates (`uv sync --locked`, `ruff`, `mypy`, `pytest -m "not eval and not integration"`) + live E2E integration test against Docker PG 17 + MySQL 8.2 + Doris 3.0 + independent read-only OCR review.
