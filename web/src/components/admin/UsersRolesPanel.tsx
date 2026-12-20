"use client";

import { useCallback, useEffect, useState } from "react";
import {
  AlertCircle,
  Edit3,
  Key,
  Loader2,
  Plus,
  RefreshCw,
  Shield,
  Trash2,
  Users,
  X,
} from "lucide-react";
import { api, ApiError } from "@/lib/api";
import type {
  AdminUserItem,
  AuthUser,
  RolePolicyItem,
  RoleTableGrantPolicy,
  SemanticTableFull,
  UserRlsScopeInput,
} from "@/lib/types";

interface UsersRolesPanelProps {
  currentUser: AuthUser;
  onToast: (msg: string) => void;
}

interface EditableScopeRow {
  table_fqn: string;
  column_name: string;
  op: "eq" | "in";
  valuesText: string;
  allow_all_rows: boolean;
}

export function UsersRolesPanel({ currentUser, onToast }: UsersRolesPanelProps) {
  const [subTab, setSubTab] = useState<"users" | "roles">("users");
  const [users, setUsers] = useState<AdminUserItem[]>([]);
  const [roles, setRoles] = useState<RolePolicyItem[]>([]);
  const [semanticTables, setSemanticTables] = useState<SemanticTableFull[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  // Create user modal
  const [createUserOpen, setCreateUserOpen] = useState(false);
  const [newEmail, setNewEmail] = useState("");
  const [newName, setNewName] = useState("");
  const [newPw, setNewPw] = useState("");
  const [newDept, setNewDept] = useState("");
  const [newIsAdmin, setNewIsAdmin] = useState(false);

  // Edit user drawer
  const [editingUser, setEditingUser] = useState<AdminUserItem | null>(null);
  const [uDept, setUDept] = useState("");
  const [uRoleIds, setURoleIds] = useState<string[]>([]);
  const [uIsAdmin, setUIsAdmin] = useState(false);
  const [uScopes, setUScopes] = useState<EditableScopeRow[]>([]);
  const [resetPwText, setResetPwText] = useState("");

  // Role modal
  const [roleModalOpen, setRoleModalOpen] = useState(false);
  const [editingRole, setEditingRole] = useState<RolePolicyItem | null>(null);
  const [rKey, setRKey] = useState("");
  const [rName, setRName] = useState("");
  const [rDesc, setRDesc] = useState("");
  const [rGrants, setRGrants] = useState<RoleTableGrantPolicy[]>([]);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [uRes, rRes, catRes] = await Promise.all([
        api.listAdminUsers({ limit: 100 }),
        api.listAdminRoles(),
        api.getSemanticCatalog().catch(() => null),
      ]);
      setUsers(uRes.items);
      setRoles(rRes);
      if (catRes) setSemanticTables(catRes.tables);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "加载用户与角色数据失败。");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  function openEditUser(u: AdminUserItem) {
    setEditingUser(u);
    setUDept(u.dept_id || u.requested_dept || "");
    setURoleIds(u.role_ids ?? []);
    setUIsAdmin(u.is_admin);
    setResetPwText("");
    setUScopes(
      (u.rls_scopes ?? []).map((s) => ({
        table_fqn: s.table_fqn || "*",
        column_name: s.column_name || "",
        op: s.op === "in" ? "in" : "eq",
        valuesText: (s.values ?? []).map(String).join(", "),
        allow_all_rows: Boolean(s.allow_all_rows),
      })),
    );
  }

  function serializeScopes(rows: EditableScopeRow[]): UserRlsScopeInput[] {
    const out: UserRlsScopeInput[] = [];
    for (const row of rows) {
      if (row.allow_all_rows) {
        out.push({
          table_fqn: row.table_fqn.trim() || "*",
          column_name: row.column_name.trim() || "*",
          op: "eq",
          values: [],
          allow_all_rows: true,
        });
        continue;
      }
      const vals = row.valuesText
        .split(/[,，]/)
        .map((s) => s.trim())
        .filter(Boolean);
      if (row.column_name.trim() && vals.length > 0) {
        out.push({
          table_fqn: row.table_fqn.trim() || "*",
          column_name: row.column_name.trim(),
          op: vals.length > 1 ? "in" : row.op,
          values: vals,
          allow_all_rows: false,
        });
      }
    }
    return out;
  }

  async function handleCreateUser(e: React.FormEvent<HTMLFormElement>) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await api.createAdminUser({
        email: newEmail.trim(),
        display_name: newName.trim(),
        password: newPw,
        dept_id: newDept.trim(),
        is_admin: newIsAdmin,
      });
      setCreateUserOpen(false);
      setNewEmail("");
      setNewName("");
      setNewPw("");
      setNewDept("");
      setNewIsAdmin(false);
      onToast("用户已创建并激活。");
      await load();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "创建用户失败。");
    } finally {
      setBusy(false);
    }
  }

  async function handleSaveUser(e: React.FormEvent<HTMLFormElement>) {
    e.preventDefault();
    if (!editingUser) return;
    setBusy(true);
    setError(null);
    try {
      const scopes = serializeScopes(uScopes);
      if (editingUser.status === "pending_approval") {
        await api.approveAdminUser(editingUser.id, {
          dept_id: uDept.trim() || "default",
          role_ids: uRoleIds,
          rls_scopes: scopes,
          is_admin: uIsAdmin,
        });
        onToast(`已审批通过「${editingUser.display_name}」。`);
      } else {
        await api.updateAdminUserPermissions(editingUser.id, {
          dept_id: uDept.trim(),
          role_ids: uRoleIds,
          rls_scopes: scopes,
          is_admin: uIsAdmin,
        });
        onToast(`已更新「${editingUser.display_name}」的角色与 RLS 权限。`);
      }
      setEditingUser(null);
      await load();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "保存用户权限失败。");
    } finally {
      setBusy(false);
    }
  }

  async function handleResetPassword() {
    if (!editingUser || resetPwText.length < 8) {
      setError("新密码至少需要 8 位字符。");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      await api.resetAdminUserPassword(editingUser.id, resetPwText);
      setResetPwText("");
      onToast(`已重置「${editingUser.display_name}」的密码并强制下线其旧会话。`);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "重置密码失败。");
    } finally {
      setBusy(false);
    }
  }

  async function handleToggleStatus(u: AdminUserItem) {
    const next = u.status === "disabled" ? "active" : "disabled";
    try {
      await api.updateAdminUserStatus(u.id, { status: next });
      onToast(`账号「${u.display_name}」已${next === "active" ? "启用" : "禁用"}。`);
      await load();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "更新状态失败。");
    }
  }

  function openRoleModal(existing?: RolePolicyItem) {
    if (existing) {
      setEditingRole(existing);
      setRKey(existing.role_key);
      setRName(existing.display_name);
      setRDesc(existing.description);
      setRGrants(existing.table_grants);
    } else {
      setEditingRole(null);
      setRKey("");
      setRName("");
      setRDesc("");
      setRGrants([]);
    }
    setRoleModalOpen(true);
  }

  function addRoleGrantFromSemantic(tableFqn: string) {
    const tbl = semanticTables.find((t) => t.table_fqn === tableFqn);
    const allowedCols = tbl
      ? tbl.columns.filter((c) => !c.is_forbidden).map((c) => c.column_name)
      : [];
    const piiCols = tbl ? tbl.columns.filter((c) => c.is_pii).map((c) => c.column_name) : [];
    setRGrants((prev) => [
      ...prev.filter((g) => g.table_fqn !== tableFqn),
      {
        table_fqn: tableFqn,
        allowed_columns: allowedCols,
        pii_columns: piiCols,
        required_rls_columns: [],
        fixed_row_filters: [],
        allow_all_rows: true,
      },
    ]);
  }

  async function handleSaveRole(e: React.FormEvent<HTMLFormElement>) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      if (editingRole) {
        await api.updateAdminRole(editingRole.id, {
          display_name: rName.trim(),
          description: rDesc.trim(),
          table_grants: rGrants,
        });
        onToast(`角色「${rName.trim()}」已更新，权限实时生效。`);
      } else {
        await api.createAdminRole({
          role_key: rKey.trim(),
          display_name: rName.trim(),
          description: rDesc.trim(),
          table_grants: rGrants,
        });
        onToast(`角色「${rName.trim()}」已创建。`);
      }
      setRoleModalOpen(false);
      await load();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "保存角色失败。");
    } finally {
      setBusy(false);
    }
  }

  async function handleDeleteRole(r: RolePolicyItem) {
    if (!window.confirm(`确认删除角色「${r.display_name}」？`)) return;
    try {
      await api.deleteAdminRole(r.id);
      onToast(`角色「${r.display_name}」已删除。`);
      await load();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "删除角色失败。");
    }
  }

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={() => setSubTab("users")}
            className={`inline-flex items-center gap-1.5 rounded-xl px-3.5 py-1.5 text-xs font-medium ${
              subTab === "users"
                ? "bg-[var(--accent-primary)] text-white"
                : "border border-[var(--border-hairline)] bg-[var(--bg-surface)] text-[var(--text-secondary)]"
            }`}
          >
            <Users className="h-3.5 w-3.5" />
            <span>用户与绑定关系 ({users.length})</span>
          </button>
          <button
            type="button"
            onClick={() => setSubTab("roles")}
            className={`inline-flex items-center gap-1.5 rounded-xl px-3.5 py-1.5 text-xs font-medium ${
              subTab === "roles"
                ? "bg-[var(--accent-primary)] text-white"
                : "border border-[var(--border-hairline)] bg-[var(--bg-surface)] text-[var(--text-secondary)]"
            }`}
          >
            <Shield className="h-3.5 w-3.5" />
            <span>角色与表列权限 ({roles.length})</span>
          </button>
        </div>

        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={() => void load()}
            className="inline-flex items-center gap-1 rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3 py-1.5 text-xs text-[var(--text-secondary)]"
          >
            <RefreshCw className="h-3.5 w-3.5" />
            <span>刷新</span>
          </button>
          {subTab === "users" ? (
            <button
              type="button"
              onClick={() => setCreateUserOpen(true)}
              className="inline-flex items-center gap-1 rounded-xl bg-[var(--accent-primary)] px-3.5 py-1.5 text-xs font-medium text-white"
            >
              <Plus className="h-3.5 w-3.5" />
              <span>新建用户</span>
            </button>
          ) : (
            <button
              type="button"
              onClick={() => openRoleModal()}
              className="inline-flex items-center gap-1 rounded-xl bg-[var(--accent-primary)] px-3.5 py-1.5 text-xs font-medium text-white"
            >
              <Plus className="h-3.5 w-3.5" />
              <span>新建角色</span>
            </button>
          )}
        </div>
      </div>

      {error ? (
        <div className="flex items-center gap-2 rounded-xl border border-red-200 bg-[var(--danger-bg)] px-3.5 py-2.5 text-xs text-red-800">
          <AlertCircle className="h-4 w-4 text-[var(--danger)]" />
          <span>{error}</span>
        </div>
      ) : null}

      {loading ? (
        <div className="flex items-center justify-center py-12 text-xs text-[var(--text-muted)]">
          <Loader2 className="mr-2 h-4 w-4 animate-spin text-[var(--accent-primary)]" />
          <span>加载中...</span>
        </div>
      ) : subTab === "users" ? (
        <div className="dp-card overflow-hidden rounded-2xl">
          <div className="overflow-x-auto">
            <table className="w-full text-left text-xs">
              <thead className="border-b border-[var(--border-hairline)] bg-[var(--bg-canvas)] text-[11px] text-[var(--text-muted)]">
                <tr>
                  <th className="px-4 py-2.5">账号</th>
                  <th className="px-4 py-2.5">状态 / 部门</th>
                  <th className="px-4 py-2.5">已绑角色</th>
                  <th className="px-4 py-2.5">行级 RLS</th>
                  <th className="px-4 py-2.5">操作</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[var(--border-hairline)]">
                {users.map((u) => (
                  <tr key={u.id} className="hover:bg-[var(--bg-canvas)]/50">
                    <td className="px-4 py-2.5">
                      <div className="flex items-center gap-1.5 font-medium text-[var(--text-primary)]">
                        <span>{u.display_name}</span>
                        {u.is_admin ? (
                          <span className="rounded bg-teal-50 px-1.5 py-0.5 text-[10px] text-[var(--accent-primary)]">
                            超管
                          </span>
                        ) : null}
                      </div>
                      <div className="font-mono text-[11px] text-[var(--text-muted)]">{u.email}</div>
                    </td>
                    <td className="px-4 py-2.5">
                      <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[10px]">{u.status}</span>
                      <span className="ml-1.5 font-mono text-[11px] text-[var(--text-secondary)]">
                        {u.dept_id || "未分配"}
                      </span>
                    </td>
                    <td className="px-4 py-2.5 font-mono text-[11px]">
                      {u.roles.join(", ") || "无角色"}
                    </td>
                    <td className="px-4 py-2.5 font-mono text-[11px]">
                      {u.rls_scopes.length === 0
                        ? "—"
                        : u.rls_scopes
                            .map((s) =>
                              s.allow_all_rows
                                ? `${s.table_fqn}:ALL`
                                : `${s.column_name} ${s.op} [${s.values.join(",")}]`,
                            )
                            .join("; ")}
                    </td>
                    <td className="px-4 py-2.5">
                      <div className="flex items-center gap-2">
                        <button
                          type="button"
                          onClick={() => openEditUser(u)}
                          className="text-[var(--accent-primary)] hover:underline"
                        >
                          配置权限
                        </button>
                        {u.id !== currentUser.id ? (
                          <button
                            type="button"
                            onClick={() => void handleToggleStatus(u)}
                            className="text-[var(--text-secondary)] hover:underline"
                          >
                            {u.status === "disabled" ? "启用" : "禁用"}
                          </button>
                        ) : null}
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      ) : (
        <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
          {roles.map((r) => (
            <div key={r.id} className="dp-card rounded-2xl p-4 text-xs">
              <div className="flex items-start justify-between gap-2">
                <div>
                  <div className="flex items-center gap-2">
                    <span className="text-sm font-semibold text-[var(--text-primary)]">
                      {r.display_name}
                    </span>
                    <span className="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[10px]">
                      {r.role_key}
                    </span>
                    {r.is_system ? (
                      <span className="rounded bg-teal-50 px-1.5 py-0.5 text-[10px] text-[var(--accent-primary)]">
                        系统内置
                      </span>
                    ) : null}
                    {r.dept_id ? (
                      <span className="rounded bg-amber-50 px-1.5 py-0.5 font-mono text-[10px] text-amber-800">
                        部门:{r.dept_id}
                      </span>
                    ) : null}
                  </div>
                  <p className="mt-0.5 text-[11px] text-[var(--text-muted)]">{r.description}</p>
                </div>
                <div className="flex items-center gap-2">
                  <button
                    type="button"
                    onClick={() => openRoleModal(r)}
                    className="inline-flex items-center gap-1 text-[var(--accent-primary)] hover:underline"
                  >
                    <Edit3 className="h-3.5 w-3.5" />
                    <span>编辑表列</span>
                  </button>
                  {!r.is_system ? (
                    <button
                      type="button"
                      onClick={() => void handleDeleteRole(r)}
                      className="text-[var(--danger)] hover:underline"
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                    </button>
                  ) : null}
                </div>
              </div>

              <div className="mt-3 space-y-1.5 border-t border-[var(--border-hairline)] pt-2.5">
                {r.table_grants.length === 0 ? (
                  <div className="text-[11px] text-[var(--text-muted)]">尚未配置授权表</div>
                ) : (
                  r.table_grants.map((g) => (
                    <div
                      key={g.table_fqn}
                      className="rounded-lg bg-[var(--bg-canvas)] px-2.5 py-1.5 font-mono text-[11px]"
                    >
                      <div className="font-semibold text-[var(--text-primary)]">{g.table_fqn}</div>
                      <div className="mt-0.5 text-[10px] text-[var(--text-muted)]">
                        允许列({g.allowed_columns.length}) · PII({g.pii_columns.length}) ·{" "}
                        {g.allow_all_rows
                          ? "全行"
                          : `必填RLS: ${g.required_rls_columns.join(",") || "无"}`}
                      </div>
                    </div>
                  ))
                )}
              </div>
            </div>
          ))}
        </div>
      )}

      {/* Create User Modal */}
      {createUserOpen ? (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/35 p-4"
          onClick={() => setCreateUserOpen(false)}
        >
          <form
            onSubmit={handleCreateUser}
            onClick={(e) => e.stopPropagation()}
            className="dp-popover w-full max-w-md space-y-3 rounded-2xl p-5 text-xs"
          >
            <div className="flex items-center justify-between border-b border-[var(--border-hairline)] pb-2">
              <h3 className="text-sm font-semibold">直接创建激活用户</h3>
              <button type="button" onClick={() => setCreateUserOpen(false)}>
                <X className="h-4 w-4" />
              </button>
            </div>
            <input
              type="email"
              required
              value={newEmail}
              onChange={(e) => setNewEmail(e.target.value)}
              placeholder="工作邮箱"
              className="w-full rounded-xl border border-[var(--border-hairline)] px-3 py-2"
            />
            <input
              type="text"
              required
              value={newName}
              onChange={(e) => setNewName(e.target.value)}
              placeholder="姓名 / 显示名"
              className="w-full rounded-xl border border-[var(--border-hairline)] px-3 py-2"
            />
            <input
              type="password"
              required
              minLength={8}
              value={newPw}
              onChange={(e) => setNewPw(e.target.value)}
              placeholder="初始密码（至少 8 位）"
              className="w-full rounded-xl border border-[var(--border-hairline)] px-3 py-2"
            />
            <input
              type="text"
              value={newDept}
              onChange={(e) => setNewDept(e.target.value)}
              placeholder="部门标识（可选）"
              className="w-full rounded-xl border border-[var(--border-hairline)] px-3 py-2 font-mono"
            />
            <label className="flex items-center gap-2">
              <input
                type="checkbox"
                checked={newIsAdmin}
                onChange={(e) => setNewIsAdmin(e.target.checked)}
              />
              <span>授予平台超级管理员权限</span>
            </label>
            <div className="flex justify-end gap-2 pt-2">
              <button
                type="button"
                onClick={() => setCreateUserOpen(false)}
                className="rounded-xl border border-[var(--border-hairline)] px-3 py-1.5"
              >
                取消
              </button>
              <button
                type="submit"
                disabled={busy}
                className="rounded-xl bg-[var(--accent-primary)] px-4 py-1.5 font-medium text-white"
              >
                创建用户
              </button>
            </div>
          </form>
        </div>
      ) : null}

      {/* Edit User Modal */}
      {editingUser ? (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/35 p-4"
          onClick={() => setEditingUser(null)}
        >
          <form
            onSubmit={handleSaveUser}
            onClick={(e) => e.stopPropagation()}
            className="dp-popover max-h-[88vh] w-full max-w-xl space-y-3 overflow-y-auto rounded-2xl p-5 text-xs"
          >
            <div className="flex items-center justify-between border-b border-[var(--border-hairline)] pb-2">
              <h3 className="text-sm font-semibold">
                配置用户权限：{editingUser.display_name} ({editingUser.email})
              </h3>
              <button type="button" onClick={() => setEditingUser(null)}>
                <X className="h-4 w-4" />
              </button>
            </div>

            <div>
              <label className="mb-1 block text-[11px] text-[var(--text-muted)]">所属部门 ID</label>
              <input
                value={uDept}
                onChange={(e) => setUDept(e.target.value)}
                className="w-full rounded-xl border border-[var(--border-hairline)] px-3 py-2 font-mono"
              />
            </div>

            <div>
              <label className="mb-1 block text-[11px] text-[var(--text-muted)]">绑定角色</label>
              <div className="grid grid-cols-1 gap-1.5 sm:grid-cols-2">
                {roles.map((r) => (
                  <label
                    key={r.id}
                    className="flex items-center gap-2 rounded-lg border border-[var(--border-hairline)] px-2.5 py-1.5"
                  >
                    <input
                      type="checkbox"
                      checked={uRoleIds.includes(r.id)}
                      onChange={(e) =>
                        setURoleIds((prev) =>
                          e.target.checked ? [...prev, r.id] : prev.filter((id) => id !== r.id),
                        )
                      }
                    />
                    <span className="truncate">{r.display_name}</span>
                  </label>
                ))}
              </div>
            </div>

            <div className="space-y-2">
              <div className="flex items-center justify-between">
                <span className="text-[11px] font-medium text-[var(--text-secondary)]">
                  用户级行权限范围 (RLS)
                </span>
                <button
                  type="button"
                  onClick={() =>
                    setUScopes((prev) => [
                      ...prev,
                      {
                        table_fqn: "*",
                        column_name: "country_code",
                        op: "eq",
                        valuesText: "US",
                        allow_all_rows: false,
                      },
                    ])
                  }
                  className="text-[var(--accent-primary)] hover:underline"
                >
                  + 添加 RLS 条件
                </button>
              </div>
              {uScopes.map((s, idx) => (
                <div key={idx} className="grid grid-cols-12 items-center gap-1.5">
                  <input
                    value={s.table_fqn}
                    onChange={(e) =>
                      setUScopes((prev) =>
                        prev.map((row, i) => (i === idx ? { ...row, table_fqn: e.target.value } : row)),
                      )
                    }
                    placeholder="表名或*"
                    className="col-span-3 rounded-lg border border-[var(--border-hairline)] px-2 py-1 font-mono"
                  />
                  <input
                    value={s.column_name}
                    onChange={(e) =>
                      setUScopes((prev) =>
                        prev.map((row, i) =>
                          i === idx ? { ...row, column_name: e.target.value } : row,
                        ),
                      )
                    }
                    placeholder="列名或*"
                    className="col-span-3 rounded-lg border border-[var(--border-hairline)] px-2 py-1 font-mono"
                  />
                  <input
                    value={s.valuesText}
                    disabled={s.allow_all_rows}
                    onChange={(e) =>
                      setUScopes((prev) =>
                        prev.map((row, i) => (i === idx ? { ...row, valuesText: e.target.value } : row)),
                      )
                    }
                    placeholder="值(逗号分隔)"
                    className="col-span-3 rounded-lg border border-[var(--border-hairline)] px-2 py-1 font-mono disabled:opacity-40"
                  />
                  <label className="col-span-2 flex items-center gap-1 text-[10px]">
                    <input
                      type="checkbox"
                      checked={s.allow_all_rows}
                      onChange={(e) =>
                        setUScopes((prev) =>
                          prev.map((row, i) =>
                            i === idx ? { ...row, allow_all_rows: e.target.checked } : row,
                          ),
                        )
                      }
                    />
                    <span>全行</span>
                  </label>
                  <button
                    type="button"
                    onClick={() => setUScopes((prev) => prev.filter((_, i) => i !== idx))}
                    className="col-span-1 text-[var(--danger)]"
                  >
                    <X className="h-3.5 w-3.5" />
                  </button>
                </div>
              ))}
            </div>

            {editingUser.id !== currentUser.id ? (
              <label className="flex items-center gap-2">
                <input
                  type="checkbox"
                  checked={uIsAdmin}
                  onChange={(e) => setUIsAdmin(e.target.checked)}
                />
                <span>平台超级管理员</span>
              </label>
            ) : null}

            <div className="rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-canvas)] p-3">
              <div className="mb-1.5 flex items-center gap-1 font-medium text-[var(--text-secondary)]">
                <Key className="h-3.5 w-3.5" />
                <span>重置该账号密码（重置后立即下线旧会话）</span>
              </div>
              <div className="flex gap-2">
                <input
                  type="password"
                  value={resetPwText}
                  onChange={(e) => setResetPwText(e.target.value)}
                  placeholder="输入新密码（至少 8 位）"
                  className="flex-1 rounded-lg border border-[var(--border-hairline)] bg-white px-2.5 py-1.5"
                />
                <button
                  type="button"
                  disabled={busy}
                  onClick={() => void handleResetPassword()}
                  className="rounded-lg border border-[var(--border-strong)] bg-white px-3 py-1.5 font-medium hover:bg-[var(--bg-subtle)]"
                >
                  重置密码
                </button>
              </div>
            </div>

            <div className="flex justify-end gap-2 pt-2">
              <button
                type="button"
                onClick={() => setEditingUser(null)}
                className="rounded-xl border border-[var(--border-hairline)] px-3 py-1.5"
              >
                取消
              </button>
              <button
                type="submit"
                disabled={busy}
                className="rounded-xl bg-[var(--accent-primary)] px-4 py-1.5 font-medium text-white"
              >
                {editingUser.status === "pending_approval" ? "审批并保存" : "保存权限"}
              </button>
            </div>
          </form>
        </div>
      ) : null}

      {/* Role CRUD Modal */}
      {roleModalOpen ? (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/35 p-4"
          onClick={() => setRoleModalOpen(false)}
        >
          <form
            onSubmit={handleSaveRole}
            onClick={(e) => e.stopPropagation()}
            className="dp-popover max-h-[88vh] w-full max-w-2xl space-y-3 overflow-y-auto rounded-2xl p-5 text-xs"
          >
            <div className="flex items-center justify-between border-b border-[var(--border-hairline)] pb-2">
              <h3 className="text-sm font-semibold">
                {editingRole ? `编辑角色：${editingRole.display_name}` : "新建 RBAC 角色"}
              </h3>
              <button type="button" onClick={() => setRoleModalOpen(false)}>
                <X className="h-4 w-4" />
              </button>
            </div>

            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              {!editingRole ? (
                <input
                  required
                  value={rKey}
                  onChange={(e) => setRKey(e.target.value)}
                  placeholder="角色英文 key（如 realtime_analyst）"
                  className="rounded-xl border border-[var(--border-hairline)] px-3 py-2 font-mono"
                />
              ) : null}
              <input
                required
                value={rName}
                onChange={(e) => setRName(e.target.value)}
                placeholder="角色名称"
                className="rounded-xl border border-[var(--border-hairline)] px-3 py-2"
              />
            </div>
            <input
              value={rDesc}
              onChange={(e) => setRDesc(e.target.value)}
              placeholder="角色职责说明"
              className="w-full rounded-xl border border-[var(--border-hairline)] px-3 py-2"
            />

            <div className="space-y-2">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="font-semibold">表/列/PII/RLS 授权策略 ({rGrants.length} 张表)</span>
                <div className="flex items-center gap-2">
                  {semanticTables.length > 0 ? (
                    <select
                      defaultValue=""
                      onChange={(e) => {
                        if (e.target.value) {
                          addRoleGrantFromSemantic(e.target.value);
                          e.target.value = "";
                        }
                      }}
                      className="rounded-lg border border-[var(--border-hairline)] px-2 py-1 text-xs"
                    >
                      <option value="">+ 从语义表快速添加...</option>
                      {semanticTables.map((t) => (
                        <option key={t.table_fqn} value={t.table_fqn}>
                          {t.table_fqn}
                        </option>
                      ))}
                    </select>
                  ) : null}
                  {semanticTables.length > 0 ? (
                    <button
                      type="button"
                      onClick={() => {
                        semanticTables.forEach((t) => addRoleGrantFromSemantic(t.table_fqn));
                      }}
                      className="text-[var(--accent-primary)] hover:underline"
                    >
                      一键全选所有语义表
                    </button>
                  ) : null}
                  <button
                    type="button"
                    onClick={() =>
                      setRGrants((prev) => [
                        ...prev,
                        {
                          table_fqn: "",
                          allowed_columns: [],
                          pii_columns: [],
                          required_rls_columns: [],
                          fixed_row_filters: [],
                          allow_all_rows: false,
                        },
                      ])
                    }
                    className="text-[var(--accent-primary)] hover:underline"
                  >
                    + 手动添加行
                  </button>
                </div>
              </div>

              {rGrants.map((g, idx) => (
                <div key={idx} className="space-y-2 rounded-xl border border-[var(--border-hairline)] p-3">
                  <div className="flex items-center justify-between gap-2">
                    <input
                      value={g.table_fqn}
                      onChange={(e) =>
                        setRGrants((prev) =>
                          prev.map((row, i) => (i === idx ? { ...row, table_fqn: e.target.value } : row)),
                        )
                      }
                      placeholder="表全名，如 tianji_bi.ads_google_ads_realtime_daily"
                      className="flex-1 rounded-lg border border-[var(--border-hairline)] px-2.5 py-1 font-mono"
                    />
                    <button
                      type="button"
                      onClick={() => setRGrants((prev) => prev.filter((_, i) => i !== idx))}
                      className="text-[var(--danger)]"
                    >
                      移除
                    </button>
                  </div>
                  <input
                    value={g.allowed_columns.join(", ")}
                    onChange={(e) =>
                      setRGrants((prev) =>
                        prev.map((row, i) =>
                          i === idx
                            ? {
                                ...row,
                                allowed_columns: e.target.value
                                  .split(/[,，\s]+/)
                                  .map((s) => s.trim())
                                  .filter(Boolean),
                              }
                            : row,
                        ),
                      )
                    }
                    placeholder="允许列（逗号分隔）"
                    className="w-full rounded-lg border border-[var(--border-hairline)] px-2.5 py-1 font-mono"
                  />
                  <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                    <input
                      value={g.pii_columns.join(", ")}
                      onChange={(e) =>
                        setRGrants((prev) =>
                          prev.map((row, i) =>
                            i === idx
                              ? {
                                  ...row,
                                  pii_columns: e.target.value
                                    .split(/[,，\s]+/)
                                    .map((s) => s.trim())
                                    .filter(Boolean),
                                }
                              : row,
                          ),
                        )
                      }
                      placeholder="PII 脱敏列（逗号分隔）"
                      className="rounded-lg border border-[var(--border-hairline)] px-2.5 py-1 font-mono"
                    />
                    <input
                      value={g.required_rls_columns.join(", ")}
                      onChange={(e) =>
                        setRGrants((prev) =>
                          prev.map((row, i) =>
                            i === idx
                              ? {
                                  ...row,
                                  required_rls_columns: e.target.value
                                    .split(/[,，\s]+/)
                                    .map((s) => s.trim())
                                    .filter(Boolean),
                                }
                              : row,
                          ),
                        )
                      }
                      placeholder="必填 RLS 列（如 country_code）"
                      className="rounded-lg border border-[var(--border-hairline)] px-2.5 py-1 font-mono"
                    />
                  </div>
                  <label className="flex items-center gap-1.5">
                    <input
                      type="checkbox"
                      checked={g.allow_all_rows}
                      onChange={(e) =>
                        setRGrants((prev) =>
                          prev.map((row, i) =>
                            i === idx ? { ...row, allow_all_rows: e.target.checked } : row,
                          ),
                        )
                      }
                    />
                    <span>允许查该表全行（不强制绑定用户级 RLS）</span>
                  </label>
                </div>
              ))}
            </div>

            <div className="flex justify-end gap-2 pt-2">
              <button
                type="button"
                onClick={() => setRoleModalOpen(false)}
                className="rounded-xl border border-[var(--border-hairline)] px-3 py-1.5"
              >
                取消
              </button>
              <button
                type="submit"
                disabled={busy}
                className="rounded-xl bg-[var(--accent-primary)] px-4 py-1.5 font-medium text-white"
              >
                保存角色
              </button>
            </div>
          </form>
        </div>
      ) : null}
    </div>
  );
}
