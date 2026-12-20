## ADDED Requirements

### Requirement: Admin-Provisioned Accounts with Scrypt Passwords
User accounts SHALL be created only by platform administrators (or by the `.env` bootstrap for the first admin). Passwords MUST be hashed with `scrypt`. A newly created user is `active` with zero roles until an administrator assigns roles (Fail-Closed). There MUST be no public self-registration endpoint, no pending-approval state, and no zero-user setup wizard.

#### Scenario: New user without roles cannot query any table
- **WHEN** an administrator creates a user without assigning roles and that user asks a question
- **THEN** the resolved `UserContext` grants no tables and the turn is refused without executing SQL

#### Scenario: Public registration endpoint does not exist
- **WHEN** an anonymous client calls `POST /api/v1/auth/register` or `POST /api/v1/auth/setup`
- **THEN** the server returns HTTP 404

### Requirement: Admin User, Role, and RLS Management APIs
Platform administrators SHALL manage users (create, disable/enable, reset password with session revocation, toggle admin with a self-demotion guard), roles and `role_table_grants` (`allowed_columns`, `pii_columns`, `required_rls_columns`, `fixed_row_filters`, `allow_all_rows`), user-role bindings, and `user_rls_scopes` through `/api/v1/admin/*`. Creating a user together with its role and RLS bindings MUST be a single database transaction. Non-admin callers MUST receive HTTP 403.

#### Scenario: User creation with bindings is atomic
- **WHEN** creating a user with roles succeeds but inserting one RLS scope fails validation
- **THEN** no user, role binding, or RLS scope row is persisted

#### Scenario: Read-only SQL audit list for admins
- **WHEN** an administrator requests `GET /api/v1/admin/audit/sql`
- **THEN** the latest `sql_audit_logs` entries are returned with decision, block code, and trace id, without credentials

## REMOVED Requirements

### Requirement: Self-Registration with Pending Admin Approval and Scrypt Passwords
**Reason**: Self-registration plus an approval workflow is not needed before real deployment; admins create accounts directly.
**Migration**: Replaced by "Admin-Provisioned Accounts with Scrypt Passwords"; `/register` and `/pending` pages and the approve/reject endpoints are deleted.

### Requirement: Admin Approval, Permission Management, and Read-Only Audit/Asset APIs
**Reason**: The approval part is removed and asset inspection moves to `admin-runtime-configuration`.
**Migration**: Replaced by "Admin User, Role, and RLS Management APIs".
