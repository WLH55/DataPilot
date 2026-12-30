# semantic-governance-api Specification

## Purpose

Provides the FastAPI REST governance service for the DataPilot semantic layer, including a replaceable lightweight admin-token + X-Actor auth boundary, datasource/sync/drift/asset/release/YAML/embedding endpoints, the `semantic_proposals` exploratory proposal inbox, an optional PostgreSQL advisory-locked background patrol scheduler, and guarded retrieval/SQL playground endpoints.

## Requirements

### Requirement: Lightweight admin token authentication and actor attribution
The FastAPI governance API SHALL enforce access control through a single replaceable FastAPI dependency (`require_admin_auth`) and SHALL record caller attribution (`X-Actor`) on every mutating request. When `DATAPILOT_ADMIN_TOKEN` is configured, all `/api/v1/semantic/...` endpoints MUST require a matching `Authorization: Bearer <token>` header using constant-time comparison and MUST return `401 Unauthorized` when missing or invalid. When `DATAPILOT_ADMIN_TOKEN` is unset, requests MUST fail closed (`503 Service Unavailable`) unless `DATAPILOT_DEV_ALLOW_ANONYMOUS=true` is explicitly enabled for local development. `/api/v1/health` SHALL remain publicly accessible without exposing secrets or database credentials.

#### Scenario: Missing or wrong bearer token is rejected
- **WHEN** `DATAPILOT_ADMIN_TOKEN` is set and a client calls `GET /api/v1/semantic/domains` without a valid `Authorization: Bearer` token
- **THEN** the API responds with HTTP `401` and does not query or mutate semantic state

#### Scenario: Unconfigured auth fails closed by default
- **WHEN** neither `DATAPILOT_ADMIN_TOKEN` nor `DATAPILOT_DEV_ALLOW_ANONYMOUS=true` is set and a client calls a governance endpoint
- **THEN** the API responds with HTTP `503` indicating governance authentication is not configured

#### Scenario: Mutating request persists actor attribution
- **WHEN** an authenticated client sends a write request with header `X-Actor: alice`
- **THEN** the underlying store records `alice` as `updated_by`, `published_by`, `proposed_by`, or `reviewed_by`
- **AND** a mutating request missing a non-blank `X-Actor` header is rejected with HTTP `400`

### Requirement: Datasource, preview-first sync, watermark, and drift REST endpoints
The governance API SHALL expose `/api/v1/semantic/datasources` endpoints for listing, creating/updating, enabling/disabling, and testing Doris/MySQL datasources, NEVER returning plaintext or encrypted passwords in any response. It SHALL expose preview-first table synchronization (`preview=true` performs zero database writes; `preview=false` persists selected table/column drafts and table state), manual watermark refresh, manual schema drift patrol, and drift issue listing filtered by domain or status.

#### Scenario: Datasource listing redacts credentials
- **WHEN** a client creates a datasource with a password and then calls `GET /api/v1/semantic/datasources`
- **THEN** the response includes datasource metadata and options without `password` or `encrypted_password` fields

#### Scenario: Preview sync does not write to PostgreSQL
- **WHEN** a client calls `POST /api/v1/semantic/datasources/{code}/sync` with `preview=true`
- **THEN** the API returns the candidate physical tables, columns, and suggested grains while leaving `semantic_assets` and `warehouse_table_states` unchanged

#### Scenario: Manual drift patrol returns structured report
- **WHEN** a client calls `POST /api/v1/semantic/drift/patrol`
- **THEN** the API runs `WarehouseSyncStore.patrol_schema_drift` and returns checked table counts, changed/missing tables, opened issues, and resolved counts

### Requirement: Semantic asset CRUD, auto-generated codes, impact analysis, and live join probe
The governance API SHALL expose endpoints to list domain summaries (including active release version, active asset counts, and open drift issue counts), list/get/upsert/enable/disable all eight Phase 1 semantic asset types, run read-only impact analysis (`GET /api/v1/semantic/impact`), and execute live right-side uniqueness join probes (`POST /api/v1/semantic/joins/probe`). When creating a domain, metric, rule, or verified query with an omitted or blank `code`, the API SHALL generate a valid unique `CodeStr` identifier automatically and return it in the response.

#### Scenario: Blank code is auto-generated on metric creation
- **WHEN** a client submits a new metric asset payload with `code` omitted or blank
- **THEN** the API generates a valid lowercase `CodeStr` prefixed by asset kind, persists the metric, and returns the assigned `code` and `asset_key`

#### Scenario: Impact analysis lists affected downstream assets before disable
- **WHEN** a client queries `GET /api/v1/semantic/impact?asset_type=table&asset_key=...`
- **THEN** the API returns all directly and transitively affected columns, joins, metrics, rules, and verified queries without mutating state

