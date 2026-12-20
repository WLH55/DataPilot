# pg-persistence-and-observability Specification

## Purpose

TBD - created by archiving change db-semantic-and-llm-foundation. Update after archive.

## Requirements

### Requirement: Single-Instance PostgreSQL 17 Deployment
The repository MUST provide `deploy/docker-compose.yml` and `deploy/.env.example` to run a standalone PostgreSQL 17 instance (`pgvector/pgvector:pg17`) with `vector` and `pg_trgm` extensions enabled, isolated from `deploy/test-warehouse/`.

#### Scenario: PG 17 starts with required extensions
- **WHEN** `deploy/docker-compose.yml` is started
- **THEN** PostgreSQL 17 becomes healthy on the configured host port (default `15432`) with `vector` and `pg_trgm` extensions installed

### Requirement: SQLAlchemy 2.0 Core and psycopg3 Persistence Layer
`src/datapilot/db/` MUST define all foundation tables exclusively via SQLAlchemy 2.0 Core (`Table` + `MetaData`) and connect via `psycopg3` (`postgresql+psycopg://`), with Alembic migrations managing schema creation. It MUST NOT import `sqlalchemy.orm` or `asyncpg`.

#### Scenario: Initial migration creates all foundation tables and trigram indexes
- **WHEN** `alembic upgrade head` is executed against a fresh PostgreSQL 17 database
- **THEN** all 15 foundation tables (`datasources`, `semantic_tables`, `semantic_columns`, `semantic_terms`, `semantic_metrics`, `semantic_rules`, `semantic_events`, `value_anchors`, `semantic_fewshots`, `semantic_embeddings`, `data_objects`, `user_preferences`, `skills`, `audit_traces`, `sql_audit_logs`) and `pg_trgm` GIN indexes are created cleanly

### Requirement: Encrypted Datasource Credential Repository
`DatasourceRepository` MUST encrypt warehouse passwords with `CredentialCipher` before storing them in `datasources.encrypted_password` and MUST never persist or log plaintext passwords.

#### Scenario: Stored datasource password is encrypted at rest
- **WHEN** a datasource is saved through `DatasourceRepository`
- **THEN** the raw value stored in PostgreSQL differs from plaintext and decrypts back into `WarehouseConnectionConfig` only when requested with a valid `CredentialCipher`

### Requirement: OpenTelemetry Instrumentation and PostgreSQL Audit Ledger
`src/datapilot/observability/` MUST instrument spans using standard OpenTelemetry (`opentelemetry-api/sdk`), bind `trace_id`/`session_id` via `structlog`, and persist request-level summaries to `audit_traces` and per-SQL guardrail/execution events (both allowed and blocked) to `sql_audit_logs` linked by `trace_id`.

#### Scenario: Trace and SQL audit records share a single trace_id
- **WHEN** a guarded query is executed or blocked within a traced request
- **THEN** `audit_traces` records the request summary and `sql_audit_logs` records raw SQL, rewritten RLS SQL (if allowed), accessed tables, decision, and block gate/code under the same `trace_id`
