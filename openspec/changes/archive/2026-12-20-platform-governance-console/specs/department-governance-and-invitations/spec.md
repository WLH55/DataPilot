# Spec Delta

## Purpose

Defines two-tier department governance for DataPilot: self-service department creation, invite links and codes, active-department switching, platform-assigned department table ceilings, and department-admin scoped member, role, and RLS management without privilege escalation.

## ADDED Requirements

### Requirement: Self-Service Department Creation and Active Department Switching
The system SHALL allow any active authenticated user to create a department (automatically assigning the creator as `owner` in `department_members` and setting their active `dept_id`), list all departments they belong to, and switch their active `dept_id` across memberships.

#### Scenario: Active user creates a department and becomes its department admin
- **WHEN** an active user calls `POST /api/v1/departments` with a unique `dept_key` (or generated slug) and `display_name`
- **THEN** the system persists the new row in `departments`, inserts `(dept_id, user_id, member_role="owner")` into `department_members`, and updates `users.dept_id` to the new department
- **AND** the new department starts with zero table grants in `department_table_grants` unless created by a platform super-admin (`is_admin=true`) or explicitly granted later

#### Scenario: User switches active department context
- **WHEN** a user belonging to multiple departments calls `POST /api/v1/departments/active` with a `dept_id` they belong to
- **THEN** the system updates `users.dept_id` and immediately recomputes `UserContext` under the newly selected department's table ceiling and scoped preferences on the next request
- **AND** attempting to switch to a department the user does not belong to is rejected with HTTP 403 `DEPARTMENT_ACCESS_DENIED`

### Requirement: Expiring and Capped Department Invitation Links and Codes
The system SHALL allow department admins (`owner` or `admin` in `department_members`) and platform super-admins to generate, list, and revoke opaque department invitation codes (`department_invitations`) with optional expiration timestamps and usage caps, and SHALL allow both new registrations and existing active users to join a department via a valid code.

#### Scenario: Department admin generates an invitation code and a colleague joins
- **WHEN** a department `owner` calls `POST /api/v1/departments/{dept_id}/invitations` with `max_uses=5` and `expires_in_hours=72`, and another active user calls `POST /api/v1/departments/join` with that code
- **THEN** the system atomically increments `used_count`, inserts `(dept_id, user_id, member_role="member")` into `department_members`, and activates that department for the joining user

#### Scenario: Expired, revoked, or exhausted invitation code is rejected fail-closed
- **WHEN** a user registers or calls `POST /api/v1/departments/join` with an expired, revoked, unknown, or exhausted (`used_count >= max_uses`) invitation code
- **THEN** the system rejects the request with HTTP 400 `INVALID_OR_EXPIRED_INVITATION` without adding membership

### Requirement: Platform-Assigned Department Table Ceiling and Anti-Escalation Enforcement
The system SHALL allow platform super-admins (`is_admin=true`) to configure per-department allowed table ceilings in `department_table_grants` (specifying `table_fqn`, optional `allowed_columns` ceiling, and forced `pii_columns`), and SHALL strictly prevent department admins from creating roles or assigning table/column grants that exceed their department's ceiling.

#### Scenario: Department admin creates a role within the department table ceiling
- **WHEN** platform super-admin grants department `growth` ceiling access to `tianji_bi.ads_google_ads_realtime_daily` with `pii_columns=["customer_name"]`, and the `growth` department admin creates a department-scoped role granting that table
- **THEN** the role is persisted with `dept_id="growth"`, inherits at least the ceiling's `pii_columns`, and can be assigned to `growth` members along with user-level RLS scopes

#### Scenario: Department admin attempting to grant an unauthorized table is blocked
- **WHEN** a non-super-admin department admin attempts to create or update a role granting a table not present in `department_table_grants` for that department, or attempts to edit users/roles outside their department
- **THEN** the system rejects the request with HTTP 403 `DEPARTMENT_CEILING_EXCEEDED` or `DEPARTMENT_SCOPE_FORBIDDEN`

#### Scenario: Department admin cannot remove self as last owner or modify platform super-admins
- **WHEN** a department admin attempts to demote/remove the last `owner` of a department or attempts to disable/grant super-admin status to any user
- **THEN** the system rejects the request with HTTP 400 `LAST_DEPARTMENT_OWNER` or HTTP 403 `ADMIN_REQUIRED`
