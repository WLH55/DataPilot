# Spec Delta

## Purpose

Defines live Doris and MySQL datasource lifecycle management with runtime adapter hot-reload, plus full semantic catalog governance covering automated drafting, 6-entity CRUD authoring, dry-run validated YAML/JSON import and export, and batch vector embedding rebuilds.

## ADDED Requirements

### Requirement: Encrypted Warehouse Datasource CRUD, Connectivity Probing, and Adapter Hot Reload
The system SHALL expose super-admin endpoints under `/api/v1/admin/datasources` to create, list, update, delete, toggle active state, and test live connectivity for Doris and MySQL datasources, encrypting all passwords via `CredentialCipher`, never returning plaintext or ciphertext passwords in API responses, and hot-reloading active `WarehouseAdapter` instances into the running runtime without restarting FastAPI.

#### Scenario: Creating or updating a datasource encrypts credentials and hot-reloads the runtime adapter
- **WHEN** a super-admin submits valid Doris or MySQL connection parameters to `POST /api/v1/admin/datasources` or `PUT /api/v1/admin/datasources/{datasource_id}`
- **THEN** the system encrypts the password with `CredentialCipher` before persisting to `datasources`, preserves the existing encrypted password on edit when password is omitted, returns metadata with `has_password=true` and zero secret leakage, and immediately registers the refreshed `DorisAdapter` or `MySQLAdapter` in `ToolRuntimeDeps.adapters`

#### Scenario: Connectivity test probes warehouse read-only without exposing secrets
- **WHEN** a super-admin calls `POST /api/v1/admin/datasources/test` (with unsaved form fields) or `POST /api/v1/admin/datasources/{datasource_id}/test`
- **THEN** the backend opens a short-timeout read-only probe (`SELECT 1` + table count check) and returns `{ok, latency_ms, table_count, message}` with all credentials redacted on failure

#### Scenario: Deleting a datasource cleans up runtime adapter cleanly
- **WHEN** a super-admin deletes or deactivates a datasource via `DELETE /api/v1/admin/datasources/{datasource_id}` or `PUT` with `is_active=false`
- **THEN** the datasource is immediately evicted from active runtime `adapters` so subsequent queries cannot route to it

### Requirement: One-Click Automated Semantic Drafting and Drift Re-Scan
The system SHALL expose `POST /api/v1/admin/semantic/datasources/{datasource_id}/draft` to run `SemanticDrafter` against a configured active datasource, persisting `draft` tables, columns, schema fingerprints, and circuit-broken non-PII `value_anchors` while preserving already-`certified` table and column descriptions and flagging drifted certified assets as `incompatible`.

#### Scenario: Super-admin triggers one-click scan against a live Doris or MySQL datasource
- **WHEN** a super-admin invokes `POST /api/v1/admin/semantic/datasources/{datasource_id}/draft` (optionally filtering `table_names` or toggling `sample_values`)
- **THEN** the system runs `SemanticDrafter` against the datasource's active adapter, upserts drafted tables/columns/value anchors into PostgreSQL, and returns `{tables_drafted, columns_drafted, value_anchors_upserted, drifted_tables}`

### Requirement: Full 6-Entity Semantic Catalog Visual CRUD and Certification
The system SHALL expose super-admin CRUD endpoints under `/api/v1/admin/semantic/*` for all six semantic catalog asset classes—tables & columns (including `display_name`, `description`, `synonyms`, `table_role`, `partition_column`, `max_partition_span_days`, optional `domain` tag, `additivity`, `is_pii`, `is_forbidden`, and certification), metrics (including `expression`, `additivity`, `routes[]`, `domain`), terms, business rules, certified few-shots, and value anchors—strictly validated with existing Layer 4 Pydantic v2 models.

#### Scenario: Super-admin updates table columns, marks forbidden/PII columns, and certifies table
- **WHEN** a super-admin updates a table's metadata and column flags (e.g., setting `is_forbidden=true` on secret columns and `additivity="additive"` on metric columns) via `PUT /api/v1/admin/semantic/tables/{table_id}` and invokes `POST /api/v1/admin/semantic/tables/{table_id}/certify`
- **THEN** PostgreSQL persists the changes and promotes the table and draft columns to `status="certified"`, immediately taking effect on subsequent semantic retrieval and Layer 2 SQL guardrail checks

#### Scenario: Super-admin creates, edits, and deletes metrics, terms, rules, few-shots, and value anchors
- **WHEN** a super-admin performs `GET`/`POST`/`PUT`/`DELETE` against `/api/v1/admin/semantic/{metrics|terms|rules|fewshots|value-anchors}`
- **THEN** all inputs are validated against `SemanticMetric`, `SemanticTerm`, `BusinessRule`, `CertifiedFewShot`, and `ValueAnchor` (rejecting invalid identifiers, bad additivity, or malformed routes with HTTP 422) and persisted cleanly in PostgreSQL

### Requirement: Dry-Run Validated YAML/JSON Semantic Bundle Import, Export, and Vector Rebuild
The system SHALL expose `POST /api/v1/admin/semantic/import` (supporting `dry_run=true` validation preview and `dry_run=false` idempotent commit), `GET /api/v1/admin/semantic/export` (optional `datasource_id` or `domain` filter returning portable `SemanticBundle` YAML/JSON), and `POST /api/v1/admin/semantic/embeddings/rebuild` to batch-generate and upsert `semantic_embeddings` using the currently active `EMBED` model.

#### Scenario: Dry-run YAML import previews counts and resolves datasource names before writing
- **WHEN** a super-admin uploads a YAML bundle (with optional top-level `datasource` name or per-table `datasource_id`) to `POST /api/v1/admin/semantic/import` with `dry_run=true`
- **THEN** the system parses safely via `yaml.safe_load`, resolves named datasources to concrete `datasource_id` values, validates every asset via `SemanticBundle`, and returns exact `{tables, columns, metrics, terms, rules, fewshots, value_anchors, warnings}` preview counts without modifying PostgreSQL

#### Scenario: Confirmed YAML import persists idempotently and optional embedding rebuild indexes assets
- **WHEN** a super-admin commits the same YAML bundle with `dry_run=false` and triggers `POST /api/v1/admin/semantic/embeddings/rebuild`
- **THEN** repeated imports remain idempotent with zero duplicate tables/metrics/rules/few-shots (matching few-shots by `(question, dialect)` when `id` is omitted)
- **AND** embedding rebuild batches all active tables, columns, terms, metrics, and few-shots through `LlmRouter.embed_if_configured()`, upserts `semantic_embeddings` keyed by `(collection, asset_id, model_name)` skipping unchanged `content_hash` entries, and fails gracefully with HTTP 400 `EMBED_NOT_CONFIGURED` if no embed model is enabled