#### Scenario: Live join probe verifies fan-out risk
- **WHEN** a client calls `POST /api/v1/semantic/joins/probe` with a registered `join_key`
- **THEN** the API invokes `WarehouseSyncStore.probe_join` and returns verified cardinality, sample counts, and fan-out findings

### Requirement: Lint, smoke preview, release publish/rollback, YAML I/O, and embedding sync endpoints
The governance API SHALL expose domain-level endpoints for 4-check static linting, 1-day partition smoke preview of changed/target metrics, immutable release publishing, release version listing and snapshot inspection, zero-downtime rollback to any historical version, YAML import (`preview=true` dry-run diff and `preview=false` commit) and export, and manual embedding sync/rebuild. Publishing with blocking lint errors SHALL return HTTP `422` with structured issues, and fail-open embedding sync statuses SHALL be surfaced in the publish/rollback response without failing the transaction.

#### Scenario: Publish with lint errors returns 422 and preserves active release
- **WHEN** a client calls `POST /api/v1/semantic/domains/{domain_code}/publish` on a domain containing unresolved lint errors
- **THEN** the API returns HTTP `422` with the list of blocking lint issues and leaves the active release pointer unchanged

#### Scenario: Rollback switches active release pointer to historical version
- **WHEN** a client calls `POST /api/v1/semantic/domains/{domain_code}/rollback` specifying version `1` while version `2` is active
- **THEN** the active release pointer switches to version `1` and the response returns the restored release summary and embedding sync status

#### Scenario: YAML import preview computes diff without writing
- **WHEN** a client posts YAML text to `POST /api/v1/semantic/yaml/import` with `preview=true`
- **THEN** the API returns counts and keys of assets to be created or updated without modifying `semantic_assets`

### Requirement: Exploratory calculation proposal inbox (`semantic_proposals`)
The system SHALL persist yellow-lane exploratory calculation proposals in PostgreSQL table `semantic_proposals` (managed via Alembic revision `0005`) with status values `pending`, `approved`, and `rejected`, and SHALL expose endpoints to create, list, approve, and reject proposals. Submitting a proposal MUST NOT modify `semantic_assets` or active domain releases. Approving a `pending` proposal MUST validate the (optionally reviewer-edited) asset payload, write it into `semantic_assets` via `SemanticAssetStore.upsert_asset`, and mark the proposal `approved` with `applied_asset_key`, `reviewed_by`, and `reviewed_at` inside a single atomic flow; approving or rejecting an already-decided proposal MUST fail with HTTP `409`.

#### Scenario: Submitting a yellow-lane proposal stages it without touching live assets
- **WHEN** a client posts a yellow-lane metric proposal with `source_sql`, `rationale`, and draft `payload` to `POST /api/v1/semantic/proposals`
- **THEN** a `pending` row is created in `semantic_proposals` and `semantic_assets` remains unchanged

#### Scenario: Approving a pending proposal writes into the editable semantic asset store
- **WHEN** an admin calls `POST /api/v1/semantic/proposals/{id}/approve` with optional edited payload and `X-Actor: admin`
- **THEN** the proposal status transitions to `approved`, the asset is upserted into `semantic_assets` (requiring normal lint and publish before going live), and `applied_asset_key` is returned

#### Scenario: Re-deciding an already approved or rejected proposal is rejected
- **WHEN** an admin calls approve or reject on a proposal whose status is not `pending`
- **THEN** the API returns HTTP `409 Conflict`

### Requirement: Optional advisory-locked background patrol scheduler
The FastAPI application lifespan SHALL support an optional periodic `asyncio` task that runs schema drift patrol and watermark refresh at the configured interval (`DATAPILOT_DRIFT_PATROL_INTERVAL_MINUTES`). When the interval is `0` (the default), no background loop SHALL start. When enabled (`> 0`), each cycle MUST acquire a non-blocking PostgreSQL session/transaction advisory lock (`pg_try_advisory_lock`) before running and release it afterward so multiple API workers never execute overlapping patrols, and cycle exceptions MUST be logged without crashing the server.

#### Scenario: Default interval starts zero background patrol loops
- **WHEN** the FastAPI app starts with `DATAPILOT_DRIFT_PATROL_INTERVAL_MINUTES=0`
- **THEN** no background patrol task is spawned and application shutdown completes immediately

#### Scenario: Concurrent workers skip duplicate patrol via PostgreSQL advisory lock
- **WHEN** two patrol runners attempt to run simultaneously against the same PostgreSQL database
- **THEN** only the lock holder executes patrol and watermark refresh while the second runner skips cleanly

