# Spec Delta

## ADDED Requirements

### Requirement: Atomic Zero-User Cold-Start Setup Wizard
The system SHALL expose `GET /api/v1/auth/setup-status` and `POST /api/v1/auth/setup` so a fresh deployment with zero rows in `users` can initialize the first active platform super-admin (`is_admin=true`, `status="active"`) from the browser without editing `.env` or running CLI scripts, and SHALL permanently lock the setup endpoint once any user exists.

#### Scenario: Empty database reports setup required and creates first super-admin atomically
- **WHEN** `users` contains zero rows and a user submits email, display name, password (8–128 chars), and optional initial department name to `POST /api/v1/auth/setup`
- **THEN** the backend acquires a PostgreSQL transaction-scoped advisory lock, re-checks that `users` is empty, creates the active super-admin with salted `scrypt` password hash, binds the system `admin_analyst` role, optionally creates the initial department as `owner`, issues the `HttpOnly` `dp_session` cookie, and returns the authenticated profile

#### Scenario: Setup endpoint is permanently locked after first user exists
- **WHEN** `users` contains one or more rows (created via `/setup` or `.env` bootstrap) and any client calls `POST /api/v1/auth/setup`
- **THEN** the system rejects the request with HTTP 409 `SETUP_ALREADY_COMPLETED` and `GET /api/v1/auth/setup-status` returns `{"needs_setup": false}`

#### Scenario: Concurrent setup submissions cannot create two super-admins
- **WHEN** two concurrent requests hit `POST /api/v1/auth/setup` against an empty `users` table
- **THEN** only the first serialized transaction succeeds with HTTP 201 and the second fails cleanly with HTTP 409 `SETUP_ALREADY_COMPLETED`

## MODIFIED Requirements

### Requirement: Self-Registration with Pending Admin Approval and Scrypt Passwords
The system SHALL allow users to self-register with email, display name, password (8–128 characters), and an optional department invitation code, storing passwords with per-user salted `hashlib.scrypt` hashes, activating the account immediately (`status="active"`, `is_admin=false`) with zero roles and zero table grants (Fail-Closed), and automatically joining the invited department when a valid invitation code is supplied.

#### Scenario: Newly registered account activates immediately with zero data access
- **WHEN** a user submits valid email, display name, and password to `POST /api/v1/auth/register` after initial setup is complete
- **THEN** the system persists the user with normalized lowercase email, salted `scrypt` password hash, `status="active"`, `is_admin=false`, zero roles, and zero table grants
- **AND** issues an `HttpOnly` session cookie so the user can enter the workbench, create a department, or join via invite code, while querying any data table remains fail-closed until roles are granted
- **AND** duplicate normalized email registrations are rejected with HTTP 409 without leaking password material

#### Scenario: Registration with valid invitation code joins the target department atomically
- **WHEN** a user registers at `POST /api/v1/auth/register` with a valid non-expired `invite_code`
- **THEN** the system creates the active user, inserts `(dept_id, user_id, member_role="member")` in `department_members`, sets `users.dept_id`, and increments the invitation's `used_count` within the same transaction

#### Scenario: Disabled or rejected account is denied login and API access
- **WHEN** a user with status `disabled` or `rejected` attempts to log in via `POST /api/v1/auth/login` or sends an existing session cookie
- **THEN** the system denies access with HTTP 403 `ACCOUNT_DISABLED`

#### Scenario: Legacy pending_approval account cannot query workbench endpoints
- **WHEN** a pre-existing account with status `pending_approval` calls any workbench endpoint (`/api/v1/chat/*`, `/api/v1/sessions*`, `/api/v1/reports*`, `/api/v1/objects/*`, `/api/v1/preferences*`)
- **THEN** the system returns HTTP 403 `ACCOUNT_NOT_ACTIVE` until activated by an administrator

### Requirement: Role-Based Table/Column/PII Policies Combined with User-Level RLS Scopes
The system SHALL separate role-level table/column/PII grants (`roles`, `role_table_grants`, `user_roles`) from user-level row filter scopes (`user_rls_scopes`), intersect non-super-admin grants with the active department's table ceiling (`department_table_grants`) when a department-scoped role is evaluated, and compute a fresh `UserContext` on every authenticated request under strict `Fail-Closed` semantics.

