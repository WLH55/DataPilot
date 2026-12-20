"use client";

import { useCallback, useEffect, useState } from "react";
import {
  AlertCircle,
  Building2,
  Check,
  Copy,
  KeyRound,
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
  AdminDepartmentItem,
  AuthUser,
  DepartmentInvitationItem,
  DepartmentMemberDetail,
  DepartmentMemberRole,
  DepartmentTableGrantItem,
  RolePolicyItem,
  RoleTableGrantPolicy,
  SemanticTableFull,
} from "@/lib/types";

interface DepartmentsPanelProps {
  currentUser: AuthUser;
  onToast: (msg: string) => void;
}

interface DeptListItem {
  id: string;
  dept_key: string;
  display_name: string;
  description: string;
  member_count?: number;
  table_grant_count?: number;
}

export function DepartmentsPanel({ currentUser, onToast }: DepartmentsPanelProps) {
  const isSuperAdmin = currentUser.is_admin;
  const [depts, setDepts] = useState<DeptListItem[]>([]);
  const [selectedDeptId, setSelectedDeptId] = useState<string>("");
  const [subTab, setSubTab] = useState<"members" | "invites" | "roles" | "ceilings">("members");
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const [members, setMembers] = useState<DepartmentMemberDetail[]>([]);
  const [invites, setInvites] = useState<DepartmentInvitationItem[]>([]);
  const [deptRoles, setDeptRoles] = useState<RolePolicyItem[]>([]);
  const [ceilings, setCeilings] = useState<DepartmentTableGrantItem[]>([]);
  const [allSemanticTables, setAllSemanticTables] = useState<SemanticTableFull[]>([]);

  // Create department form
  const [showCreateDept, setShowCreateDept] = useState(false);
  const [newDeptName, setNewDeptName] = useState("");
  const [newDeptKey, setNewDeptKey] = useState("");
  const [newDeptDesc, setNewDeptDesc] = useState("");

  // Create invite form
  const [inviteMaxUses, setInviteMaxUses] = useState("10");
  const [inviteHours, setInviteHours] = useState("168");
  const [copiedCode, setCopiedCode] = useState<string | null>(null);

  // Ceiling editor (super-admin)
  const [ceilingDraft, setCeilingDraft] = useState<DepartmentTableGrantItem[]>([]);
  const [newCeilingTable, setNewCeilingTable] = useState("");
  const [newCeilingCols, setNewCeilingCols] = useState("");
  const [newCeilingPii, setNewCeilingPii] = useState("");
  const [newCeilingAllCols, setNewCeilingAllCols] = useState(true);

  // Dept role editor
  const [roleModalOpen, setRoleModalOpen] = useState(false);
  const [editingRoleId, setEditingRoleId] = useState<string | null>(null);
  const [roleKey, setRoleKey] = useState("");
  const [roleName, setRoleName] = useState("");
  const [roleDesc, setRoleDesc] = useState("");
  const [roleGrants, setRoleGrants] = useState<RoleTableGrantPolicy[]>([]);

  // Member permission modal
  const [editingMember, setEditingMember] = useState<DepartmentMemberDetail | null>(null);
  const [memberRoleIds, setMemberRoleIds] = useState<string[]>([]);
  const [memberRlsText, setMemberRlsText] = useState("");
  const [busy, setBusy] = useState(false);

  const loadDepts = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      let list: DeptListItem[] = [];
      if (isSuperAdmin) {
        const all: AdminDepartmentItem[] = await api.listAdminDepartments();
        list = all;
        const catalog = await api.getSemanticCatalog().catch(() => null);
        if (catalog) setAllSemanticTables(catalog.tables);
      } else {
        const myDepts = await api.listMyDepartments();
        const managed = myDepts.items.filter(
          (m) => m.member_role === "owner" || m.member_role === "admin",
        );
        list = managed.map((m) => ({
          id: m.dept_id,
          dept_key: m.dept_key,
          display_name: m.display_name,
          description: m.description,
        }));
      }
      setDepts(list);
      setSelectedDeptId((cur) =>
        cur && list.some((d) => d.id === cur) ? cur : (list[0]?.id ?? ""),
      );
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "加载部门列表失败。");
    } finally {
      setLoading(false);
    }
  }, [isSuperAdmin]);

  const loadSelectedDeptDetail = useCallback(async (deptId: string) => {
    if (!deptId) return;
    setError(null);
    try {
      const [mList, invList, rList, cList] = await Promise.all([
        api.listDepartmentMembers(deptId),
        api.listDepartmentInvitations(deptId),
        api.listDepartmentRoles(deptId),
        isSuperAdmin
          ? api.getAdminDepartmentTableGrants(deptId)
          : api.listDepartmentTableGrants(deptId),
      ]);
      setMembers(mList);
      setInvites(invList);
      setDeptRoles(rList);
      setCeilings(cList);
      setCeilingDraft(cList);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "加载部门详情失败。");
    }
  }, [isSuperAdmin]);

  useEffect(() => {
    void loadDepts();
  }, [loadDepts]);

  useEffect(() => {
    if (selectedDeptId) {
      void loadSelectedDeptDetail(selectedDeptId);
    }
  }, [selectedDeptId, loadSelectedDeptDetail]);

  async function handleCreateDept(e: React.FormEvent<HTMLFormElement>) {
    e.preventDefault();
    if (!newDeptName.trim()) return;
    setBusy(true);
    setError(null);
    try {
      const created = await api.createDepartment({
        display_name: newDeptName.trim(),
        dept_key: newDeptKey.trim() || null,
        description: newDeptDesc.trim(),
      });
      setNewDeptName("");
      setNewDeptKey("");
      setNewDeptDesc("");
      setShowCreateDept(false);
      onToast(`部门「${created.display_name}」已创建。`);
      await loadDepts();
      setSelectedDeptId(created.id);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "创建部门失败。");
    } finally {
      setBusy(false);
    }
  }

  async function handleCreateInvite() {
    if (!selectedDeptId) return;
    setBusy(true);
    setError(null);
    try {
      await api.createDepartmentInvitation(selectedDeptId, {
        max_uses: inviteMaxUses.trim() ? Number(inviteMaxUses) : null,
        expires_in_hours: inviteHours.trim() ? Number(inviteHours) : null,
      });
      onToast("部门邀请链接已生成。");
      await loadSelectedDeptDetail(selectedDeptId);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "生成邀请失败。");
    } finally {
      setBusy(false);
    }
  }

  async function handleRevokeInvite(invId: string) {
    if (!selectedDeptId) return;
    try {
      await api.revokeDepartmentInvitation(selectedDeptId, invId);
      onToast("邀请码已吊销。");
      await loadSelectedDeptDetail(selectedDeptId);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "吊销失败。");
    }
  }

  function copyInviteLink(code: string) {
    const origin = typeof window !== "undefined" ? window.location.origin : "";
    const url = `${origin}/register?invite=${encodeURIComponent(code)}`;
    if (typeof navigator !== "undefined" && navigator.clipboard) {
      void navigator.clipboard.writeText(url);
    }
    setCopiedCode(code);
    onToast("已复制完整注册邀请链接。");
    setTimeout(() => setCopiedCode(null), 2000);
  }

  async function handleMemberRoleChange(userId: string, role: DepartmentMemberRole) {
    if (!selectedDeptId) return;
    try {
      await api.updateDepartmentMemberRole(selectedDeptId, userId, role);
      onToast("成员部门身份已更新。");
      await loadSelectedDeptDetail(selectedDeptId);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "修改成员身份失败。");
    }
  }

  async function handleRemoveMember(m: DepartmentMemberDetail) {
    if (!selectedDeptId) return;
    if (!window.confirm(`确认将「${m.display_name}」移出本部门？`)) return;
    try {
      await api.removeDepartmentMember(selectedDeptId, m.user_id);
      onToast(`已将「${m.display_name}」移出部门。`);
      await loadSelectedDeptDetail(selectedDeptId);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "移除成员失败。");
    }
  }

  function addCeilingRow() {
    const tbl = newCeilingTable.trim().toLowerCase();
    if (!tbl) return;
    const cols = newCeilingCols
      .split(/[,，\s]+/)
      .map((s) => s.trim().toLowerCase())
      .filter(Boolean);
    const pii = newCeilingPii
      .split(/[,，\s]+/)
      .map((s) => s.trim().toLowerCase())
      .filter(Boolean);
    setCeilingDraft((prev) => [
      ...prev.filter((g) => g.table_fqn !== tbl),
      {
        table_fqn: tbl,
        allowed_columns: cols,
        pii_columns: pii,
        allow_all_columns: newCeilingAllCols,
      },
    ]);
    setNewCeilingTable("");
    setNewCeilingCols("");
    setNewCeilingPii("");
  }

  async function handleSaveCeilings() {
    if (!selectedDeptId) return;
    setBusy(true);
    setError(null);
    try {
      await api.setAdminDepartmentTableGrants(selectedDeptId, ceilingDraft);
      onToast("部门可用表边界上限已保存，立即生效。");
      await loadSelectedDeptDetail(selectedDeptId);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "保存表边界上限失败。");
    } finally {
      setBusy(false);
    }
  }

  function openDeptRoleEditor(existing?: RolePolicyItem) {
    if (existing) {
      setEditingRoleId(existing.id);
      setRoleKey(existing.role_key);
      setRoleName(existing.display_name);
      setRoleDesc(existing.description);
      setRoleGrants(existing.table_grants);
    } else {
      setEditingRoleId(null);
      setRoleKey("");
      setRoleName("");
      setRoleDesc("");
      setRoleGrants(
        ceilings.slice(0, 1).map((c) => ({
          table_fqn: c.table_fqn,
          allowed_columns: c.allowed_columns,
          pii_columns: c.pii_columns,
          required_rls_columns: [],
          fixed_row_filters: [],
          allow_all_rows: false,
        })),
      );
    }
    setRoleModalOpen(true);
  }

  async function handleSaveDeptRole(e: React.FormEvent<HTMLFormElement>) {
    e.preventDefault();
    if (!selectedDeptId) return;
    setBusy(true);
    setError(null);
    try {
      if (editingRoleId) {
        await api.updateDepartmentRole(selectedDeptId, editingRoleId, {
          display_name: roleName.trim(),
          description: roleDesc.trim(),
          table_grants: roleGrants,
        });
        onToast("部门角色已更新。");
      } else {
        await api.createDepartmentRole(selectedDeptId, {
          role_key: roleKey.trim(),
          display_name: roleName.trim(),
          description: roleDesc.trim(),
          table_grants: roleGrants,
        });
        onToast("部门角色已创建。");
      }
      setRoleModalOpen(false);
      await loadSelectedDeptDetail(selectedDeptId);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "保存部门角色失败。");
    } finally {
      setBusy(false);
    }
  }

  async function handleDeleteDeptRole(roleId: string) {
    if (!selectedDeptId || !window.confirm("确认删除该部门角色？")) return;
    try {
      await api.deleteDepartmentRole(selectedDeptId, roleId);
      onToast("部门角色已删除。");
      await loadSelectedDeptDetail(selectedDeptId);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "删除失败。");
    }
  }

  function openMemberPerms(m: DepartmentMemberDetail) {
    setEditingMember(m);
    const deptRoleIdSet = new Set(deptRoles.map((r) => r.id));
    setMemberRoleIds(m.role_ids.filter((id) => deptRoleIdSet.has(id)));
    setMemberRlsText("");
  }

  async function handleSaveMemberPerms(e: React.FormEvent<HTMLFormElement>) {
    e.preventDefault();
    if (!selectedDeptId || !editingMember) return;
    setBusy(true);
    setError(null);
    try {
      const parsedLines = memberRlsText
        .split("\n")
        .map((line) => line.trim())
        .filter(Boolean)
        .map((line) => {
          const [col, rawVals] = line.split("=").map((s) => s.trim());
          const vals = (rawVals || "")
            .split(/[,，]/)
            .map((v) => v.trim())
            .filter(Boolean);
          return {
            column_name: col,
            op: (vals.length > 1 ? "in" : "eq") as "eq" | "in",
            values: vals,
          };
        })
        .filter((s) => s.column_name && s.values.length > 0);
      const targetTables = isSuperAdmin
        ? ["*"]
        : ceilings.map((c) => c.table_fqn);
      const scopes = targetTables.flatMap((tbl) =>
        parsedLines.map((line) => ({
          table_fqn: tbl,
          column_name: line.column_name,
          op: line.op,
          values: line.values,
          allow_all_rows: false,
        })),
      );
      await api.updateDepartmentMemberPermissions(selectedDeptId, editingMember.user_id, {
        role_ids: memberRoleIds,
        ...(scopes.length > 0 ? { rls_scopes: scopes } : {}),
      });
      onToast(`已更新「${editingMember.display_name}」的部门角色与 RLS 范围。`);
      setEditingMember(null);
      await loadSelectedDeptDetail(selectedDeptId);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "更新成员权限失败。");
    } finally {
      setBusy(false);
    }
  }

  const selectedDept = depts.find((d) => d.id === selectedDeptId) ?? null;

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 className="text-base font-semibold text-[var(--text-primary)]">
            {isSuperAdmin ? "部门与两级权限治理" : "我管理的部门"}
          </h2>
          <p className="mt-0.5 text-xs text-[var(--text-muted)]">
            {isSuperAdmin
              ? "平台超管负责配置各部门「可用表边界上限」，部门管理员在边界内发邀请、建角色与配 RLS。"
              : "您可在平台授予本部门的可用表边界内，生成邀请链接、管理成员与部门级角色权限。"}
          </p>
        </div>
        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={() => void loadDepts()}
            className="inline-flex items-center gap-1 rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3 py-1.5 text-xs text-[var(--text-secondary)]"
          >
            <RefreshCw className="h-3.5 w-3.5" />
            <span>刷新</span>
          </button>
          <button
            type="button"
            onClick={() => setShowCreateDept((v) => !v)}
            className="inline-flex items-center gap-1 rounded-xl bg-[var(--accent-primary)] px-3.5 py-1.5 text-xs font-medium text-white hover:bg-[var(--accent-hover)]"
          >
            <Plus className="h-3.5 w-3.5" />
            <span>新建部门</span>
          </button>
        </div>
      </div>

      {showCreateDept ? (
        <form onSubmit={handleCreateDept} className="dp-card grid grid-cols-1 gap-3 rounded-2xl p-4 sm:grid-cols-4">
          <input
            type="text"
            required
            value={newDeptName}
            onChange={(e) => setNewDeptName(e.target.value)}
            placeholder="部门名称（如：增长投放部）"
            className="rounded-xl border border-[var(--border-hairline)] px-3 py-2 text-xs"
          />
          <input
            type="text"
            value={newDeptKey}
            onChange={(e) => setNewDeptKey(e.target.value)}
            placeholder="英文标识（可选）"
            className="rounded-xl border border-[var(--border-hairline)] px-3 py-2 font-mono text-xs"
          />
          <input
            type="text"
            value={newDeptDesc}
            onChange={(e) => setNewDeptDesc(e.target.value)}
            placeholder="部门说明（可选）"
            className="rounded-xl border border-[var(--border-hairline)] px-3 py-2 text-xs"
          />
          <button
            type="submit"
            disabled={busy}
            className="rounded-xl bg-[var(--accent-primary)] px-4 py-2 text-xs font-medium text-white hover:bg-[var(--accent-hover)]"
          >
            确认创建
          </button>
        </form>
      ) : null}

      {error ? (
        <div
          role="alert"
          className="flex items-start gap-2 rounded-xl border border-red-200 bg-[var(--danger-bg)] px-3.5 py-2.5 text-xs text-red-800"
        >
          <AlertCircle className="mt-0.5 h-4 w-4 shrink-0 text-[var(--danger)]" />
          <span>{error}</span>
        </div>
      ) : null}

      {loading ? (
        <div className="flex items-center justify-center py-12 text-xs text-[var(--text-muted)]">
          <Loader2 className="mr-2 h-4 w-4 animate-spin text-[var(--accent-primary)]" />
          <span>加载部门数据...</span>
        </div>
      ) : depts.length === 0 ? (
        <div className="dp-card rounded-2xl p-10 text-center text-xs text-[var(--text-muted)]">
          暂无可管理的部门，点击右上角「新建部门」即可创建。
        </div>
      ) : (
        <div className="grid grid-cols-1 gap-4 lg:grid-cols-4">
          <div className="space-y-2">
            {depts.map((d) => (
              <button
                key={d.id}
                type="button"
                onClick={() => setSelectedDeptId(d.id)}
                className={`w-full rounded-xl border p-3 text-left transition ${
                  d.id === selectedDeptId
                    ? "border-teal-300 bg-[var(--accent-soft)]"
                    : "border-[var(--border-hairline)] bg-[var(--bg-surface)] hover:border-teal-200"
                }`}
              >
                <div className="flex items-center gap-1.5 text-sm font-medium text-[var(--text-primary)]">
                  <Building2 className="h-3.5 w-3.5 text-[var(--accent-primary)]" />
                  <span className="truncate">{d.display_name}</span>
                </div>
                <div className="mt-1 font-mono text-[11px] text-[var(--text-muted)]">
                  {d.dept_key}
                  {d.member_count !== undefined ? ` · ${d.member_count}人` : ""}
                  {d.table_grant_count !== undefined ? ` · ${d.table_grant_count}张上限表` : ""}
                </div>
              </button>
            ))}
          </div>

          <div className="space-y-4 lg:col-span-3">
            {selectedDept ? (
              <>
                <div className="flex flex-wrap items-center gap-2 border-b border-[var(--border-hairline)] pb-2">
                  {(
                    [
                      ["members", `成员 (${members.length})`, Users],
                      ["invites", `邀请链接 (${invites.length})`, KeyRound],
                      ["roles", `部门角色 (${deptRoles.length})`, Shield],
                      ["ceilings", `可用表边界 (${ceilings.length})`, Building2],
                    ] as const
                  ).map(([key, label, Icon]) => (
                    <button
                      key={key}
                      type="button"
                      onClick={() => setSubTab(key)}
                      className={`inline-flex items-center gap-1.5 rounded-xl px-3 py-1.5 text-xs font-medium ${
                        subTab === key
                          ? "bg-[var(--accent-primary)] text-white"
                          : "border border-[var(--border-hairline)] bg-[var(--bg-surface)] text-[var(--text-secondary)]"
                      }`}
                    >
                      <Icon className="h-3.5 w-3.5" />
                      <span>{label}</span>
                    </button>
                  ))}
                </div>

                {subTab === "members" ? (
                  <div className="dp-card overflow-hidden rounded-2xl">
                    <table className="w-full text-left text-xs">
                      <thead className="border-b border-[var(--border-hairline)] bg-[var(--bg-canvas)] text-[11px] text-[var(--text-muted)]">
                        <tr>
                          <th className="px-4 py-2.5">成员</th>
                          <th className="px-4 py-2.5">部门身份</th>
                          <th className="px-4 py-2.5">已绑角色</th>
                          <th className="px-4 py-2.5">操作</th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-[var(--border-hairline)]">
                        {members.map((m) => (
                          <tr key={m.user_id}>
                            <td className="px-4 py-2.5">
                              <div className="font-medium text-[var(--text-primary)]">
                                {m.display_name}
                              </div>
                              <div className="font-mono text-[11px] text-[var(--text-muted)]">
                                {m.email}
                              </div>
                            </td>
                            <td className="px-4 py-2.5">
                              <select
                                value={m.member_role}
                                onChange={(e) =>
                                  void handleMemberRoleChange(
                                    m.user_id,
                                    e.target.value as DepartmentMemberRole,
                                  )
                                }
                                className="rounded-lg border border-[var(--border-hairline)] px-2 py-1 text-xs"
                              >
                                <option value="owner">所有者 (owner)</option>
                                <option value="admin">部门管理员 (admin)</option>
                                <option value="member">成员 (member)</option>
                              </select>
                            </td>
                            <td className="px-4 py-2.5 font-mono text-[11px]">
                              {m.roles.join(", ") || "—"}
                            </td>
                            <td className="px-4 py-2.5">
                              <div className="flex items-center gap-2">
                                <button
                                  type="button"
                                  onClick={() => openMemberPerms(m)}
                                  className="text-[var(--accent-primary)] hover:underline"
                                >
                                  分配角色/RLS
                                </button>
                                <button
                                  type="button"
                                  onClick={() => void handleRemoveMember(m)}
                                  className="text-[var(--danger)] hover:underline"
                                >
                                  移出
                                </button>
                              </div>
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                ) : null}

                {subTab === "invites" ? (
                  <div className="space-y-3">
                    <div className="dp-card flex flex-wrap items-end gap-3 rounded-2xl p-4">
                      <div>
                        <label className="mb-1 block text-[11px] text-[var(--text-muted)]">
                          最大使用次数
                        </label>
                        <input
                          type="number"
                          min={1}
                          value={inviteMaxUses}
                          onChange={(e) => setInviteMaxUses(e.target.value)}
                          className="w-28 rounded-xl border border-[var(--border-hairline)] px-2.5 py-1.5 text-xs"
                        />
                      </div>
                      <div>
                        <label className="mb-1 block text-[11px] text-[var(--text-muted)]">
                          有效期（小时）
                        </label>
                        <input
                          type="number"
                          min={1}
                          value={inviteHours}
                          onChange={(e) => setInviteHours(e.target.value)}
                          className="w-28 rounded-xl border border-[var(--border-hairline)] px-2.5 py-1.5 text-xs"
                        />
                      </div>
                      <button
                        type="button"
                        disabled={busy}
                        onClick={() => void handleCreateInvite()}
                        className="inline-flex items-center gap-1 rounded-xl bg-[var(--accent-primary)] px-3.5 py-1.5 text-xs font-medium text-white hover:bg-[var(--accent-hover)]"
                      >
                        <Plus className="h-3.5 w-3.5" />
                        <span>生成邀请链接</span>
                      </button>
                    </div>

                    <div className="space-y-2">
                      {invites.map((inv) => {
                        const isRevoked = Boolean(inv.revoked_at);
                        return (
                          <div
                            key={inv.id}
                            className="dp-card flex flex-wrap items-center justify-between gap-2 rounded-xl px-4 py-3 text-xs"
                          >
                            <div>
                              <div className="font-mono font-semibold text-[var(--text-primary)]">
                                {inv.code}
                              </div>
                              <div className="mt-0.5 text-[11px] text-[var(--text-muted)] tabular-nums">
                                已用 {inv.used_count} / {inv.max_uses ?? "不限"} · 过期：
                                {inv.expires_at ? inv.expires_at.slice(0, 16).replace("T", " ") : "永久"}
                                {isRevoked ? " · 已吊销" : ""}
                              </div>
                            </div>
                            <div className="flex items-center gap-2">
                              {!isRevoked ? (
                                <>
                                  <button
                                    type="button"
                                    onClick={() => copyInviteLink(inv.code)}
                                    className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-hairline)] px-2.5 py-1 text-xs hover:bg-[var(--bg-subtle)]"
                                  >
                                    {copiedCode === inv.code ? (
                                      <Check className="h-3.5 w-3.5 text-[var(--accent-primary)]" />
                                    ) : (
                                      <Copy className="h-3.5 w-3.5" />
                                    )}
                                    <span>复制注册链接</span>
                                  </button>
                                  <button
                                    type="button"
                                    onClick={() => void handleRevokeInvite(inv.id)}
                                    className="rounded-lg border border-red-200 px-2.5 py-1 text-xs text-[var(--danger)] hover:bg-red-50"
                                  >
                                    吊销
                                  </button>
                                </>
                              ) : null}
                            </div>
                          </div>
                        );
                      })}
                    </div>
                  </div>
                ) : null}

                {subTab === "roles" ? (
                  <div className="space-y-3">
                    <div className="flex justify-end">
                      <button
                        type="button"
                        onClick={() => openDeptRoleEditor()}
                        className="inline-flex items-center gap-1 rounded-xl bg-[var(--accent-primary)] px-3.5 py-1.5 text-xs font-medium text-white"
                      >
                        <Plus className="h-3.5 w-3.5" />
                        <span>新建部门角色</span>
                      </button>
                    </div>
                    {deptRoles.length === 0 ? (
                      <div className="dp-card rounded-2xl p-6 text-center text-xs text-[var(--text-muted)]">
                        暂无部门级角色。先确保平台超管已为本部门分配「可用表边界」，再在此创建部门角色。
                      </div>
                    ) : (
                      deptRoles.map((r) => (
                        <div key={r.id} className="dp-card rounded-2xl p-4 text-xs">
                          <div className="flex items-center justify-between">
                            <div>
                              <span className="font-semibold text-[var(--text-primary)]">
                                {r.display_name}
                              </span>
                              <span className="ml-2 font-mono text-[11px] text-[var(--text-muted)]">
                                {r.role_key}
                              </span>
                            </div>
                            <div className="flex items-center gap-2">
                              <button
                                type="button"
                                onClick={() => openDeptRoleEditor(r)}
                                className="text-[var(--accent-primary)] hover:underline"
                              >
                                编辑
                              </button>
                              <button
                                type="button"
                                onClick={() => void handleDeleteDeptRole(r.id)}
                                className="text-[var(--danger)] hover:underline"
                              >
                                删除
                              </button>
                            </div>
                          </div>
                          <div className="mt-2 space-y-1">
                            {r.table_grants.map((g) => (
                              <div
                                key={g.table_fqn}
                                className="rounded-lg bg-[var(--bg-canvas)] px-2.5 py-1.5 font-mono text-[11px]"
                              >
                                {g.table_fqn} · 列({g.allowed_columns.length}) · 必填RLS:{" "}
                                {g.required_rls_columns.join(",") || "无"}
                              </div>
                            ))}
                          </div>
                        </div>
                      ))
                    )}
                  </div>
                ) : null}

                {subTab === "ceilings" ? (
                  <div className="space-y-3">
                    {isSuperAdmin ? (
                      <div className="dp-card space-y-3 rounded-2xl p-4 text-xs">
                        <div className="font-semibold text-[var(--text-primary)]">
                          配置该部门可用表边界上限（仅平台超管可改）
                        </div>
                        <div className="grid grid-cols-1 gap-2 sm:grid-cols-4">
                          <input
                            list="semantic-tables-datalist"
                            value={newCeilingTable}
                            onChange={(e) => setNewCeilingTable(e.target.value)}
                            placeholder="表全名，如 tianji_bi.ads_..."
                            className="rounded-xl border border-[var(--border-hairline)] px-2.5 py-1.5 font-mono text-xs sm:col-span-2"
                          />
                          <datalist id="semantic-tables-datalist">
                            {allSemanticTables.map((t) => (
                              <option key={t.table_fqn} value={t.table_fqn} />
                            ))}
                          </datalist>
                          <input
                            value={newCeilingCols}
                            onChange={(e) => setNewCeilingCols(e.target.value)}
                            placeholder="允许列(逗号隔开, 全列勾选可留空)"
                            className="rounded-xl border border-[var(--border-hairline)] px-2.5 py-1.5 font-mono text-xs"
                          />
                          <input
                            value={newCeilingPii}
                            onChange={(e) => setNewCeilingPii(e.target.value)}
                            placeholder="强制 PII 列(逗号隔开)"
                            className="rounded-xl border border-[var(--border-hairline)] px-2.5 py-1.5 font-mono text-xs"
                          />
                        </div>
                        <div className="flex items-center justify-between">
                          <label className="flex items-center gap-1.5">
                            <input
                              type="checkbox"
                              checked={newCeilingAllCols}
                              onChange={(e) => setNewCeilingAllCols(e.target.checked)}
                            />
                            <span>允许该表全部非禁查列</span>
                          </label>
                          <div className="flex items-center gap-2">
                            <button
                              type="button"
                              onClick={addCeilingRow}
                              className="rounded-xl border border-[var(--border-hairline)] px-3 py-1.5 font-medium"
                            >
                              添加到边界清单
                            </button>
                            <button
                              type="button"
                              disabled={busy}
                              onClick={() => void handleSaveCeilings()}
                              className="rounded-xl bg-[var(--accent-primary)] px-3.5 py-1.5 font-medium text-white"
                            >
                              保存边界上限
                            </button>
                          </div>
                        </div>
                      </div>
                    ) : null}

                    <div className="space-y-2">
                      {ceilingDraft.length === 0 ? (
                        <div className="dp-card rounded-2xl p-6 text-center text-xs text-[var(--text-muted)]">
                          当前部门暂未开放任何数据表上限（零信任 Fail-Closed）。
                        </div>
                      ) : (
                        ceilingDraft.map((c) => (
                          <div
                            key={c.table_fqn}
                            className="dp-card flex items-center justify-between rounded-xl px-4 py-2.5 text-xs"
                          >
                            <div>
                              <div className="font-mono font-semibold">{c.table_fqn}</div>
                              <div className="text-[11px] text-[var(--text-muted)]">
                                列上限：{c.allow_all_columns ? "全列" : c.allowed_columns.join(", ") || "无"} ·
                                强制 PII：{c.pii_columns.join(", ") || "无"}
                              </div>
                            </div>
                            {isSuperAdmin ? (
                              <button
                                type="button"
                                onClick={() =>
                                  setCeilingDraft((prev) =>
                                    prev.filter((item) => item.table_fqn !== c.table_fqn),
                                  )
                                }
                                className="text-[var(--danger)] hover:underline"
                              >
                                <Trash2 className="h-3.5 w-3.5" />
                              </button>
                            ) : null}
                          </div>
                        ))
                      )}
                    </div>
                  </div>
                ) : null}
              </>
            ) : null}
          </div>
        </div>
      )}

      {/* Dept Role Modal */}
      {roleModalOpen ? (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/35 p-4"
          onClick={() => setRoleModalOpen(false)}
        >
          <form
            onSubmit={handleSaveDeptRole}
            onClick={(e) => e.stopPropagation()}
            className="dp-popover max-h-[85vh] w-full max-w-xl space-y-3 overflow-y-auto rounded-2xl p-5 text-xs"
          >
            <div className="flex items-center justify-between border-b border-[var(--border-hairline)] pb-2">
              <h3 className="text-sm font-semibold">{editingRoleId ? "编辑部门角色" : "新建部门角色"}</h3>
              <button type="button" onClick={() => setRoleModalOpen(false)}>
                <X className="h-4 w-4" />
              </button>
            </div>
            {!editingRoleId ? (
              <input
                required
                value={roleKey}
                onChange={(e) => setRoleKey(e.target.value)}
                placeholder="角色英文 key（如 analyst）"
                className="w-full rounded-xl border border-[var(--border-hairline)] px-3 py-2 font-mono"
              />
            ) : null}
            <input
              required
              value={roleName}
              onChange={(e) => setRoleName(e.target.value)}
              placeholder="角色显示名称"
              className="w-full rounded-xl border border-[var(--border-hairline)] px-3 py-2"
            />
            <input
              value={roleDesc}
              onChange={(e) => setRoleDesc(e.target.value)}
              placeholder="角色说明"
              className="w-full rounded-xl border border-[var(--border-hairline)] px-3 py-2"
            />
            <div className="space-y-2">
              <div className="flex items-center justify-between">
                <span className="font-medium">表列授权（不可超出部门表边界）</span>
                <button
                  type="button"
                  onClick={() =>
                    setRoleGrants((prev) => [
                      ...prev,
                      {
                        table_fqn: ceilings[0]?.table_fqn ?? "",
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
                  + 添加表
                </button>
              </div>
              {roleGrants.map((g, idx) => (
                <div key={idx} className="space-y-1.5 rounded-xl border border-[var(--border-hairline)] p-3">
                  <input
                    value={g.table_fqn}
                    onChange={(e) =>
                      setRoleGrants((prev) =>
                        prev.map((row, i) => (i === idx ? { ...row, table_fqn: e.target.value } : row)),
                      )
                    }
                    placeholder="表全名"
                    className="w-full rounded-lg border border-[var(--border-hairline)] px-2 py-1 font-mono"
                  />
                  <input
                    value={g.allowed_columns.join(", ")}
                    onChange={(e) =>
                      setRoleGrants((prev) =>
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
                    className="w-full rounded-lg border border-[var(--border-hairline)] px-2 py-1 font-mono"
                  />
                  <div className="flex items-center justify-between">
                    <label className="flex items-center gap-1.5">
                      <input
                        type="checkbox"
                        checked={g.allow_all_rows}
                        onChange={(e) =>
                          setRoleGrants((prev) =>
                            prev.map((row, i) =>
                              i === idx ? { ...row, allow_all_rows: e.target.checked } : row,
                            ),
                          )
                        }
                      />
                      <span>允许全行</span>
                    </label>
                    <button
                      type="button"
                      onClick={() => setRoleGrants((prev) => prev.filter((_, i) => i !== idx))}
                      className="text-[var(--danger)]"
                    >
                      移除
                    </button>
                  </div>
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

      {/* Member Perms Modal */}
      {editingMember ? (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/35 p-4"
          onClick={() => setEditingMember(null)}
        >
          <form
            onSubmit={handleSaveMemberPerms}
            onClick={(e) => e.stopPropagation()}
            className="dp-popover w-full max-w-md space-y-3 rounded-2xl p-5 text-xs"
          >
            <h3 className="text-sm font-semibold">
              为「{editingMember.display_name}」分配本部门角色与 RLS
            </h3>
            <div className="space-y-1.5">
              {deptRoles.map((r) => (
                <label key={r.id} className="flex items-center gap-2">
                  <input
                    type="checkbox"
                    checked={memberRoleIds.includes(r.id)}
                    onChange={(e) =>
                      setMemberRoleIds((prev) =>
                        e.target.checked ? [...prev, r.id] : prev.filter((id) => id !== r.id),
                      )
                    }
                  />
                  <span>
                    {r.display_name} ({r.role_key})
                  </span>
                </label>
              ))}
            </div>
            <div>
              <label className="mb-1 block text-[11px] text-[var(--text-muted)]">
                行级范围 RLS（每行一条，如 country_code=US,UK；留空不改）
              </label>
              <textarea
                rows={3}
                value={memberRlsText}
                onChange={(e) => setMemberRlsText(e.target.value)}
                className="w-full rounded-xl border border-[var(--border-hairline)] p-2 font-mono text-xs"
              />
            </div>
            <div className="flex justify-end gap-2">
              <button
                type="button"
                onClick={() => setEditingMember(null)}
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
    </div>
  );
}
