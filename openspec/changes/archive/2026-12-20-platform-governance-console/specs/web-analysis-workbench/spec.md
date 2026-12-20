# Spec Delta

## MODIFIED Requirements

### Requirement: Authentication, Pending Approval, and 3-Tab Admin Console Pages
The frontend SHALL provide `/setup` (zero-user cold-start wizard), `/login`, simplified `/register` (email, display name, password, optional invite code with URL `?invite=` prefill), workbench department switching/creation/invite-join controls, and a full modular `/admin` governance console scoped by platform super-admin vs. department-admin privileges.

#### Scenario: Fresh deployment with zero users routes automatically to /setup
- **WHEN** the browser opens `/`, `/login`, or `/register` while `GET /api/v1/auth/setup-status` returns `needs_setup=true`
- **THEN** the UI redirects to `/setup` to initialize the first platform super-admin and optional initial department, then lands directly in the authenticated workbench/console
- **AND** once setup is completed, visiting `/setup` immediately redirects to `/login` or `/`

#### Scenario: Simplified registration and workbench department self-service
- **WHEN** a new user registers at `/register` with email, display name, password (and optional invite code)
- **THEN** the user signs in directly to the workbench without mandatory department selection or waiting on `/pending`
- **AND** the workbench top bar lets any active user create a department (becoming its department admin), join another department by invite code, or switch active department
- **AND** if the user holds zero table grants, the empty workbench displays a clear onboarding card showing their active department and guiding them to request role assignment from their department admin or platform admin

#### Scenario: Super-admin operates the full 6-module governance console at /admin
- **WHEN** an active platform super-admin (`is_admin=true`) opens `/admin`
- **THEN** the console provides full CRUD workflows across six clearly organized navigation modules:
  1. **数据源管理 (Datasources)** — Doris/MySQL connection CRUD, password-safe edit, live connectivity test, and one-click `SemanticDrafter` scan;
  2. **模型配置 (Models)** — Default fallback + 4-role (`Reasoning`/`Fast`/`Judge`/`Embed`) override cards with masked key handling, connectivity test, hot save, and embed-rebuild prompt;
  3. **语义资产 (Semantic Catalog)** — 6-tab visual forms (`表与列`, `认证指标`, `业务术语`, `业务规则`, `问答样例`, `值锚点`), table/metric certification, YAML/JSON dry-run preview import & export, and one-click embedding rebuild;
  4. **部门管理 (Departments)** — Create/manage departments, assign per-department allowed table ceilings, manage members, and generate/revoke invite links;
  5. **用户与角色权限 (Users & RBAC/RLS)** — Full user CRUD (create, edit, enable/disable, reset password, admin toggle), full role CRUD (per-table columns/PII/required RLS/fixed filters), and user role + RLS scope binding;
  6. **合规审计 (Audit)** — Paginated SQL audit logs and execution/token traces

#### Scenario: Department admin accesses scoped department governance without super-admin leakage
- **WHEN** a non-super-admin user who is `owner` or `admin` of one or more departments opens `/admin`
- **THEN** the console opens strictly scoped to their managed department(s), allowing them to generate/revoke invite links, manage department members, and create/edit department-scoped roles and member RLS bindings strictly within their department's allowed table ceiling
- **AND** platform-only tabs (Datasources, Models, Global Semantic Catalog, Platform Audit) are hidden and blocked server-side with HTTP 403