#### Scenario: User-level RLS scope binds onto shared role table grants
- **WHEN** user A and user B share role `growth_analyst` granting table `fact_ads` with `required_rls_columns=["country"]`, while user A has scope `country eq "US"` and user B has scope `country in ["UK", "DE"]`
- **THEN** `resolve_user_context` produces identical allowed/PII columns for both users with `RowFilter(column="country", op="eq", values=("US",))` for user A and `RowFilter(column="country", op="in", values=("DE", "UK"))` for user B

#### Scenario: Missing required RLS scope drops table fail-closed
- **WHEN** a user holds a role granting table `fact_ads` with `required_rls_columns=["country"]` and `allow_all_rows=false`, and the user has neither `allow_all_rows=true` nor a `country` scope
- **THEN** `resolve_user_context` omits `fact_ads` from `UserContext.table_grants` rather than granting unrestricted full-table access

#### Scenario: Multi-role merging preserves strict PII protection
- **WHEN** a user holds two roles granting the same table where one role marks `phone` in `pii_columns`
- **THEN** the merged `TableGrant` retains `phone` in `pii_columns` so adding a role never weakens PII protection

#### Scenario: Department table ceiling trims or drops revoked tables fail-closed
- **WHEN** a platform super-admin revokes a table or tightens allowed/PII columns on a department's `department_table_grants` ceiling
- **THEN** every non-super-admin member holding department-scoped roles for that department immediately sees the tightened intersection (or loses the table completely) on their next request

### Requirement: Admin Approval, Permission Management, and Read-Only Audit/Asset APIs
The system SHALL expose `/api/v1/admin/*` endpoints strictly restricted to active platform super-admins (`is_admin=true`), enabling full user lifecycle management (create, list, approve/reject legacy pending users, update department/roles/RLS/admin flag, enable/disable, password reset), full role and table-grant CRUD (`POST/PUT/DELETE /api/v1/admin/roles`), department table ceiling management, and paginated audit inspection (`sql_audit_logs`, `audit_traces`).

#### Scenario: Super-admin creates and edits RBAC roles with per-table column, PII, and RLS policies
- **WHEN** an active super-admin calls `POST /api/v1/admin/roles` or `PUT /api/v1/admin/roles/{role_id}` with `role_key`, `display_name`, and `table_grants[]`
- **THEN** the role and its `role_table_grants` are persisted atomically in PostgreSQL and immediately reflected in `resolve_user_context` for every assigned user
- **AND** deleting a system role (`is_system=true`) is rejected with HTTP 400 `SYSTEM_ROLE_PROTECTED`

#### Scenario: Super-admin manages users including password reset and self-demotion guard
- **WHEN** an active super-admin creates a user, resets a user's password (revoking that user's active sessions), toggles status, or updates roles/RLS scopes
- **THEN** changes take immediate effect on the target user's next request, while attempting to remove one's own `is_admin` flag or disable oneself is rejected with HTTP 400 `CANNOT_REMOVE_OWN_ADMIN`

#### Scenario: Non-admin user is blocked from platform-admin endpoints
- **WHEN** an active non-super-admin user (including a department admin) requests any platform-admin endpoint under `/api/v1/admin/*`
- **THEN** the system returns HTTP 403 `ADMIN_REQUIRED`

#### Scenario: Admin inspects read-only SQL audit logs and traces
- **WHEN** an active super-admin queries `GET /api/v1/admin/audit/sql` or `GET /api/v1/admin/audit/traces`
- **THEN** the system returns paginated read-only audit records with optional decision/user filters

### Requirement: Environment-Driven Bootstrap Admin and Dev-Only Demo Seeding
The system SHALL support creating an initial administrator and default roles from environment variables (`DATAPILOT_BOOTSTRAP_ADMIN_EMAIL` and `DATAPILOT_BOOTSTRAP_ADMIN_PASSWORD`) alongside the zero-user `/setup` wizard, with zero hardcoded credentials in source code, and SHALL restrict demo account seeding strictly to `app_env in {"dev", "test"}`.

#### Scenario: Demo seeding is blocked in staging and production
- **WHEN** `seed_demo_accounts` is invoked while `app_env` is `"staging"` or `"prod"`
- **THEN** the system refuses execution with `FailClosedError("DEMO_SEED_FORBIDDEN_IN_PROD")`
