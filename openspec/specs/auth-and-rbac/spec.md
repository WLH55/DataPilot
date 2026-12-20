# auth-and-rbac Specification

## Purpose

TBD - created by archiving change api-and-web-workbench. Update after archive.

## Requirements

### Requirement: Self-Registration with Pending Admin Approval and Scrypt Passwords
The system SHALL allow users to self-register with email, display name, password (8–128 characters), requested department, and application reason, storing passwords with per-user salted `hashlib.scrypt` hashes and assigning initial status `pending_approval` with zero roles and zero table grants.

#### Scenario: Newly registered account defaults to pending approval with zero data access
- **WHEN** a user submits valid registration details to `POST /api/v1/auth/register`
- **THEN** the system persists the user with normalized lowercase email, salted `scrypt` password hash, `status="pending_approval"`, `is_admin=false`, and zero roles or table grants
- **AND** duplicate normalized email registrations are rejected with HTTP 409 without leaking password material

#### Scenario: Pending or disabled user cannot access workbench or admin APIs
- **WHEN** a user with status `pending_approval` logs in via `POST /api/v1/auth/login`
- **THEN** login succeeds with an `HttpOnly` session cookie so the UI can render `/pending` via `GET /api/v1/auth/me`
- **AND** calling any workbench endpoint (`/api/v1/chat/*`, `/api/v1/sessions*`, `/api/v1/reports*`, `/api/v1/objects/*`, `/api/v1/preferences*`) returns HTTP 403 `ACCOUNT_NOT_ACTIVE`
- **AND** a `disabled` or `rejected` account is denied login with HTTP 403

### Requirement: HttpOnly Opaque Session Cookie Authentication and Double-Lock CSRF Protection
The system SHALL authenticate Web API requests exclusively via `HttpOnly`, `SameSite=Lax` cookies (`dp_session`) containing cryptographically random opaque session tokens whose SHA-256 hashes are stored in PostgreSQL `user_sessions`, and SHALL enforce CSRF protection on all mutating requests (`POST`, `PUT`, `PATCH`, `DELETE`).

#### Scenario: Login issues opaque HttpOnly cookie without returning raw token in body
- **WHEN** an active user logs in with valid credentials at `POST /api/v1/auth/login`
- **THEN** the response sets `Set-Cookie: dp_session=<opaque_token>; HttpOnly; SameSite=Lax; Path=/` (with `Secure` in `staging`/`prod`)
- **AND** the JSON response body contains user profile metadata only and never includes the raw session token
- **AND** PostgreSQL `user_sessions` stores only the SHA-256 digest of the token

#### Scenario: Logout and admin disable revoke access immediately
- **WHEN** a user calls `POST /api/v1/auth/logout` or an admin disables the user account
- **THEN** subsequent requests carrying that session cookie are rejected immediately with HTTP 401 or HTTP 403 without waiting for token expiry

#### Scenario: Mutating request missing CSRF header or from foreign Origin is rejected
- **WHEN** a mutating request (`POST`, `PUT`, `PATCH`, `DELETE`) omits `X-Requested-With: DataPilot` or presents a disallowed `Origin` header
- **THEN** the system rejects the request with HTTP 403 `CSRF_VALIDATION_FAILED` before executing business logic

### Requirement: Role-Based Table/Column/PII Policies Combined with User-Level RLS Scopes
The system SHALL separate role-level table/column/PII grants (`roles`, `role_table_grants`, `user_roles`) from user-level row filter scopes (`user_rls_scopes`), computing a fresh `UserContext` on every authenticated request under strict `Fail-Closed` semantics.

#### Scenario: User-level RLS scope binds onto shared role table grants
- **WHEN** user A and user B share role `growth_analyst` granting table `fact_ads` with `required_rls_columns=["country"]`, while user A has scope `country eq "US"` and user B has scope `country in ["UK", "DE"]`
- **THEN** `resolve_user_context` produces identical allowed/PII columns for both users with `RowFilter(column="country", op="eq", values=("US",))` for user A and `RowFilter(column="country", op="in", values=("DE", "UK"))` for user B

#### Scenario: Missing required RLS scope drops table fail-closed
- **WHEN** a user holds a role granting table `fact_ads` with `required_rls_columns=["country"]` and `allow_all_rows=false`, and the user has neither `allow_all_rows=true` nor a `country` scope
- **THEN** `resolve_user_context` omits `fact_ads` from `UserContext.table_grants` rather than granting unrestricted full-table access

#### Scenario: Multi-role merging preserves strict PII protection
- **WHEN** a user holds two roles granting the same table where one role marks `phone` in `pii_columns`
- **THEN** the merged `TableGrant` retains `phone` in `pii_columns` so adding a role never weakens PII protection

### Requirement: Admin Approval, Permission Management, and Read-Only Audit/Asset APIs
The system SHALL expose `/api/v1/admin/*` endpoints strictly restricted to active administrators (`is_admin=true`), enabling user approval/rejection, department/role/RLS scope updates, account enable/disable, role policy inspection, and read-only inspection of `sql_audit_logs`, `audit_traces`, `datasources`, and `semantic_tables`.

#### Scenario: Admin approves pending registration and assigns role and RLS scope
- **WHEN** an active admin calls `POST /api/v1/admin/users/{user_id}/approve` with `dept_id`, `role_ids`, and `rls_scopes`
- **THEN** the target user transitions to `status="active"` with the assigned department, roles, and scopes persisted in PostgreSQL
- **AND** the user's very next request immediately resolves the new `UserContext` without requiring re-login

#### Scenario: Non-admin user is blocked from all admin endpoints
- **WHEN** an active non-admin user requests any endpoint under `/api/v1/admin/*`
- **THEN** the system returns HTTP 403 `ADMIN_REQUIRED`

#### Scenario: Admin inspects read-only SQL audit logs, traces, datasources, and semantic tables
- **WHEN** an active admin queries `GET /api/v1/admin/audit/sql`, `GET /api/v1/admin/audit/traces`, `GET /api/v1/admin/assets/datasources`, or `GET /api/v1/admin/assets/tables`
- **THEN** the system returns paginated read-only records without ever exposing encrypted or plaintext datasource passwords

### Requirement: Environment-Driven Bootstrap Admin and Dev-Only Demo Seeding
The system SHALL support creating an initial administrator and default roles from environment variables (`DATAPILOT_BOOTSTRAP_ADMIN_EMAIL` and `DATAPILOT_BOOTSTRAP_ADMIN_PASSWORD`) with zero hardcoded credentials in source code, and SHALL restrict demo account seeding strictly to `app_env in {"dev", "test"}`.

#### Scenario: Demo seeding is blocked in staging and production
- **WHEN** `seed_demo_accounts` is invoked while `app_env` is `"staging"` or `"prod"`
- **THEN** the system refuses execution with `FailClosedError("DEMO_SEED_FORBIDDEN_IN_PROD")`
