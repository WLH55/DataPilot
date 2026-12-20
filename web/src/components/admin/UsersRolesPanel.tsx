"use client";

import { useCallback, useEffect, useMemo, useState } from "react";
import {
  AlertCircle,
  Edit3,
  Key,
  Loader2,
  Plus,
  RefreshCw,
  Search,
  Shield,
  Trash2,
  Users,
  X,
} from "lucide-react";
import {
  ColumnCheckboxMatrix,
  ColumnSingleSelect,
  FieldHint,
  SearchableTableSelect,
  ValueAnchorChips,
} from "@/components/admin/pickers";
import { api, ApiError } from "@/lib/api";
import type {
  AdminUserItem,
  AuthUser,
  DatasourceItem,
  RolePolicyItem,
  RoleTableGrantPolicy,
  SemanticTableFull,
  UserRlsScopeInput,
  ValueAnchorItem,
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
  const [datasources, setDatasources] = useState<DatasourceItem[]>([]);
  const [semanticTables, setSemanticTables] = useState<SemanticTableFull[]>([]);
  const [valueAnchors, setValueAnchors] = useState<ValueAnchorItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  // Master-detail role view state
  const [selectedRoleId, setSelectedRoleId] = useState<string | null>(null);
  const [roleGrantSearch, setRoleGrantSearch] = useState("");

  // Role modal matrix state
  const [matrixTableSearch, setMatrixTableSearch] = useState("");
  const [matrixDsFilter, setMatrixDsFilter] = useState("");
  const [matrixActiveTable, setMatrixActiveTable] = useState<string>("");
  const [manualTableInput, setManualTableInput] = useState("");

  // Create user modal
  const [createUserOpen, setCreateUserOpen] = useState(false);
  const [newEmail, setNewEmail] = useState("");
  const [newName, setNewName] = useState("");
  const [newPw, setNewPw] = useState("");
  const [newIsAdmin, setNewIsAdmin] = useState(false);

  // Edit user drawer
  const [editingUser, setEditingUser] = useState<AdminUserItem | null>(null);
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
      const [uRes, rRes, catRes, dsRes] = await Promise.all([
        api.listAdminUsers({ limit: 100 }),
        api.listAdminRoles(),
        api.getSemanticCatalog().catch(() => null),
        api.listDatasources().catch(() => []),
      ]);
      setUsers(uRes.items);
      setRoles(rRes);
      setSelectedRoleId((prev) =>
        prev && rRes.some((item) => item.id === prev) ? prev : (rRes[0]?.id ?? null),
      );
      setDatasources(dsRes);
      if (catRes) {
        setSemanticTables(catRes.tables);
        setValueAnchors(catRes.value_anchors ?? []);
      }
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
        is_admin: newIsAdmin,
      });
      setCreateUserOpen(false);
      setNewEmail("");
      setNewName("");
      setNewPw("");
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
      await api.updateAdminUserPermissions(editingUser.id, {
        role_ids: uRoleIds,
        rls_scopes: scopes,
        is_admin: uIsAdmin,
      });
      onToast(`已更新「${editingUser.display_name}」的角色与 RLS 权限。`);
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
      setRGrants(structuredClone(existing.table_grants));
      setMatrixActiveTable(
        existing.table_grants[0]?.table_fqn ?? semanticTables[0]?.table_fqn ?? "",
      );
    } else {
      setEditingRole(null);
      setRKey("");
      setRName("");
      setRDesc("");
      setRGrants([]);
      setMatrixActiveTable(semanticTables[0]?.table_fqn ?? "");
    }
    setMatrixTableSearch("");
    setMatrixDsFilter("");
    setManualTableInput("");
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
    setMatrixActiveTable(tableFqn);
  }

  function toggleRoleTableGrant(tableFqn: string) {
    const exists = rGrants.some((g) => g.table_fqn === tableFqn);
    if (exists) {
      setRGrants((prev) => prev.filter((g) => g.table_fqn !== tableFqn));
    } else {
      addRoleGrantFromSemantic(tableFqn);
    }
  }

  const semanticByFqn = useMemo(
    () => new Map(semanticTables.map((t) => [t.table_fqn, t])),
    [semanticTables],
  );

  const selectedRole = useMemo(
    () => roles.find((r) => r.id === selectedRoleId) ?? roles[0] ?? null,
    [roles, selectedRoleId],
  );

  const filteredRoleGrants = useMemo(() => {
    const list = selectedRole?.table_grants ?? [];
    const q = roleGrantSearch.trim().toLowerCase();
    if (!q) return list;
    return list.filter((g) => {
      const info = semanticByFqn.get(g.table_fqn);
      return (
        g.table_fqn.toLowerCase().includes(q) ||
        (info?.display_name || "").toLowerCase().includes(q)
      );
    });
  }, [selectedRole, roleGrantSearch, semanticByFqn]);

  const matrixTableList = useMemo(() => {
    const q = matrixTableSearch.trim().toLowerCase();
    const seen = new Set<string>();
    const combined: Array<{ fqn: string; displayName: string; dialect: string; dsId: string }> = [];
    for (const tbl of semanticTables) {
      seen.add(tbl.table_fqn);
      combined.push({
        fqn: tbl.table_fqn,
        displayName: tbl.display_name || tbl.table_fqn,
        dialect: tbl.dialect,
        dsId: tbl.datasource_id,
      });
    }
    for (const g of rGrants) {
      if (!seen.has(g.table_fqn)) {
        seen.add(g.table_fqn);
        combined.push({ fqn: g.table_fqn, displayName: g.table_fqn, dialect: "custom", dsId: "" });
      }
    }
    return combined.filter((item) => {
      if (matrixDsFilter && item.dsId && item.dsId !== matrixDsFilter) return false;
      if (!q) return true;
      return (
        item.fqn.toLowerCase().includes(q) || item.displayName.toLowerCase().includes(q)
      );
    });
  }, [semanticTables, rGrants, matrixTableSearch, matrixDsFilter]);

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
        /* Master-Detail Roles Layout — prevents 29+ tables from overflowing horizontally */
        <div className="grid grid-cols-1 gap-4 lg:grid-cols-[300px_minmax(0,1fr)]">
          {/* Left: Compact Role List */}
          <aside className="dp-card min-w-0 space-y-1.5 rounded-2xl p-3 text-xs">
            <div className="px-2 pb-1 text-[11px] font-semibold text-[var(--text-muted)]">
              选择角色查看授权 ({roles.length})
            </div>
            {roles.map((r) => {
              const active = selectedRole?.id === r.id;
              return (
                <button
                  key={r.id}
                  type="button"
                  onClick={() => {
                    setSelectedRoleId(r.id);
                    setRoleGrantSearch("");
                  }}
                  className={`flex w-full min-w-0 items-start justify-between gap-2 rounded-xl border px-3 py-2.5 text-left transition ${
                    active
                      ? "border-teal-300 bg-[var(--accent-soft)]/70 text-[var(--text-primary)]"
                      : "border-transparent hover:bg-[var(--bg-canvas)]"
                  }`}
                >
                  <div className="min-w-0 flex-1">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span className="truncate font-semibold">{r.display_name}</span>
                      {r.is_system ? (
                        <span className="shrink-0 rounded bg-teal-100/80 px-1 py-0 text-[9px] text-[var(--accent-primary)]">
                          内置
                        </span>
                      ) : null}
                    </div>
                    <div className="mt-0.5 truncate font-mono text-[10px] text-[var(--text-muted)]">
                      {r.role_key}
                    </div>
                  </div>
                  <span className="shrink-0 rounded-full bg-slate-100 px-2 py-0.5 text-[10px] font-medium text-slate-600 tabular-nums">
                    {r.table_grants.length} 表
                  </span>
                </button>
              );
            })}
          </aside>

          {/* Right: Selected Role Detail Pane */}
          <section className="dp-card min-w-0 space-y-3 rounded-2xl p-4 text-xs">
            {selectedRole ? (
              <>
                <div className="flex flex-wrap items-start justify-between gap-3 border-b border-[var(--border-hairline)] pb-3">
                  <div className="min-w-0 flex-1">
                    <div className="flex flex-wrap items-center gap-2">
                      <h3 className="text-sm font-semibold text-[var(--text-primary)]">
                        {selectedRole.display_name}
                      </h3>
                      <span className="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[10px]">
                        {selectedRole.role_key}
                      </span>
                      {selectedRole.is_system ? (
                        <span className="rounded bg-teal-50 px-1.5 py-0.5 text-[10px] text-[var(--accent-primary)]">
                          系统内置
                        </span>
                      ) : null}
                    </div>
                    <p className="mt-0.5 text-[11px] text-[var(--text-muted)]">
                      {selectedRole.description || "暂无角色说明"}
                    </p>
                  </div>
                  <div className="flex shrink-0 items-center gap-2">
                    <button
                      type="button"
                      onClick={() => openRoleModal(selectedRole)}
                      className="inline-flex items-center gap-1 rounded-xl border border-teal-200 bg-[var(--accent-soft)] px-3 py-1.5 text-xs font-medium text-[var(--accent-primary)] hover:bg-teal-100"
                    >
                      <Edit3 className="h-3.5 w-3.5" />
                      <span>编辑表列权限</span>
                    </button>
                    {!selectedRole.is_system ? (
                      <button
                        type="button"
                        onClick={() => void handleDeleteRole(selectedRole)}
                        className="rounded-xl border border-red-200 px-2.5 py-1.5 text-[var(--danger)] hover:bg-red-50"
                        aria-label="删除角色"
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </button>
                    ) : null}
                  </div>
                </div>

                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="relative min-w-[200px] flex-1">
                    <Search className="absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-[var(--text-muted)]" />
                    <input
                      type="text"
                      value={roleGrantSearch}
                      onChange={(e) => setRoleGrantSearch(e.target.value)}
                      placeholder="搜索已授权表的中文名或英文名..."
                      className="w-full rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-canvas)] py-1.5 pl-8 pr-3 text-xs outline-none focus:border-[var(--accent-primary)]"
                    />
                  </div>
                  <span className="shrink-0 text-[11px] text-[var(--text-muted)] tabular-nums">
                    显示 {filteredRoleGrants.length} / {selectedRole.table_grants.length} 张授权表
                  </span>
                </div>

                <div className="max-h-[460px] space-y-2 overflow-y-auto pr-1">
                  {filteredRoleGrants.length === 0 ? (
                    <div className="rounded-xl border border-dashed border-[var(--border-hairline)] p-6 text-center text-[11px] text-[var(--text-muted)]">
                      {selectedRole.table_grants.length === 0
                        ? "该角色尚未配置授权表，点击右上角「编辑表列权限」勾选分配。"
                        : "没有匹配的授权表。"}
                    </div>
                  ) : (
                    filteredRoleGrants.map((g) => {
                      const meta = semanticByFqn.get(g.table_fqn);
                      return (
                        <div
                          key={g.table_fqn}
                          className="min-w-0 rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-canvas)] px-3 py-2"
                        >
                          <div className="flex flex-wrap items-center justify-between gap-2">
                            <div className="min-w-0 flex-1">
                              <div className="truncate font-medium text-[var(--text-primary)]">
                                {meta?.display_name || g.table_fqn}
                              </div>
                              {meta?.display_name && meta.display_name !== g.table_fqn ? (
                                <div className="truncate font-mono text-[10px] text-[var(--text-muted)]">
                                  {g.table_fqn}
                                </div>
                              ) : null}
                            </div>
                            <span
                              className={`shrink-0 rounded px-1.5 py-0.5 text-[10px] font-medium ${
                                g.allow_all_rows
                                  ? "bg-[var(--accent-soft)] text-[var(--accent-primary)]"
                                  : "bg-amber-50 text-amber-800"
                              }`}
                            >
                              {g.allow_all_rows
                                ? "全行"
                                : `必填RLS: ${g.required_rls_columns.join(", ") || "无"}`}
                            </span>
                          </div>
                          <div className="mt-1 flex flex-wrap gap-x-3 gap-y-0.5 text-[10px] text-[var(--text-secondary)] tabular-nums">
                            <span>允许列：{g.allowed_columns.length}</span>
                            <span>PII 脱敏列：{g.pii_columns.length}</span>
                          </div>
                        </div>
                      );
                    })
                  )}
                </div>
              </>
            ) : (
              <div className="py-10 text-center text-[var(--text-muted)]">暂无角色</div>
            )}
          </section>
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
              {uScopes.map((s, idx) => {
                const targetCols =
                  s.table_fqn === "*" ? [] : (semanticByFqn.get(s.table_fqn)?.columns ?? []);
                return (
                  <div
                    key={idx}
                    className="space-y-1.5 rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-canvas)] p-2.5"
                  >
                    <div className="grid grid-cols-1 gap-2 sm:grid-cols-12 sm:items-center">
                      <div className="sm:col-span-5">
                        <SearchableTableSelect
                          tables={semanticTables}
                          value={s.table_fqn}
                          allowWildcard
                          wildcardLabel="全部授权表 (*)"
                          onChange={(fqn) =>
                            setUScopes((prev) =>
                              prev.map((row, i) => (i === idx ? { ...row, table_fqn: fqn } : row)),
                            )
                          }
                          ariaLabel={`RLS 数据表 #${idx + 1}`}
                        />
                      </div>
                      <div className="sm:col-span-4">
                        <ColumnSingleSelect
                          columns={targetCols}
                          value={s.column_name}
                          allowWildcard={s.allow_all_rows}
                          wildcardLabel="全部列 (*)"
                          placeholder="选择过滤列名..."
                          onChange={(col) =>
                            setUScopes((prev) =>
                              prev.map((row, i) =>
                                i === idx ? { ...row, column_name: col } : row,
                              ),
                            )
                          }
                          ariaLabel={`RLS 列名 #${idx + 1}`}
                        />
                      </div>
                      <div className="flex items-center justify-between gap-2 sm:col-span-3">
                        <label className="flex items-center gap-1 text-[11px]">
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
                          className="text-[var(--danger)] hover:underline"
                          aria-label="删除此 RLS 条件"
                        >
                          <X className="h-3.5 w-3.5" />
                        </button>
                      </div>
                    </div>
                    {!s.allow_all_rows ? (
                      <div>
                        <input
                          value={s.valuesText}
                          onChange={(e) =>
                            setUScopes((prev) =>
                              prev.map((row, i) =>
                                i === idx ? { ...row, valuesText: e.target.value } : row,
                              ),
                            )
                          }
                          placeholder="允许查看的值（多个用逗号分隔，例如：US, UK 或 5）"
                          className="w-full rounded-lg border border-[var(--border-hairline)] bg-white px-2.5 py-1.5 font-mono text-[11px]"
                        />
                        <ValueAnchorChips
                          anchors={valueAnchors}
                          tableFqn={s.table_fqn}
                          columnName={s.column_name}
                          currentValuesText={s.valuesText}
                          onPickValue={(rawVal) =>
                            setUScopes((prev) =>
                              prev.map((row, i) => {
                                if (i !== idx) return row;
                                const list = row.valuesText
                                  .split(/[,，]/)
                                  .map((v) => v.trim())
                                  .filter(Boolean);
                                const next = list.includes(rawVal)
                                  ? list.filter((v) => v !== rawVal)
                                  : [...list, rawVal];
                                return { ...row, valuesText: next.join(", ") };
                              }),
                            )
                          }
                        />
                      </div>
                    ) : null}
                  </div>
                );
              })}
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
                保存权限
              </button>
            </div>
          </form>
        </div>
      ) : null}

      {/* Wide Two-Pane Role Permission Matrix Modal */}
      {roleModalOpen ? (
        <div
          role="dialog"
          aria-modal="true"
          aria-label={editingRole ? `编辑角色：${editingRole.display_name}` : "新建 RBAC 角色"}
          className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/40 p-4"
          onClick={() => setRoleModalOpen(false)}
        >
          <form
            onSubmit={handleSaveRole}
            onClick={(e) => e.stopPropagation()}
            className="dp-popover flex max-h-[92vh] w-full max-w-5xl flex-col overflow-hidden rounded-2xl text-xs"
          >
            <div className="flex items-center justify-between border-b border-[var(--border-hairline)] px-5 py-3">
              <h3 className="text-sm font-semibold">
                {editingRole ? `编辑角色权限：${editingRole.display_name}` : "新建 RBAC 角色"}
              </h3>
              <button type="button" onClick={() => setRoleModalOpen(false)}>
                <X className="h-4 w-4" />
              </button>
            </div>

            <div className="space-y-3 overflow-y-auto px-5 py-4">
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
                {!editingRole ? (
                  <div>
                    <FieldHint label="角色英文标识" hint="唯一 key，如 realtime_analyst" />
                    <input
                      required
                      value={rKey}
                      onChange={(e) => setRKey(e.target.value)}
                      placeholder="realtime_analyst"
                      className="mt-1 w-full rounded-xl border border-[var(--border-hairline)] px-3 py-1.5 font-mono"
                    />
                  </div>
                ) : null}
                <div>
                  <FieldHint label="角色中文名称" />
                  <input
                    required
                    value={rName}
                    onChange={(e) => setRName(e.target.value)}
                    placeholder="例如：实时看板分析师"
                    className="mt-1 w-full rounded-xl border border-[var(--border-hairline)] px-3 py-1.5"
                  />
                </div>
                <div className={editingRole ? "sm:col-span-2" : ""}>
                  <FieldHint label="职责说明" optional />
                  <input
                    value={rDesc}
                    onChange={(e) => setRDesc(e.target.value)}
                    placeholder="简述该角色可分析的业务范围"
                    className="mt-1 w-full rounded-xl border border-[var(--border-hairline)] px-3 py-1.5"
                  />
                </div>
              </div>

              <div className="grid min-h-[380px] grid-cols-1 gap-4 md:grid-cols-[300px_minmax(0,1fr)]">
                {/* Left pane: searchable table checklist */}
                <div className="flex min-w-0 flex-col rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-canvas)] p-2.5">
                  <div className="mb-2 flex items-center justify-between gap-2">
                    <span className="font-semibold text-[var(--text-primary)]">
                      1. 勾选授权表 ({rGrants.length})
                    </span>
                    <button
                      type="button"
                      onClick={() => {
                        semanticTables.forEach((t) => {
                          if (!rGrants.some((g) => g.table_fqn === t.table_fqn)) {
                            addRoleGrantFromSemantic(t.table_fqn);
                          }
                        });
                      }}
                      className="text-[11px] text-[var(--accent-primary)] hover:underline"
                    >
                      全选语义表
                    </button>
                  </div>
                  <div className="mb-2 flex gap-1.5">
                    <select
                      value={matrixDsFilter}
                      onChange={(e) => setMatrixDsFilter(e.target.value)}
                      className="w-24 shrink-0 rounded-lg border border-[var(--border-hairline)] bg-white px-1.5 py-1 text-[10px]"
                    >
                      <option value="">全部库</option>
                      {datasources.map((d) => (
                        <option key={d.id} value={d.id}>
                          {d.dialect.toUpperCase()}
                        </option>
                      ))}
                    </select>
                    <input
                      type="text"
                      value={matrixTableSearch}
                      onChange={(e) => setMatrixTableSearch(e.target.value)}
                      placeholder="搜索表名..."
                      className="min-w-0 flex-1 rounded-lg border border-[var(--border-hairline)] bg-white px-2 py-1 text-[11px]"
                    />
                  </div>
                  <div className="max-h-72 flex-1 space-y-1 overflow-y-auto pr-1">
                    {matrixTableList.map((item) => {
                      const checked = rGrants.some((g) => g.table_fqn === item.fqn);
                      const isActive = matrixActiveTable === item.fqn;
                      return (
                        <div
                          key={item.fqn}
                          className={`flex items-center gap-2 rounded-lg border px-2 py-1.5 ${
                            isActive
                              ? "border-teal-300 bg-[var(--accent-soft)]/70"
                              : "border-transparent bg-white/70 hover:bg-white"
                          }`}
                        >
                          <input
                            type="checkbox"
                            checked={checked}
                            aria-label={`授权表 ${item.fqn}`}
                            onChange={() => toggleRoleTableGrant(item.fqn)}
                          />
                          <button
                            type="button"
                            onClick={() => setMatrixActiveTable(item.fqn)}
                            className="min-w-0 flex-1 text-left"
                          >
                            <div className="truncate font-medium text-[var(--text-primary)]">
                              {item.displayName}
                            </div>
                            <div className="truncate font-mono text-[10px] text-[var(--text-muted)]">
                              {item.fqn}
                            </div>
                          </button>
                        </div>
                      );
                    })}
                  </div>
                  <div className="mt-2 flex items-center gap-1 border-t border-[var(--border-hairline)] pt-2">
                    <input
                      type="text"
                      value={manualTableInput}
                      onChange={(e) => setManualTableInput(e.target.value)}
                      placeholder="手动加未录入表..."
                      className="min-w-0 flex-1 rounded-lg border border-[var(--border-hairline)] bg-white px-2 py-1 font-mono text-[10px]"
                    />
                    <button
                      type="button"
                      onClick={() => {
                        const clean = manualTableInput.trim();
                        if (!clean) return;
                        addRoleGrantFromSemantic(clean);
                        setManualTableInput("");
                      }}
                      className="shrink-0 rounded-lg border border-[var(--border-hairline)] bg-white px-2 py-1 text-[10px] text-[var(--accent-primary)] hover:bg-[var(--accent-soft)]"
                    >
                      添加
                    </button>
                  </div>
                </div>

                {/* Right pane: column checkbox matrix for selected table */}
                <div className="min-w-0 space-y-3 rounded-xl border border-[var(--border-hairline)] bg-white p-3.5">
                  {(() => {
                    const activeGrant = rGrants.find((g) => g.table_fqn === matrixActiveTable);
                    const activeMeta = semanticByFqn.get(matrixActiveTable);
                    if (!matrixActiveTable) {
                      return (
                        <div className="py-12 text-center text-[var(--text-muted)]">
                          请在左侧点击或勾选一张表，以配置列级权限。
                        </div>
                      );
                    }
                    if (!activeGrant) {
                      return (
                        <div className="space-y-2 py-10 text-center">
                          <div className="font-semibold text-[var(--text-primary)]">
                            {activeMeta?.display_name || matrixActiveTable}
                          </div>
                          <div className="font-mono text-[11px] text-[var(--text-muted)]">
                            {matrixActiveTable}
                          </div>
                          <button
                            type="button"
                            onClick={() => addRoleGrantFromSemantic(matrixActiveTable)}
                            className="mt-2 rounded-xl bg-[var(--accent-primary)] px-4 py-1.5 text-white"
                          >
                            将该表加入此角色授权
                          </button>
                        </div>
                      );
                    }
                    const cols = activeMeta?.columns ?? [];
                    const updateActive = (patch: Partial<RoleTableGrantPolicy>) => {
                      setRGrants((prev) =>
                        prev.map((row) =>
                          row.table_fqn === activeGrant.table_fqn ? { ...row, ...patch } : row,
                        ),
                      );
                    };
                    return (
                      <>
                        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--border-hairline)] pb-2">
                          <div className="min-w-0">
                            <div className="truncate text-sm font-semibold text-[var(--text-primary)]">
                              2. 列权限矩阵：{activeMeta?.display_name || activeGrant.table_fqn}
                            </div>
                            <div className="truncate font-mono text-[10px] text-[var(--text-muted)]">
                              {activeGrant.table_fqn}
                            </div>
                          </div>
                          <label className="flex shrink-0 items-center gap-1.5 rounded-lg bg-[var(--bg-canvas)] px-2.5 py-1 text-[11px] font-medium">
                            <input
                              type="checkbox"
                              checked={activeGrant.allow_all_rows}
                              onChange={(e) => updateActive({ allow_all_rows: e.target.checked })}
                            />
                            <span>允许查该表全行（免 RLS）</span>
                          </label>
                        </div>

                        <ColumnCheckboxMatrix
                          columns={cols}
                          selected={activeGrant.allowed_columns}
                          onChange={(next) => updateActive({ allowed_columns: next })}
                          lockForbidden
                          label="允许查询列（禁查列已锁定不可勾选）"
                        />

                        <div className="grid grid-cols-1 gap-3 lg:grid-cols-2">
                          <ColumnCheckboxMatrix
                            columns={cols.filter((c) => !c.is_forbidden)}
                            selected={activeGrant.pii_columns}
                            onChange={(next) => updateActive({ pii_columns: next })}
                            compact
                            label="PII 脱敏列"
                          />
                          <ColumnCheckboxMatrix
                            columns={cols.filter((c) => !c.is_forbidden)}
                            selected={activeGrant.required_rls_columns}
                            onChange={(next) => updateActive({ required_rls_columns: next })}
                            compact
                            label="必填 RLS 过滤列"
                          />
                        </div>
                      </>
                    );
                  })()}
                </div>
              </div>
            </div>

            <div className="flex justify-end gap-2 border-t border-[var(--border-hairline)] bg-[var(--bg-canvas)] px-5 py-3">
              <button
                type="button"
                onClick={() => setRoleModalOpen(false)}
                className="rounded-xl border border-[var(--border-hairline)] bg-white px-3.5 py-1.5"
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
