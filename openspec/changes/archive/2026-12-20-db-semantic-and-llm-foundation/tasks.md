## 1. Dependencies, Architecture Guards & PG 17 Infrastructure

- [x] 1.1 Update `pyproject.toml` and `uv.lock` with Step 2 dependencies (`sqlalchemy`, `psycopg[binary,pool]`, `alembic`, `pgvector`, `openai`, `tenacity`, `tiktoken`, `pyyaml`, `structlog`, `opentelemetry-api`, `opentelemetry-sdk`, dev `types-PyYAML`) and ensure `uv sync --locked` passes.
- [x] 1.2 Add `deploy/docker-compose.yml`, `deploy/.env.example`, and `deploy/postgres/init.sql` (enabling `vector` and `pg_trgm` on `pgvector/pgvector:pg17`, default host port `15432`), ensure `deploy/.env` is gitignored, and verify `tests/unit/test_architecture_boundaries.py` still enforces all global/module rules.

## 2. Track 1 — PostgreSQL Persistence & OpenTelemetry Observability (`db/`, `observability/`)

- [x] 2.1 Implement `src/datapilot/db/` (`config.py`, `tables.py` with all 15 SQLAlchemy 2.0 Core tables + `HALFVEC`, `engine.py` with `psycopg3` sync/async helpers and Windows selector-loop handling, `datasources.py` encrypted repository, and Alembic `alembic.ini` + `src/datapilot/db/migrations/versions/0001_initial_foundation.py` with `pg_trgm` GIN indexes).
- [x] 2.2 Implement `src/datapilot/observability/` (`logging.py` structlog contextvars, `audit.py` `AuditTraceRecord` / `SqlAuditRecord` / `AuditStore`, `tracing.py` standard OTel `TracerProvider` + `PostgresSpanExporter`).
- [x] 2.3 Add offline unit tests in `tests/unit/test_db_and_observability.py` covering Core schema invariants, encrypted datasource round-trip, OTel span export, and audit trace/SQL ledger linkage.

## 3. Track 2 — Four-Role LLM Gateway & Token Budget (`llm/`)

- [x] 3.1 Implement `src/datapilot/llm/` (`config.py` `ModelRole` / `LlmSettings` single-default fallback + opt-in `EMBED`, `tokens.py` `TokenCounter` using real `tiktoken` + 60% folding context budget, `router.py` `LlmRouter` with `AsyncOpenAI`, `tenacity` retries, and redacted credentials).
- [x] 3.2 Add offline unit tests in `tests/unit/test_llm_router.py` covering role routing, opt-in embed degradation, transient retries, non-retryable auth errors, and mixed Chinese/English `tiktoken` budget checks.

## 4. Track 3 — Generic Semantic Layer, DDL Drafter & Dual-Layer Skills (`semantic/`, `skills/`)

- [x] 4.1 Implement `src/datapilot/semantic/models.py` (frozen Pydantic contracts + `TableCatalogEntry.to_guardrail_spec()`) and `src/datapilot/semantic/drafter.py` (generic Doris/MySQL DDL parser + circuit-broken bounded sampling + `strptime` date inference + PII rules + `value_anchors` + schema fingerprint).
- [x] 4.2 Implement `src/datapilot/semantic/store.py` (PG SQLAlchemy Core store, generic YAML/JSON bundle import/export, certification preservation, drift detection) and `src/datapilot/semantic/retriever.py` (per-collection same-ID RRF hybrid retrieval projecting `table`/`column`/`value_anchors` onto `table_id`, dedicated `value_anchors` slot, deterministic `routes[]`/rules/events expansion, no-Embed `<= 50`-table catalog fallback, and Fail-Closed `check_answerable` with `value_anchors` rescue).
- [x] 4.3 Implement `src/datapilot/semantic/skills.py` (`SkillRegistry` with `user > department > enterprise > builtin` overlay and strict anti-JS/anti-Python Pydantic validation) and create generic built-in templates in `skills/charts/` (4 templates) and `skills/analysis/` (3 SOPs) with zero hardcoded table names.
- [x] 4.4 Add offline unit tests in `tests/unit/test_semantic_and_skills.py` covering DDL parsing, sampling circuit breaker, schema drift, 3-way/no-Embed retrieval, `TableGuardrailSpec` conversion, `check_answerable` refusal + anchor rescue, and Skill priority/anti-XSS validation.

## 5. Track 4 — DataObject Lineage & Explicit-Confirmation Preferences (`memory/`)

- [x] 5.1 Implement `src/datapilot/memory/` (`models.py`, `lineage.py` `LineageManager` DAG invalidation/reuse + 24h TTL + cross-day staleness + PG persistence, `preferences.py` `PreferenceManager` propose/confirm/supersede/90d dormancy + scoped active query + enterprise metric override block + priority resolver).
- [x] 5.2 Add offline unit tests in `tests/unit/test_memory_lineage.py` covering partial DAG reuse/invalidation, TTL/cross-day staleness, explicit confirmation, `superseded` replacement, 90-day dormancy, priority conflict resolution, and enterprise metric override blocking.

## 6. Convergence, Live E2E Integration & Independent OCR Verification

- [x] 6.1 Stand up local Docker PG 17 (`deploy/docker-compose.yml`), run `alembic upgrade head`, and add `tests/integration/test_foundation_e2e.py` (`@pytest.mark.integration`) verifying live PG 17 + MySQL (26 tables) + Doris (4 tables) cold-start drafting, `check_answerable` refusal, retrieval -> Step 1 `DataExecutor` execution, partial lineage invalidation, Skill PG override, and `audit_traces`/`sql_audit_logs` linkage.
- [x] 6.2 Run full offline gates (`uv sync --locked`, `ruff check`, `ruff format --check`, `mypy`, `pytest -m "not eval and not integration" --cov`), live integration tests (`pytest -m integration`), and independent read-only OCR review (`.opencodereview/rule.json`), fixing all High/Critical findings.