### Requirement: Guarded retrieval and SQL execution playground endpoints
The governance API SHALL expose playground endpoints (`POST /api/v1/semantic/playground/retrieve`, `expand-table`, `join-paths`, `check-sql`, and `run-sql`) wired to `SemanticRetriever` and `SafeQueryExecutor`. `check-sql` and `run-sql` MUST enforce the full Gate 2 AST guardrails, fail-closed RLS rules (accepting explicit simulated `rls_filters` or `rls_bypass` from authorized governance admins), Gate 2.5 `EXPLAIN` cost checks, bounded row limits (default `100`, max `500`), and Gate 3 front-of-house Chinese translation and masking. The API MUST NEVER expose any unguarded raw SQL execution endpoint.

#### Scenario: Playground run-sql enforces guardrails and returns dual-track Chinese output
- **WHEN** an authenticated governance user posts a valid SQL query with simulated `rls_filters` to `POST /api/v1/semantic/playground/run-sql`
- **THEN** the API executes via `SafeQueryExecutor` and returns `lane` (`green`/`yellow`), rewritten SQL, cost check summary, `columns_meta`, `rows`, `display_rows`, `freshness_notices`, and `empty_result_suggestions`

#### Scenario: Blocked SQL is rejected without querying the warehouse
- **WHEN** a user posts a write statement or missing-partition-filter query to `POST /api/v1/semantic/playground/check-sql` or `run-sql`
- **THEN** the API returns a blocked guardrail response containing clear Chinese diagnostic reasons without executing the query against Doris/MySQL

### Requirement: Unified API response envelope, semantic error codes, and request tracing
All JSON REST endpoints under `/api/v1/...` (including `/api/v1/health`, `/api/v1/semantic/...`, and `/api/v1/agent/...`) SHALL return a unified JSON envelope `{"code": "OK", "message": "ok", "data": <payload>, "request_id": "<id>"}` on success while preserving semantic HTTP status codes (`200`/`201`). All error responses (including HTTP auth/routing errors, request/Pydantic validation errors, domain errors, upstream LLM/embedding failures, and unhandled `500` errors) MUST return `{"code": "<UPPER_SNAKE_ERROR_CODE>", "message": "<human-readable message>", "data": null, "issues": [...], "request_id": "<id>"}` with the corresponding HTTP status code (`400`/`401`/`404`/`409`/`422`/`500`/`502`/`503`) and MUST NOT leak internal stack traces. Every HTTP response SHALL carry an `X-Request-ID` header matching `request_id` (echoing valid client-supplied IDs or generating a fresh `req_*` ID).

#### Scenario: Successful REST request returns unified OK envelope and X-Request-ID
- **WHEN** a client calls `GET /api/v1/health` with header `X-Request-ID: trace-01`
- **THEN** the API responds with HTTP `200`, header `X-Request-ID: trace-01`, and JSON body `{"code": "OK", "message": "ok", "data": {...}, "request_id": "trace-01"}`

#### Scenario: Validation and domain errors return semantic string codes with null data
- **WHEN** a client submits invalid input (e.g., `max_rows=501`) or requests a missing resource
- **THEN** the API responds with HTTP `422` (`code: "VALIDATION_ERROR"`, non-empty `issues`) or HTTP `404` (`code: "NOT_FOUND"`) with `data: null` and matching `X-Request-ID`

### Requirement: Unified multi-environment `.env` configuration and production safety guard
The backend runtime (FastAPI `ApiSettings`, service assembly, `datapilot` CLI, semantic governance CLI, evaluation runner, and Alembic migrations) SHALL load environment defaults through a single stdlib-only layered loader (`datapilot.core.env`) controlled by `DATAPILOT_ENV` (`dev` default, `test`, `prod`) and optional `DATAPILOT_ENV_FILE` (`none` to disable file loading or an explicit file path). Precedence from lowest to highest SHALL be `.env` -> `.env.<env>` -> `.env.local` -> `.env.<env>.local` -> live process `os.environ` (with `DATAPILOT_ENV=test` intentionally skipping `.env.local`). When `DATAPILOT_ENV=prod`, enabling `DATAPILOT_DEV_ALLOW_ANONYMOUS=true` MUST fail fast at startup.

#### Scenario: Process environment overrides layered `.env` files consistently
- **WHEN** `.env`, `.env.dev`, `.env.local`, and process `os.environ` define overlapping `DATAPILOT_*` keys
- **THEN** each higher layer overrides lower layers and live process `os.environ` always takes highest precedence across FastAPI and CLIs

#### Scenario: Production environment forbids anonymous admin access
- **WHEN** `ApiSettings` is instantiated with `DATAPILOT_ENV=prod` and `DATAPILOT_DEV_ALLOW_ANONYMOUS=true`
- **THEN** validation fails immediately rather than starting an anonymous governance server
