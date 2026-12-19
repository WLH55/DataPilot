"use client";

import { useCallback, useEffect, useMemo, useState } from "react";
import Link from "next/link";
import {
  Activity,
  AlertCircle,
  ArrowLeft,
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  Database,
  FileCode2,
  Loader2,
  Lock,
  LogOut,
  Plus,
  RefreshCw,
  Server,
  Shield,
  ShieldAlert,
  ShieldCheck,
  Table2,
  Trash2,
  Users,
  X,
} from "lucide-react";
import { DataPilotMark } from "@/components/AuthShell";
import { api, ApiError } from "@/lib/api";
import type {
  AdminUserItem,
  AuditTraceItem,
  AuthUser,
  DatasourceAssetItem,
  RolePolicyItem,
  SemanticTableAssetItem,
  SqlAuditLogItem,
  UserRlsScopeInput,
  UserStatus,
} from "@/lib/types";

interface AdminConsoleProps {
  currentUser: AuthUser;
  onLogout: () => Promise<void>;
}

type AdminTab = "users" | "roles" | "audit";
type AuditSubTab = "sql" | "traces" | "datasources" | "tables";
type UserFilterStatus = "all" | UserStatus;

interface EditableScopeRow {
  localId: string;
  table_fqn: string;
  column_name: string;
  op: "eq" | "in";
  valuesText: string;
  allow_all_rows: boolean;
}

const AUDIT_PAGE_SIZE = 20;

function formatDateTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso.slice(0, 19);
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, "0");
  const day = String(d.getDate()).padStart(2, "0");
  const hh = String(d.getHours()).padStart(2, "0");
  const mm = String(d.getMinutes()).padStart(2, "0");
  const ss = String(d.getSeconds()).padStart(2, "0");
  return `${y}-${m}-${day} ${hh}:${mm}:${ss}`;
}

function statusBadgeMeta(status: UserStatus): { label: string; cls: string } {
  switch (status) {
    case "pending_approval":
      return { label: "待审批", cls: "border-amber-200 bg-[var(--warn-bg)] text-amber-900" };
    case "active":
      return { label: "已激活", cls: "border-teal-200 bg-[var(--accent-soft)] text-[var(--accent-primary)]" };
    case "disabled":
      return { label: "已禁用", cls: "border-slate-200 bg-[var(--bg-subtle)] text-[var(--text-secondary)]" };
    case "rejected":
      return { label: "已拒绝", cls: "border-red-200 bg-[var(--danger-bg)] text-[var(--danger)]" };
  }
}

function makeEmptyScopeRow(): EditableScopeRow {
  return {
    localId: `${Date.now()}-${Math.random().toString(36).slice(2, 7)}`,
    table_fqn: "*",
    column_name: "",
    op: "eq",
    valuesText: "",
    allow_all_rows: false,
  };
}

function toEditableScopes(user: AdminUserItem): EditableScopeRow[] {
  return (user.rls_scopes ?? []).map((scope, idx) => ({
    localId: scope.id || `scope-${idx}`,
    table_fqn: scope.table_fqn || "*",
    column_name: scope.column_name || "",
    op: scope.op === "in" ? "in" : "eq",
    valuesText: (scope.values ?? []).map(String).join(", "),
    allow_all_rows: Boolean(scope.allow_all_rows),
  }));
}

function serializeEditableScopes(rows: EditableScopeRow[]): UserRlsScopeInput[] {
  const out: UserRlsScopeInput[] = [];
  for (const row of rows) {
    const tableFqn = row.table_fqn.trim() || "*";
    const colName = row.column_name.trim();
    if (row.allow_all_rows) {
      out.push({
        table_fqn: tableFqn,
        column_name: colName || "*",
        op: "eq",
        values: [],
        allow_all_rows: true,
      });
      continue;
    }
    const values = row.valuesText
      .split(/[,，]/)
      .map((v) => v.trim())
      .filter((v) => v.length > 0);
    if (!colName || values.length === 0) {
      continue;
    }
    out.push({
      table_fqn: tableFqn,
      column_name: colName,
      op: values.length > 1 ? "in" : row.op,
      values,
      allow_all_rows: false,
    });
  }
  return out;
}

export function AdminConsole({ currentUser, onLogout }: AdminConsoleProps) {
  const [activeTab, setActiveTab] = useState<AdminTab>("users");
  const [auditSubTab, setAuditSubTab] = useState<AuditSubTab>("sql");

  // Tab 1: Users & Roles
  const [statusFilter, setStatusFilter] = useState<UserFilterStatus>("all");
  const [users, setUsers] = useState<AdminUserItem[]>([]);
  const [usersTotal, setUsersTotal] = useState(0);
  const [knownPendingCount, setKnownPendingCount] = useState(0);
  const [usersLoading, setUsersLoading] = useState(false);
  const [usersError, setUsersError] = useState<string | null>(null);

  const [roles, setRoles] = useState<RolePolicyItem[]>([]);
  const [rolesLoading, setRolesLoading] = useState(false);

  // Drawer state
  const [editingUser, setEditingUser] = useState<AdminUserItem | null>(null);
  const [drawerDept, setDrawerDept] = useState("");
  const [drawerRoleIds, setDrawerRoleIds] = useState<string[]>([]);
  const [drawerIsAdmin, setDrawerIsAdmin] = useState(false);
  const [drawerScopes, setDrawerScopes] = useState<EditableScopeRow[]>([]);
  const [drawerRejectReason, setDrawerRejectReason] = useState("");
  const [drawerShowReject, setDrawerShowReject] = useState(false);
  const [drawerBusy, setDrawerBusy] = useState(false);
  const [drawerError, setDrawerError] = useState<string | null>(null);
  const [toastMessage, setToastMessage] = useState<string | null>(null);

  // Tab 3: Read-only Audit & Assets
  const [sqlLogs, setSqlLogs] = useState<SqlAuditLogItem[]>([]);
  const [sqlTotal, setSqlTotal] = useState(0);
  const [sqlOffset, setSqlOffset] = useState(0);
  const [sqlDecisionFilter, setSqlDecisionFilter] = useState("");
  const [expandedSqlId, setExpandedSqlId] = useState<string | null>(null);

  const [traces, setTraces] = useState<AuditTraceItem[]>([]);
  const [tracesTotal, setTracesTotal] = useState(0);
  const [tracesOffset, setTracesOffset] = useState(0);
  const [traceStatusFilter, setTraceStatusFilter] = useState("");

  const [datasources, setDatasources] = useState<DatasourceAssetItem[]>([]);
  const [semanticTables, setSemanticTables] = useState<SemanticTableAssetItem[]>([]);
  const [tablesTotal, setTablesTotal] = useState(0);
  const [tablesOffset, setTablesOffset] = useState(0);

  const [auditLoading, setAuditLoading] = useState(false);
  const [auditError, setAuditError] = useState<string | null>(null);

  const loadRoles = useCallback(async () => {
    setRolesLoading(true);
    try {
      const list = await api.listAdminRoles();
      setRoles(list);
    } catch {
      // Keep previous list on error.
    } finally {
      setRolesLoading(false);
    }
  }, []);

  const loadUsers = useCallback(async () => {
    setUsersLoading(true);
    setUsersError(null);
    try {
      const res = await api.listAdminUsers({
        status: statusFilter === "all" ? undefined : statusFilter,
        limit: 100,
      });
      setUsers(res.items);
      setUsersTotal(res.total);
      if (statusFilter === "all") {
        setKnownPendingCount(res.items.filter((u) => u.status === "pending_approval").length);
      } else if (statusFilter === "pending_approval") {
        setKnownPendingCount(res.total);
      }
    } catch (err) {
      setUsersError(err instanceof ApiError ? err.message : "加载账号列表失败");
    } finally {
      setUsersLoading(false);
    }
  }, [statusFilter]);

  const loadAuditData = useCallback(async () => {
    setAuditLoading(true);
    setAuditError(null);
    try {
      if (auditSubTab === "sql") {
        const res = await api.listAdminSqlAudit({
          decision: sqlDecisionFilter || undefined,
          limit: AUDIT_PAGE_SIZE,
          offset: sqlOffset,
        });
        setSqlLogs(res.items);
        setSqlTotal(res.total);
      } else if (auditSubTab === "traces") {
        const res = await api.listAdminAuditTraces({
          status: traceStatusFilter || undefined,
          limit: AUDIT_PAGE_SIZE,
          offset: tracesOffset,
        });
        setTraces(res.items);
        setTracesTotal(res.total);
      } else if (auditSubTab === "datasources") {
        const res = await api.listAdminDatasources({ limit: 100 });
        setDatasources(res.items);
      } else {
        const res = await api.listAdminSemanticTables({
          limit: AUDIT_PAGE_SIZE,
          offset: tablesOffset,
        });
        setSemanticTables(res.items);
        setTablesTotal(res.total);
      }
    } catch (err) {
      setAuditError(err instanceof ApiError ? err.message : "加载审计/资产数据失败");
    } finally {
      setAuditLoading(false);
    }
  }, [auditSubTab, sqlDecisionFilter, sqlOffset, traceStatusFilter, tracesOffset, tablesOffset]);

  useEffect(() => {
    void loadRoles();
  }, [loadRoles]);

  useEffect(() => {
    if (activeTab === "users") {
      void loadUsers();
    } else if (activeTab === "audit") {
      void loadAuditData();
    }
  }, [activeTab, loadUsers, loadAuditData]);

  function openUserDrawer(target: AdminUserItem) {
    setEditingUser(target);
    setDrawerDept(target.dept_id || target.requested_dept || "");
    const matchedRoleIds =
      target.role_ids && target.role_ids.length > 0
        ? [...target.role_ids]
        : roles
            .filter((r) => target.roles.includes(r.role_key) || target.roles.includes(r.id))
            .map((r) => r.id);
    setDrawerRoleIds(matchedRoleIds);
    setDrawerIsAdmin(Boolean(target.is_admin));
    setDrawerScopes(toEditableScopes(target));
    setDrawerRejectReason("");
    setDrawerShowReject(false);
    setDrawerError(null);
  }

  function toggleRoleSelection(roleId: string) {
    setDrawerRoleIds((prev) =>
      prev.includes(roleId) ? prev.filter((id) => id !== roleId) : [...prev, roleId],
    );
  }

  function updateScopeRow(localId: string, patch: Partial<EditableScopeRow>) {
    setDrawerScopes((prev) =>
      prev.map((row) => (row.localId === localId ? { ...row, ...patch } : row)),
    );
  }

  function showToast(msg: string) {
    setToastMessage(msg);
    setTimeout(() => {
      setToastMessage((prev) => (prev === msg ? null : prev));
    }, 3200);
  }

  async function handleApproveUser() {
    if (!editingUser) return;
    if (!drawerDept.trim()) {
      setDrawerError("请填写所属部门（dept_id）。");
      return;
    }
    setDrawerBusy(true);
    setDrawerError(null);
    try {
      await api.approveAdminUser(editingUser.id, {
        dept_id: drawerDept.trim(),
        role_ids: drawerRoleIds,
        rls_scopes: serializeEditableScopes(drawerScopes),
        is_admin: drawerIsAdmin,
      });
      setEditingUser(null);
      showToast(`已通过 ${editingUser.display_name} 的审批并即时生效权限`);
      await loadUsers();
    } catch (err) {
      setDrawerError(err instanceof ApiError ? err.message : "审批操作失败");
    } finally {
      setDrawerBusy(false);
    }
  }

  async function handleRejectUser() {
    if (!editingUser) return;
    setDrawerBusy(true);
    setDrawerError(null);
    try {
      await api.rejectAdminUser(editingUser.id, {
        reason: drawerRejectReason.trim() || undefined,
      });
      setEditingUser(null);
      showToast(`已拒绝 ${editingUser.display_name} 的注册申请`);
      await loadUsers();
    } catch (err) {
      setDrawerError(err instanceof ApiError ? err.message : "拒绝申请失败");
    } finally {
      setDrawerBusy(false);
    }
  }

  async function handleSavePermissions() {
    if (!editingUser) return;
    setDrawerBusy(true);
    setDrawerError(null);
    try {
      await api.updateAdminUserPermissions(editingUser.id, {
        dept_id: drawerDept.trim() || undefined,
        role_ids: drawerRoleIds,
        rls_scopes: serializeEditableScopes(drawerScopes),
        is_admin: drawerIsAdmin,
      });
      setEditingUser(null);
      showToast(`已更新 ${editingUser.display_name} 的权限配置（实时生效）`);
      await loadUsers();
    } catch (err) {
      setDrawerError(err instanceof ApiError ? err.message : "保存权限失败");
    } finally {
      setDrawerBusy(false);
    }
  }

  async function handleToggleUserStatus(target: AdminUserItem, nextStatus: "active" | "disabled") {
    setDrawerBusy(true);
    setDrawerError(null);
    try {
      await api.updateAdminUserStatus(target.id, { status: nextStatus });
      if (editingUser?.id === target.id) {
        setEditingUser(null);
      }
      showToast(
        nextStatus === "disabled"
          ? `已禁用账号 ${target.email}`
          : `已重新启用账号 ${target.email}`,
      );
      await loadUsers();
    } catch (err) {
      const msg = err instanceof ApiError ? err.message : "状态更新失败";
      if (editingUser) {
        setDrawerError(msg);
      } else {
        setUsersError(msg);
      }
    } finally {
      setDrawerBusy(false);
    }
  }

  const pendingCount = knownPendingCount;

  const traceSummary = useMemo(() => {
    const totalTokens = traces.reduce((acc, item) => acc + (item.total_tokens || 0), 0);
    const avgLatency =
      traces.length > 0
        ? Math.round(traces.reduce((acc, item) => acc + (item.latency_ms || 0), 0) / traces.length)
        : 0;
    return { totalTokens, avgLatency };
  }, [traces]);

  return (
    <div className="min-h-screen bg-[var(--bg-canvas)] text-[var(--text-primary)]">
      {/* Top Bar */}
      <header className="sticky top-0 z-20 border-b border-[var(--border-hairline)] bg-[var(--bg-surface)]">
        <div className="mx-auto flex max-w-7xl items-center justify-between gap-4 px-5 py-3">
          <div className="flex items-center gap-3">
            <DataPilotMark className="h-7 w-7" />
            <div>
              <div className="flex items-center gap-2">
                <h1 className="text-sm font-semibold text-[var(--text-primary)]">
                  DataPilot 管理控制台
                </h1>
                <span className="rounded-md bg-[var(--accent-soft)] px-2 py-0.5 text-[11px] font-medium text-[var(--accent-primary)]">
                  RBAC · RLS · 只读审计
                </span>
              </div>
            </div>
          </div>

          <div className="flex items-center gap-2">
            <Link
              href="/"
              className="inline-flex items-center gap-1.5 rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3 py-1.5 text-xs font-medium text-[var(--text-secondary)] transition hover:bg-[var(--bg-subtle)] hover:text-[var(--text-primary)]"
            >
              <ArrowLeft className="h-3.5 w-3.5" />
              <span>返回分析工作台</span>
            </Link>
            <div className="hidden items-center gap-1.5 rounded-xl bg-[var(--bg-canvas)] px-3 py-1.5 text-xs text-[var(--text-secondary)] sm:flex">
              <ShieldCheck className="h-3.5 w-3.5 text-[var(--accent-primary)]" />
              <span>{currentUser.display_name}</span>
            </div>
            <button
              type="button"
              onClick={() => void onLogout()}
              title="退出登录"
              aria-label="退出登录"
              className="rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] p-1.5 text-[var(--text-muted)] transition hover:border-red-200 hover:bg-red-50 hover:text-[var(--danger)]"
            >
              <LogOut className="h-4 w-4" />
            </button>
          </div>
        </div>

        {/* 3 Main Tabs */}
        <div className="mx-auto flex max-w-7xl items-center gap-1 px-5">
          {[
            { id: "users" as const, label: "账号审批与权限", icon: Users },
            { id: "roles" as const, label: "角色与表列策略", icon: Shield },
            { id: "audit" as const, label: "只读审计与资产状态", icon: Activity },
          ].map((tab) => {
            const Icon = tab.icon;
            const active = activeTab === tab.id;
            return (
              <button
                key={tab.id}
                type="button"
                onClick={() => setActiveTab(tab.id)}
                className={`relative inline-flex items-center gap-1.5 px-4 py-2.5 text-xs font-medium transition ${
                  active
                    ? "text-[var(--accent-primary)]"
                    : "text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                }`}
              >
                <Icon className="h-3.5 w-3.5" />
                <span>{tab.label}</span>
                {tab.id === "users" && pendingCount > 0 ? (
                  <span className="tabular-nums rounded-full bg-[var(--warn-bg)] px-1.5 py-0.2 text-[10px] font-semibold text-[var(--warn-amber)]">
                    {pendingCount}
                  </span>
                ) : null}
                {active ? (
                  <span className="absolute right-0 bottom-0 left-0 h-0.5 rounded-full bg-[var(--accent-primary)]" />
                ) : null}
              </button>
            );
          })}
        </div>
      </header>

      <main className="mx-auto max-w-7xl px-5 py-6">
        {toastMessage ? (
          <div
            role="status"
            className="mb-4 flex items-center gap-2 rounded-xl border border-teal-200 bg-[var(--accent-soft)] px-4 py-2.5 text-xs font-medium text-teal-900"
          >
            <CheckCircle2 className="h-4 w-4 text-[var(--accent-primary)]" />
            <span>{toastMessage}</span>
          </div>
        ) : null}

        {/* TAB 1: User Approval & Permissions */}
        {activeTab === "users" ? (
          <div className="space-y-4">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div className="inline-flex flex-wrap rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] p-1 text-xs">
                {(
                  [
                    { value: "all", label: "全部账号" },
                    { value: "pending_approval", label: "待审批" },
                    { value: "active", label: "已激活" },
                    { value: "disabled", label: "已禁用" },
                    { value: "rejected", label: "已拒绝" },
                  ] as const
                ).map((item) => (
                  <button
                    key={item.value}
                    type="button"
                    onClick={() => setStatusFilter(item.value)}
                    className={`rounded-lg px-3 py-1.5 font-medium transition ${
                      statusFilter === item.value
                        ? "bg-[var(--accent-soft)] text-[var(--accent-primary)]"
                        : "text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                    }`}
                  >
                    {item.label}
                  </button>
                ))}
              </div>

              <div className="flex items-center gap-2">
                <span className="tabular-nums text-xs text-[var(--text-muted)]">
                  共 {usersTotal} 个账号
                </span>
                <button
                  type="button"
                  onClick={() => void loadUsers()}
                  className="inline-flex items-center gap-1 rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3 py-1.5 text-xs font-medium text-[var(--text-secondary)] hover:bg-[var(--bg-subtle)]"
                >
                  <RefreshCw className={`h-3.5 w-3.5 ${usersLoading ? "animate-spin" : ""}`} />
                  <span>刷新</span>
                </button>
              </div>
            </div>

            {usersError ? (
              <div className="flex items-center gap-2 rounded-xl border border-red-200 bg-[var(--danger-bg)] px-4 py-3 text-xs text-red-800">
                <AlertCircle className="h-4 w-4 text-[var(--danger)]" />
                <span>{usersError}</span>
              </div>
            ) : null}

            <div className="dp-card overflow-hidden rounded-2xl">
              <div className="overflow-x-auto">
                <table className="min-w-full border-collapse text-left text-xs">
                  <thead className="bg-[var(--bg-canvas)] text-[var(--text-secondary)]">
                    <tr>
                      <th className="border-b border-[var(--border-hairline)] px-4 py-3 font-semibold">
                        用户 / 邮箱
                      </th>
                      <th className="border-b border-[var(--border-hairline)] px-4 py-3 font-semibold">
                        状态
                      </th>
                      <th className="border-b border-[var(--border-hairline)] px-4 py-3 font-semibold">
                        部门（生效 / 申请）
                      </th>
                      <th className="border-b border-[var(--border-hairline)] px-4 py-3 font-semibold">
                        角色与行级范围 (RLS)
                      </th>
                      <th className="border-b border-[var(--border-hairline)] px-4 py-3 font-semibold">
                        注册时间
                      </th>
                      <th className="border-b border-[var(--border-hairline)] px-4 py-3 text-right font-semibold">
                        操作
                      </th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-[var(--border-hairline)] bg-[var(--bg-surface)]">
                    {usersLoading && users.length === 0 ? (
                      <tr>
                        <td colSpan={6} className="py-12 text-center text-[var(--text-muted)]">
                          <Loader2 className="mr-1.5 inline h-4 w-4 animate-spin text-[var(--accent-primary)]" />
                          正在加载账号列表...
                        </td>
                      </tr>
                    ) : users.length === 0 ? (
                      <tr>
                        <td colSpan={6} className="py-12 text-center text-[var(--text-muted)]">
                          当前筛选条件下暂无账号记录。
                        </td>
                      </tr>
                    ) : (
                      users.map((item) => {
                        const badge = statusBadgeMeta(item.status);
                        return (
                          <tr key={item.id} className="hover:bg-[var(--bg-canvas)]/70">
                            <td className="px-4 py-3">
                              <div className="flex items-center gap-1.5">
                                <span className="font-semibold text-[var(--text-primary)]">
                                  {item.display_name}
                                </span>
                                {item.is_admin ? (
                                  <span className="rounded bg-slate-900 px-1.5 py-0.5 text-[10px] font-medium text-white">
                                    管理员
                                  </span>
                                ) : null}
                              </div>
                              <div className="mt-0.5 font-mono text-[11px] text-[var(--text-muted)]">
                                {item.email}
                              </div>
                            </td>
                            <td className="px-4 py-3">
                              <span
                                className={`inline-flex rounded-full border px-2.5 py-0.5 text-[11px] font-medium ${badge.cls}`}
                              >
                                {badge.label}
                              </span>
                            </td>
                            <td className="px-4 py-3">
                              <div className="font-medium text-[var(--text-primary)]">
                                {item.dept_id || "—"}
                              </div>
                              {item.requested_dept && item.requested_dept !== item.dept_id ? (
                                <div className="text-[11px] text-[var(--text-muted)]">
                                  申请：{item.requested_dept}
                                </div>
                              ) : null}
                            </td>
                            <td className="px-4 py-3">
                              <div className="flex flex-wrap gap-1">
                                {item.roles.length > 0 ? (
                                  item.roles.map((r) => (
                                    <span
                                      key={r}
                                      className="rounded bg-[var(--bg-subtle)] px-1.5 py-0.5 text-[11px] font-medium text-[var(--text-secondary)]"
                                    >
                                      {r}
                                    </span>
                                  ))
                                ) : (
                                  <span className="text-[11px] text-[var(--text-muted)]">
                                    无角色
                                  </span>
                                )}
                              </div>
                              {item.rls_scopes.length > 0 ? (
                                <div className="mt-1 flex flex-wrap gap-1">
                                  {item.rls_scopes.map((sc) => (
                                    <span
                                      key={sc.id}
                                      className="inline-flex items-center gap-1 rounded bg-[var(--accent-soft)] px-1.5 py-0.5 font-mono text-[10px] text-[var(--accent-primary)]"
                                    >
                                      <Lock className="h-2.5 w-2.5" />
                                      {sc.allow_all_rows
                                        ? `${sc.table_fqn}: 全行`
                                        : `${sc.table_fqn}.${sc.column_name} ${sc.op} [${sc.values.join(",")}]`}
                                    </span>
                                  ))}
                                </div>
                              ) : null}
                            </td>
                            <td className="tabular-nums whitespace-nowrap px-4 py-3 text-[11px] text-[var(--text-muted)]">
                              {formatDateTime(item.created_at)}
                            </td>
                            <td className="whitespace-nowrap px-4 py-3 text-right">
                              <div className="inline-flex items-center gap-1.5">
                                <button
                                  type="button"
                                  onClick={() => openUserDrawer(item)}
                                  className={`rounded-lg px-2.5 py-1.5 text-xs font-medium transition ${
                                    item.status === "pending_approval"
                                      ? "bg-[var(--accent-primary)] text-white hover:bg-[var(--accent-hover)]"
                                      : "border border-[var(--border-hairline)] bg-[var(--bg-surface)] text-[var(--text-primary)] hover:bg-[var(--bg-subtle)]"
                                  }`}
                                >
                                  {item.status === "pending_approval" ? "审批配置" : "权限配置"}
                                </button>
                                {item.status === "active" && item.id !== currentUser.id ? (
                                  <button
                                    type="button"
                                    disabled={drawerBusy}
                                    onClick={() => void handleToggleUserStatus(item, "disabled")}
                                    className="rounded-lg border border-red-200 bg-[var(--danger-bg)] px-2.5 py-1.5 text-xs font-medium text-[var(--danger)] hover:bg-red-100 disabled:opacity-50"
                                  >
                                    禁用
                                  </button>
                                ) : null}
                                {item.status === "disabled" ? (
                                  <button
                                    type="button"
                                    disabled={drawerBusy}
                                    onClick={() => void handleToggleUserStatus(item, "active")}
                                    className="rounded-lg border border-teal-200 bg-[var(--accent-soft)] px-2.5 py-1.5 text-xs font-medium text-[var(--accent-primary)] hover:brightness-95 disabled:opacity-50"
                                  >
                                    启用
                                  </button>
                                ) : null}
                              </div>
                            </td>
                          </tr>
                        );
                      })
                    )}
                  </tbody>
                </table>
              </div>
            </div>
          </div>
        ) : null}

        {/* TAB 2: Roles & Table/Column/PII Policies */}
        {activeTab === "roles" ? (
          <div className="space-y-4">
            <div className="flex items-center justify-between">
              <div>
                <h2 className="text-sm font-semibold text-[var(--text-primary)]">
                  角色表列权限与 PII 保护策略
                </h2>
                <p className="mt-0.5 text-xs text-[var(--text-muted)]">
                  角色仅控制可查表、可查列、PII 禁查列与必填 RLS 列；具体行值范围在「账号审批与权限」中按人绑定。
                </p>
              </div>
              <button
                type="button"
                onClick={() => void loadRoles()}
                className="inline-flex items-center gap-1 rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3 py-1.5 text-xs font-medium text-[var(--text-secondary)] hover:bg-[var(--bg-subtle)]"
              >
                <RefreshCw className={`h-3.5 w-3.5 ${rolesLoading ? "animate-spin" : ""}`} />
                <span>刷新策略</span>
              </button>
            </div>

            {rolesLoading && roles.length === 0 ? (
              <div className="py-12 text-center text-xs text-[var(--text-muted)]">
                <Loader2 className="mr-1.5 inline h-4 w-4 animate-spin text-[var(--accent-primary)]" />
                正在加载角色策略...
              </div>
            ) : roles.length === 0 ? (
              <div className="dp-card rounded-2xl p-10 text-center text-xs text-[var(--text-muted)]">
                暂无角色策略记录。
              </div>
            ) : (
              <div className="space-y-4">
                {roles.map((role) => (
                  <section key={role.id} className="dp-card overflow-hidden rounded-2xl">
                    <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--border-hairline)] bg-[var(--bg-canvas)] px-5 py-3.5">
                      <div>
                        <div className="flex items-center gap-2">
                          <h3 className="text-sm font-semibold text-[var(--text-primary)]">
                            {role.display_name}
                          </h3>
                          <code className="rounded bg-[var(--bg-surface)] px-1.5 py-0.5 font-mono text-[11px] text-[var(--text-secondary)] ring-1 ring-inset ring-[var(--border-hairline)]">
                            {role.role_key}
                          </code>
                          {role.is_system ? (
                            <span className="rounded bg-[var(--accent-soft)] px-1.5 py-0.5 text-[10px] font-medium text-[var(--accent-primary)]">
                              系统内置
                            </span>
                          ) : null}
                        </div>
                        {role.description ? (
                          <p className="mt-1 text-xs text-[var(--text-secondary)]">
                            {role.description}
                          </p>
                        ) : null}
                      </div>
                      <span className="tabular-nums text-xs text-[var(--text-muted)]">
                        关联 {role.table_grants.length} 张数据表
                      </span>
                    </div>

                    {role.table_grants.length === 0 ? (
                      <div className="px-5 py-6 text-xs text-[var(--text-muted)]">
                        该角色暂未绑定表级授权。
                      </div>
                    ) : (
                      <div className="overflow-x-auto">
                        <table className="min-w-full border-collapse text-left text-xs">
                          <thead className="bg-[var(--bg-surface)] text-[var(--text-muted)]">
                            <tr>
                              <th className="border-b border-[var(--border-hairline)] px-5 py-2.5 font-semibold">
                                数据表 (table_fqn)
                              </th>
                              <th className="border-b border-[var(--border-hairline)] px-4 py-2.5 font-semibold">
                                行权限策略
                              </th>
                              <th className="border-b border-[var(--border-hairline)] px-4 py-2.5 font-semibold">
                                必填 RLS 列
                              </th>
                              <th className="border-b border-[var(--border-hairline)] px-4 py-2.5 font-semibold">
                                PII 禁查保护列
                              </th>
                              <th className="border-b border-[var(--border-hairline)] px-5 py-2.5 font-semibold">
                                允许查询列
                              </th>
                            </tr>
                          </thead>
                          <tbody className="divide-y divide-[var(--border-hairline)]">
                            {role.table_grants.map((grant, idx) => (
                              <tr key={`${role.id}-${grant.table_fqn}-${idx}`}>
                                <td className="whitespace-nowrap px-5 py-3 font-mono font-medium text-[var(--text-primary)]">
                                  {grant.table_fqn}
                                </td>
                                <td className="whitespace-nowrap px-4 py-3">
                                  {grant.allow_all_rows ? (
                                    <span className="rounded-full bg-[var(--bg-subtle)] px-2.5 py-0.5 text-[11px] font-medium text-[var(--text-secondary)]">
                                      允许全行只读
                                    </span>
                                  ) : (
                                    <span className="rounded-full bg-[var(--accent-soft)] px-2.5 py-0.5 text-[11px] font-medium text-[var(--accent-primary)]">
                                      受 RLS 强约束
                                    </span>
                                  )}
                                </td>
                                <td className="px-4 py-3">
                                  <div className="flex flex-wrap gap-1">
                                    {grant.required_rls_columns.length > 0 ? (
                                      grant.required_rls_columns.map((col) => (
                                        <span
                                          key={col}
                                          className="inline-flex items-center gap-1 rounded-md border border-teal-200 bg-[var(--accent-soft)] px-2 py-0.5 font-mono text-[11px] font-medium text-[var(--accent-primary)]"
                                        >
                                          <Lock className="h-3 w-3" />
                                          {col}
                                        </span>
                                      ))
                                    ) : (
                                      <span className="text-[var(--text-muted)]">—</span>
                                    )}
                                  </div>
                                </td>
                                <td className="px-4 py-3">
                                  <div className="flex flex-wrap gap-1">
                                    {grant.pii_columns.length > 0 ? (
                                      grant.pii_columns.map((col) => (
                                        <span
                                          key={col}
                                          className="inline-flex items-center gap-1 rounded-md border border-red-200 bg-[var(--danger-bg)] px-2 py-0.5 font-mono text-[11px] font-medium text-[var(--danger)]"
                                        >
                                          <ShieldAlert className="h-3 w-3" />
                                          {col}
                                        </span>
                                      ))
                                    ) : (
                                      <span className="text-[var(--text-muted)]">无</span>
                                    )}
                                  </div>
                                </td>
                                <td className="px-5 py-3">
                                  <div className="flex flex-wrap gap-1">
                                    {grant.allowed_columns.map((col) => (
                                      <span
                                        key={col}
                                        className="rounded bg-[var(--bg-canvas)] px-1.5 py-0.5 font-mono text-[10px] text-[var(--text-secondary)]"
                                      >
                                        {col}
                                      </span>
                                    ))}
                                  </div>
                                </td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                    )}
                  </section>
                ))}
              </div>
            )}
          </div>
        ) : null}

        {/* TAB 3: Read-Only Audit & Asset Status */}
        {activeTab === "audit" ? (
          <div className="space-y-4">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div className="inline-flex flex-wrap rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] p-1 text-xs">
                {[
                  { id: "sql" as const, label: "SQL 审计日志", icon: FileCode2 },
                  { id: "traces" as const, label: "链路与 Token 统计", icon: Activity },
                  { id: "datasources" as const, label: "数据源连接", icon: Server },
                  { id: "tables" as const, label: "语义表目录", icon: Table2 },
                ].map((sub) => {
                  const Icon = sub.icon;
                  return (
                    <button
                      key={sub.id}
                      type="button"
                      onClick={() => setAuditSubTab(sub.id)}
                      className={`inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 font-medium transition ${
                        auditSubTab === sub.id
                          ? "bg-[var(--accent-soft)] text-[var(--accent-primary)]"
                          : "text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                      }`}
                    >
                      <Icon className="h-3.5 w-3.5" />
                      <span>{sub.label}</span>
                    </button>
                  );
                })}
              </div>

              <button
                type="button"
                onClick={() => void loadAuditData()}
                className="inline-flex items-center gap-1 rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3 py-1.5 text-xs font-medium text-[var(--text-secondary)] hover:bg-[var(--bg-subtle)]"
              >
                <RefreshCw className={`h-3.5 w-3.5 ${auditLoading ? "animate-spin" : ""}`} />
                <span>刷新</span>
              </button>
            </div>

            {auditError ? (
              <div className="flex items-center gap-2 rounded-xl border border-red-200 bg-[var(--danger-bg)] px-4 py-3 text-xs text-red-800">
                <AlertCircle className="h-4 w-4 text-[var(--danger)]" />
                <span>{auditError}</span>
              </div>
            ) : null}

            {/* Sub-tab 1: SQL Audit Logs */}
            {auditSubTab === "sql" ? (
              <div className="space-y-3">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex items-center gap-2 text-xs">
                    <span className="text-[var(--text-muted)]">决策筛选：</span>
                    {["", "allowed", "blocked", "error"].map((d) => (
                      <button
                        key={d || "all"}
                        type="button"
                        onClick={() => {
                          setSqlDecisionFilter(d);
                          setSqlOffset(0);
                        }}
                        className={`rounded-lg border px-2.5 py-1 text-xs font-medium transition ${
                          sqlDecisionFilter === d
                            ? "border-[var(--accent-primary)] bg-[var(--accent-soft)] text-[var(--accent-primary)]"
                            : "border-[var(--border-hairline)] bg-[var(--bg-surface)] text-[var(--text-secondary)]"
                        }`}
                      >
                        {d === ""
                          ? "全部"
                          : d === "allowed"
                            ? "允许执行"
                            : d === "blocked"
                              ? "护栏拦截"
                              : "执行错误"}
                      </button>
                    ))}
                  </div>
                  <span className="tabular-nums text-xs text-[var(--text-muted)]">
                    共 {sqlTotal.toLocaleString("zh-CN")} 条审计记录
                  </span>
                </div>

                <div className="dp-card overflow-hidden rounded-2xl">
                  <div className="overflow-x-auto">
                    <table className="min-w-full border-collapse text-left text-xs">
                      <thead className="bg-[var(--bg-canvas)] text-[var(--text-secondary)]">
                        <tr>
                          <th className="border-b border-[var(--border-hairline)] px-4 py-2.5 font-semibold">
                            时间
                          </th>
                          <th className="border-b border-[var(--border-hairline)] px-3 py-2.5 font-semibold">
                            用户 / 方言
                          </th>
                          <th className="border-b border-[var(--border-hairline)] px-3 py-2.5 font-semibold">
                            决策与 RLS
                          </th>
                          <th className="border-b border-[var(--border-hairline)] px-3 py-2.5 font-semibold">
                            SQL 摘要
                          </th>
                          <th className="border-b border-[var(--border-hairline)] px-3 py-2.5 text-right font-semibold">
                            行数 / 耗时
                          </th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-[var(--border-hairline)] bg-[var(--bg-surface)]">
                        {sqlLogs.length === 0 ? (
                          <tr>
                            <td colSpan={5} className="py-10 text-center text-[var(--text-muted)]">
                              {auditLoading ? "正在加载 SQL 审计日志..." : "暂无 SQL 审计日志。"}
                            </td>
                          </tr>
                        ) : (
                          sqlLogs.map((log) => {
                            const expanded = expandedSqlId === log.id;
                            return (
                              <tr
                                key={log.id}
                                onClick={() => setExpandedSqlId(expanded ? null : log.id)}
                                className="cursor-pointer hover:bg-[var(--bg-canvas)]/70"
                              >
                                <td className="tabular-nums whitespace-nowrap px-4 py-3 align-top text-[11px] text-[var(--text-muted)]">
                                  {formatDateTime(log.created_at)}
                                </td>
                                <td className="whitespace-nowrap px-3 py-3 align-top">
                                  <div className="font-mono text-[11px] text-[var(--text-primary)]">
                                    {log.user_id}
                                  </div>
                                  <div className="mt-0.5 text-[10px] uppercase text-[var(--text-muted)]">
                                    {log.dialect}
                                  </div>
                                </td>
                                <td className="whitespace-nowrap px-3 py-3 align-top">
                                  <div className="flex flex-wrap items-center gap-1">
                                    <span
                                      className={`rounded px-1.5 py-0.5 text-[11px] font-medium ${
                                        log.decision === "allowed"
                                          ? "bg-[var(--accent-soft)] text-[var(--accent-primary)]"
                                          : log.decision === "blocked"
                                            ? "bg-[var(--warn-bg)] text-amber-900"
                                            : "bg-[var(--danger-bg)] text-[var(--danger)]"
                                      }`}
                                    >
                                      {log.decision}
                                    </span>
                                    {log.rls_rewritten ? (
                                      <span className="inline-flex items-center gap-0.5 rounded bg-[var(--accent-soft)] px-1.5 py-0.5 text-[10px] font-medium text-[var(--accent-primary)]">
                                        <Lock className="h-2.5 w-2.5" />
                                        RLS
                                      </span>
                                    ) : null}
                                    {log.block_code ? (
                                      <span className="rounded bg-[var(--danger-bg)] px-1.5 py-0.5 font-mono text-[10px] text-[var(--danger)]">
                                        {log.block_code}
                                      </span>
                                    ) : null}
                                  </div>
                                </td>
                                <td className="max-w-md px-3 py-3 align-top">
                                  <div className="flex items-start gap-1">
                                    <ChevronDown
                                      className={`mt-0.5 h-3.5 w-3.5 shrink-0 text-[var(--text-muted)] transition ${
                                        expanded ? "rotate-180" : "-rotate-90"
                                      }`}
                                    />
                                    <code className="line-clamp-2 font-mono text-[11px] text-[var(--text-primary)]">
                                      {log.raw_sql}
                                    </code>
                                  </div>
                                  {expanded ? (
                                    <div
                                      className="mt-2.5 space-y-2"
                                      onClick={(e) => e.stopPropagation()}
                                    >
                                      <div>
                                        <div className="mb-1 text-[10px] font-semibold text-[var(--text-muted)]">
                                          原始 SQL
                                        </div>
                                        <pre className="overflow-x-auto rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-canvas)] p-2 font-mono text-[11px]">
                                          {log.raw_sql}
                                        </pre>
                                      </div>
                                      {log.rewritten_sql ? (
                                        <div>
                                          <div className="mb-1 text-[10px] font-semibold text-[var(--accent-primary)]">
                                            改写执行 SQL
                                          </div>
                                          <pre className="overflow-x-auto rounded-lg border border-teal-200 bg-[var(--accent-soft)]/50 p-2 font-mono text-[11px]">
                                            {log.rewritten_sql}
                                          </pre>
                                        </div>
                                      ) : null}
                                      {log.error_message ? (
                                        <div className="rounded-lg bg-[var(--danger-bg)] px-2.5 py-1.5 text-[11px] text-red-800">
                                          {log.error_message}
                                        </div>
                                      ) : null}
                                    </div>
                                  ) : null}
                                </td>
                                <td className="tabular-nums whitespace-nowrap px-3 py-3 text-right align-top text-[11px] text-[var(--text-secondary)]">
                                  <div>
                                    {log.row_count !== null && log.row_count !== undefined
                                      ? `${log.row_count.toLocaleString("zh-CN")} 行`
                                      : "—"}
                                  </div>
                                  <div className="text-[var(--text-muted)]">
                                    {log.elapsed_ms !== null && log.elapsed_ms !== undefined
                                      ? `${Math.round(log.elapsed_ms)}ms`
                                      : "—"}
                                  </div>
                                </td>
                              </tr>
                            );
                          })
                        )}
                      </tbody>
                    </table>
                  </div>
                </div>

                {sqlTotal > AUDIT_PAGE_SIZE ? (
                  <div className="flex items-center justify-between text-xs text-[var(--text-secondary)]">
                    <span className="tabular-nums">
                      第 {Math.floor(sqlOffset / AUDIT_PAGE_SIZE) + 1} /{" "}
                      {Math.ceil(sqlTotal / AUDIT_PAGE_SIZE)} 页
                    </span>
                    <div className="flex gap-1.5">
                      <button
                        type="button"
                        disabled={sqlOffset <= 0}
                        onClick={() => setSqlOffset((o) => Math.max(0, o - AUDIT_PAGE_SIZE))}
                        className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2.5 py-1 disabled:opacity-40"
                      >
                        <ChevronLeft className="h-3.5 w-3.5" />
                        上一页
                      </button>
                      <button
                        type="button"
                        disabled={sqlOffset + AUDIT_PAGE_SIZE >= sqlTotal}
                        onClick={() => setSqlOffset((o) => o + AUDIT_PAGE_SIZE)}
                        className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2.5 py-1 disabled:opacity-40"
                      >
                        下一页
                        <ChevronRight className="h-3.5 w-3.5" />
                      </button>
                    </div>
                  </div>
                ) : null}
              </div>
            ) : null}

            {/* Sub-tab 2: Audit Traces & Token Stats */}
            {auditSubTab === "traces" ? (
              <div className="space-y-3">
                <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
                  <div className="dp-card rounded-2xl p-4">
                    <div className="text-xs text-[var(--text-muted)]">审计链路总数</div>
                    <div className="tabular-nums mt-1.5 text-2xl font-semibold text-[var(--text-primary)]">
                      {tracesTotal.toLocaleString("zh-CN")}
                    </div>
                  </div>
                  <div className="dp-card rounded-2xl p-4">
                    <div className="text-xs text-[var(--text-muted)]">当前页累计 Token 消耗</div>
                    <div className="tabular-nums mt-1.5 text-2xl font-semibold text-[var(--text-primary)]">
                      {traceSummary.totalTokens.toLocaleString("zh-CN")}
                    </div>
                  </div>
                  <div className="dp-card rounded-2xl p-4">
                    <div className="text-xs text-[var(--text-muted)]">当前页平均耗时</div>
                    <div className="tabular-nums mt-1.5 text-2xl font-semibold text-[var(--text-primary)]">
                      {traceSummary.avgLatency.toLocaleString("zh-CN")} ms
                    </div>
                  </div>
                </div>

                <div className="flex items-center gap-2 text-xs">
                  <span className="text-[var(--text-muted)]">状态筛选：</span>
                  {["", "ok", "refused", "error"].map((st) => (
                    <button
                      key={st || "all"}
                      type="button"
                      onClick={() => {
                        setTraceStatusFilter(st);
                        setTracesOffset(0);
                      }}
                      className={`rounded-lg border px-2.5 py-1 text-xs font-medium ${
                        traceStatusFilter === st
                          ? "border-[var(--accent-primary)] bg-[var(--accent-soft)] text-[var(--accent-primary)]"
                          : "border-[var(--border-hairline)] bg-[var(--bg-surface)] text-[var(--text-secondary)]"
                      }`}
                    >
                      {st === "" ? "全部" : st}
                    </button>
                  ))}
                </div>

                <div className="dp-card overflow-hidden rounded-2xl">
                  <div className="overflow-x-auto">
                    <table className="min-w-full border-collapse text-left text-xs">
                      <thead className="bg-[var(--bg-canvas)] text-[var(--text-secondary)]">
                        <tr>
                          <th className="border-b border-[var(--border-hairline)] px-4 py-2.5 font-semibold">
                            Trace ID / 时间
                          </th>
                          <th className="border-b border-[var(--border-hairline)] px-3 py-2.5 font-semibold">
                            用户 / 部门
                          </th>
                          <th className="border-b border-[var(--border-hairline)] px-3 py-2.5 font-semibold">
                            模式 / 状态
                          </th>
                          <th className="border-b border-[var(--border-hairline)] px-3 py-2.5 font-semibold">
                            提问摘要
                          </th>
                          <th className="border-b border-[var(--border-hairline)] px-3 py-2.5 text-right font-semibold">
                            Token (总 / 提示 / 生成)
                          </th>
                          <th className="border-b border-[var(--border-hairline)] px-4 py-2.5 text-right font-semibold">
                            耗时
                          </th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-[var(--border-hairline)] bg-[var(--bg-surface)]">
                        {traces.length === 0 ? (
                          <tr>
                            <td colSpan={6} className="py-10 text-center text-[var(--text-muted)]">
                              {auditLoading ? "正在加载链路记录..." : "暂无链路统计记录。"}
                            </td>
                          </tr>
                        ) : (
                          traces.map((t) => (
                            <tr key={t.trace_id} className="hover:bg-[var(--bg-canvas)]/70">
                              <td className="whitespace-nowrap px-4 py-3">
                                <div className="font-mono text-[11px] font-medium text-[var(--text-primary)]">
                                  {t.trace_id}
                                </div>
                                <div className="tabular-nums mt-0.5 text-[10px] text-[var(--text-muted)]">
                                  {formatDateTime(t.started_at)}
                                </div>
                              </td>
                              <td className="whitespace-nowrap px-3 py-3">
                                <div className="font-mono text-[11px]">{t.user_id}</div>
                                <div className="text-[10px] text-[var(--text-muted)]">
                                  {t.dept_id}
                                </div>
                              </td>
                              <td className="whitespace-nowrap px-3 py-3">
                                <span className="mr-1 rounded bg-[var(--bg-subtle)] px-1.5 py-0.5 text-[10px] font-medium text-[var(--text-secondary)]">
                                  {t.mode}
                                </span>
                                <span
                                  className={`rounded px-1.5 py-0.5 text-[10px] font-medium ${
                                    t.status === "ok"
                                      ? "bg-[var(--accent-soft)] text-[var(--accent-primary)]"
                                      : t.status === "error"
                                        ? "bg-[var(--danger-bg)] text-[var(--danger)]"
                                        : "bg-[var(--warn-bg)] text-amber-900"
                                  }`}
                                >
                                  {t.status}
                                </span>
                              </td>
                              <td className="max-w-xs truncate px-3 py-3 text-[var(--text-primary)]">
                                {t.request_text}
                              </td>
                              <td className="tabular-nums whitespace-nowrap px-3 py-3 text-right font-mono text-[11px]">
                                <div className="font-semibold text-[var(--text-primary)]">
                                  {t.total_tokens.toLocaleString("zh-CN")}
                                </div>
                                <div className="text-[10px] text-[var(--text-muted)]">
                                  {t.prompt_tokens.toLocaleString("zh-CN")} /{" "}
                                  {t.completion_tokens.toLocaleString("zh-CN")}
                                </div>
                              </td>
                              <td className="tabular-nums whitespace-nowrap px-4 py-3 text-right font-mono text-[11px] text-[var(--text-secondary)]">
                                {Math.round(t.latency_ms).toLocaleString("zh-CN")} ms
                              </td>
                            </tr>
                          ))
                        )}
                      </tbody>
                    </table>
                  </div>
                </div>

                {tracesTotal > AUDIT_PAGE_SIZE ? (
                  <div className="flex items-center justify-between text-xs text-[var(--text-secondary)]">
                    <span className="tabular-nums">
                      第 {Math.floor(tracesOffset / AUDIT_PAGE_SIZE) + 1} /{" "}
                      {Math.ceil(tracesTotal / AUDIT_PAGE_SIZE)} 页
                    </span>
                    <div className="flex gap-1.5">
                      <button
                        type="button"
                        disabled={tracesOffset <= 0}
                        onClick={() => setTracesOffset((o) => Math.max(0, o - AUDIT_PAGE_SIZE))}
                        className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2.5 py-1 disabled:opacity-40"
                      >
                        <ChevronLeft className="h-3.5 w-3.5" />
                        上一页
                      </button>
                      <button
                        type="button"
                        disabled={tracesOffset + AUDIT_PAGE_SIZE >= tracesTotal}
                        onClick={() => setTracesOffset((o) => o + AUDIT_PAGE_SIZE)}
                        className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2.5 py-1 disabled:opacity-40"
                      >
                        下一页
                        <ChevronRight className="h-3.5 w-3.5" />
                      </button>
                    </div>
                  </div>
                ) : null}
              </div>
            ) : null}

            {/* Sub-tab 3: Datasources (zero password fields) */}
            {auditSubTab === "datasources" ? (
              <div className="space-y-3">
                <div className="flex items-center gap-2 rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-4 py-2.5 text-xs text-[var(--text-secondary)]">
                  <ShieldCheck className="h-4 w-4 text-[var(--accent-primary)]" />
                  <span>
                    数据源凭证均经对称加密落库，管理后台仅只读展示连接端点与安全配额元数据，绝不返回密码字段。
                  </span>
                </div>

                <div className="dp-card overflow-hidden rounded-2xl">
                  <div className="overflow-x-auto">
                    <table className="min-w-full border-collapse text-left text-xs">
                      <thead className="bg-[var(--bg-canvas)] text-[var(--text-secondary)]">
                        <tr>
                          <th className="border-b border-[var(--border-hairline)] px-4 py-2.5 font-semibold">
                            数据源名称
                          </th>
                          <th className="border-b border-[var(--border-hairline)] px-3 py-2.5 font-semibold">
                            引擎方言
                          </th>
                          <th className="border-b border-[var(--border-hairline)] px-3 py-2.5 font-semibold">
                            主机与端口
                          </th>
                          <th className="border-b border-[var(--border-hairline)] px-3 py-2.5 font-semibold">
                            目标库 / 只读账号
                          </th>
                          <th className="border-b border-[var(--border-hairline)] px-3 py-2.5 text-right font-semibold">
                            超时 / 分区 / 全表上限
                          </th>
                          <th className="border-b border-[var(--border-hairline)] px-4 py-2.5 text-right font-semibold">
                            状态
                          </th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-[var(--border-hairline)] bg-[var(--bg-surface)]">
                        {datasources.length === 0 ? (
                          <tr>
                            <td colSpan={6} className="py-10 text-center text-[var(--text-muted)]">
                              {auditLoading ? "正在加载数据源..." : "暂无已配置的数据源。"}
                            </td>
                          </tr>
                        ) : (
                          datasources.map((ds) => (
                            <tr key={ds.id} className="hover:bg-[var(--bg-canvas)]/70">
                              <td className="px-4 py-3 font-medium text-[var(--text-primary)]">
                                <div className="flex items-center gap-2">
                                  <Database className="h-3.5 w-3.5 text-[var(--accent-primary)]" />
                                  <span>{ds.name}</span>
                                </div>
                              </td>
                              <td className="px-3 py-3">
                                <span className="rounded bg-[var(--bg-subtle)] px-2 py-0.5 font-mono text-[11px] uppercase text-[var(--text-secondary)]">
                                  {ds.dialect}
                                </span>
                              </td>
                              <td className="tabular-nums px-3 py-3 font-mono text-[11px] text-[var(--text-primary)]">
                                {ds.host}:{ds.port}
                              </td>
                              <td className="px-3 py-3 font-mono text-[11px] text-[var(--text-secondary)]">
                                {ds.database} · {ds.username}
                              </td>
                              <td className="tabular-nums whitespace-nowrap px-3 py-3 text-right font-mono text-[11px] text-[var(--text-secondary)]">
                                {ds.query_timeout_sec}s / {ds.max_partitions} 分区 /{" "}
                                {ds.max_full_scan_rows.toLocaleString("zh-CN")} 行
                              </td>
                              <td className="whitespace-nowrap px-4 py-3 text-right">
                                <span
                                  className={`rounded-full px-2.5 py-0.5 text-[11px] font-medium ${
                                    ds.is_active
                                      ? "bg-[var(--accent-soft)] text-[var(--accent-primary)]"
                                      : "bg-[var(--bg-subtle)] text-[var(--text-muted)]"
                                  }`}
                                >
                                  {ds.is_active ? "运行中" : "已停用"}
                                </span>
                              </td>
                            </tr>
                          ))
                        )}
                      </tbody>
                    </table>
                  </div>
                </div>
              </div>
            ) : null}

            {/* Sub-tab 4: Semantic Tables Catalog */}
            {auditSubTab === "tables" ? (
              <div className="space-y-3">
                <div className="dp-card overflow-hidden rounded-2xl">
                  <div className="overflow-x-auto">
                    <table className="min-w-full border-collapse text-left text-xs">
                      <thead className="bg-[var(--bg-canvas)] text-[var(--text-secondary)]">
                        <tr>
                          <th className="border-b border-[var(--border-hairline)] px-4 py-2.5 font-semibold">
                            数据表 (table_fqn)
                          </th>
                          <th className="border-b border-[var(--border-hairline)] px-3 py-2.5 font-semibold">
                            方言 / 表角色
                          </th>
                          <th className="border-b border-[var(--border-hairline)] px-3 py-2.5 font-semibold">
                            分区键
                          </th>
                          <th className="border-b border-[var(--border-hairline)] px-3 py-2.5 text-right font-semibold">
                            字段数 / 估算行数
                          </th>
                          <th className="border-b border-[var(--border-hairline)] px-4 py-2.5 text-right font-semibold">
                            状态 / 版本
                          </th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-[var(--border-hairline)] bg-[var(--bg-surface)]">
                        {semanticTables.length === 0 ? (
                          <tr>
                            <td colSpan={5} className="py-10 text-center text-[var(--text-muted)]">
                              {auditLoading ? "正在加载语义表目录..." : "暂无语义表记录。"}
                            </td>
                          </tr>
                        ) : (
                          semanticTables.map((tbl) => (
                            <tr key={tbl.id} className="hover:bg-[var(--bg-canvas)]/70">
                              <td className="px-4 py-3">
                                <div className="font-mono font-medium text-[var(--text-primary)]">
                                  {tbl.table_fqn}
                                </div>
                                <div className="mt-0.5 text-[11px] text-[var(--text-secondary)]">
                                  {tbl.display_name}
                                  {tbl.description ? ` · ${tbl.description}` : ""}
                                </div>
                              </td>
                              <td className="whitespace-nowrap px-3 py-3">
                                <span className="mr-1 rounded bg-[var(--bg-subtle)] px-1.5 py-0.5 font-mono text-[10px] uppercase text-[var(--text-secondary)]">
                                  {tbl.dialect}
                                </span>
                                <span className="rounded bg-[var(--accent-soft)] px-1.5 py-0.5 text-[10px] font-medium text-[var(--accent-primary)]">
                                  {tbl.table_role}
                                </span>
                              </td>
                              <td className="whitespace-nowrap px-3 py-3 font-mono text-[11px] text-[var(--text-secondary)]">
                                {tbl.partition_column || "—"}
                              </td>
                              <td className="tabular-nums whitespace-nowrap px-3 py-3 text-right font-mono text-[11px] text-[var(--text-secondary)]">
                                <div>
                                  {tbl.column_count !== undefined ? `${tbl.column_count} 列` : "—"}
                                </div>
                                <div className="text-[10px] text-[var(--text-muted)]">
                                  {tbl.row_count_estimate !== null &&
                                  tbl.row_count_estimate !== undefined
                                    ? `≈ ${tbl.row_count_estimate.toLocaleString("zh-CN")} 行`
                                    : "—"}
                                </div>
                              </td>
                              <td className="whitespace-nowrap px-4 py-3 text-right">
                                <span className="rounded-full bg-[var(--accent-soft)] px-2 py-0.5 text-[10px] font-medium text-[var(--accent-primary)]">
                                  {tbl.status}
                                </span>
                                <div className="mt-0.5 font-mono text-[10px] text-[var(--text-muted)]">
                                  {tbl.semantic_version}
                                </div>
                              </td>
                            </tr>
                          ))
                        )}
                      </tbody>
                    </table>
                  </div>
                </div>

                {tablesTotal > AUDIT_PAGE_SIZE ? (
                  <div className="flex items-center justify-between text-xs text-[var(--text-secondary)]">
                    <span className="tabular-nums">
                      第 {Math.floor(tablesOffset / AUDIT_PAGE_SIZE) + 1} /{" "}
                      {Math.ceil(tablesTotal / AUDIT_PAGE_SIZE)} 页
                    </span>
                    <div className="flex gap-1.5">
                      <button
                        type="button"
                        disabled={tablesOffset <= 0}
                        onClick={() => setTablesOffset((o) => Math.max(0, o - AUDIT_PAGE_SIZE))}
                        className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2.5 py-1 disabled:opacity-40"
                      >
                        <ChevronLeft className="h-3.5 w-3.5" />
                        上一页
                      </button>
                      <button
                        type="button"
                        disabled={tablesOffset + AUDIT_PAGE_SIZE >= tablesTotal}
                        onClick={() => setTablesOffset((o) => o + AUDIT_PAGE_SIZE)}
                        className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2.5 py-1 disabled:opacity-40"
                      >
                        下一页
                        <ChevronRight className="h-3.5 w-3.5" />
                      </button>
                    </div>
                  </div>
                ) : null}
              </div>
            ) : null}
          </div>
        ) : null}
      </main>

      {/* Slide-over Approval & Permissions Configuration Drawer */}
      {editingUser ? (
        <div
          role="dialog"
          aria-modal="true"
          aria-label="审批与权限配置抽屉"
          className="fixed inset-0 z-50 flex justify-end bg-slate-900/30 backdrop-blur-[1px]"
          onClick={() => setEditingUser(null)}
        >
          <div
            className="flex h-full w-full max-w-xl flex-col border-l border-[var(--border-hairline)] bg-[var(--bg-surface)] shadow-2xl"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between border-b border-[var(--border-hairline)] px-5 py-4">
              <div>
                <h2 className="text-base font-semibold text-[var(--text-primary)]">
                  {editingUser.status === "pending_approval"
                    ? "账号审批与初始授权"
                    : "编辑账号权限配置"}
                </h2>
                <p className="mt-0.5 font-mono text-xs text-[var(--text-muted)]">
                  {editingUser.display_name} · {editingUser.email}
                </p>
              </div>
              <button
                type="button"
                onClick={() => setEditingUser(null)}
                aria-label="关闭配置抽屉"
                className="rounded-lg p-1.5 text-[var(--text-muted)] hover:bg-[var(--bg-subtle)] hover:text-[var(--text-primary)]"
              >
                <X className="h-4 w-4" />
              </button>
            </div>

            <div className="flex-1 space-y-5 overflow-y-auto p-5 text-xs">
              {editingUser.apply_reason ? (
                <div className="rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-canvas)] p-3.5">
                  <div className="text-[11px] font-medium text-[var(--text-muted)]">
                    用户申请理由（申请部门：{editingUser.requested_dept || "未填写"}）
                  </div>
                  <div className="mt-1 leading-relaxed text-[var(--text-primary)]">
                    {editingUser.apply_reason}
                  </div>
                </div>
              ) : null}

              {drawerError ? (
                <div className="flex items-center gap-2 rounded-xl border border-red-200 bg-[var(--danger-bg)] px-3.5 py-2.5 text-red-800">
                  <AlertCircle className="h-4 w-4 shrink-0 text-[var(--danger)]" />
                  <span>{drawerError}</span>
                </div>
              ) : null}

              {/* Department */}
              <div>
                <label
                  htmlFor="admin-dept"
                  className="mb-1.5 block font-semibold text-[var(--text-secondary)]"
                >
                  所属部门 (dept_id)
                </label>
                <input
                  id="admin-dept"
                  type="text"
                  value={drawerDept}
                  onChange={(e) => setDrawerDept(e.target.value)}
                  placeholder="例如：growth / subscription / platform"
                  className="w-full rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3 py-2 text-xs text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)]"
                />
              </div>

              {/* Roles Multi-select */}
              <div>
                <div className="mb-1.5 font-semibold text-[var(--text-secondary)]">
                  分配角色（决定可查表、可查列与 PII 保护策略）
                </div>
                <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                  {roles.map((role) => {
                    const checked = drawerRoleIds.includes(role.id);
                    return (
                      <label
                        key={role.id}
                        className={`flex cursor-pointer items-start gap-2.5 rounded-xl border p-3 transition ${
                          checked
                            ? "border-[var(--accent-primary)] bg-[var(--accent-soft)]/70"
                            : "border-[var(--border-hairline)] bg-[var(--bg-canvas)] hover:border-[var(--border-strong)]"
                        }`}
                      >
                        <input
                          type="checkbox"
                          checked={checked}
                          onChange={() => toggleRoleSelection(role.id)}
                          className="mt-0.5 h-3.5 w-3.5 accent-[var(--accent-primary)]"
                        />
                        <div className="min-w-0">
                          <div className="font-semibold text-[var(--text-primary)]">
                            {role.display_name}
                          </div>
                          <div className="font-mono text-[10px] text-[var(--text-muted)]">
                            {role.role_key} · {role.table_grants.length} 张表
                          </div>
                        </div>
                      </label>
                    );
                  })}
                </div>
              </div>

              {/* Admin Toggle */}
              <label className="flex cursor-pointer items-start gap-2.5 rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-canvas)] p-3">
                <input
                  type="checkbox"
                  checked={drawerIsAdmin}
                  onChange={(e) => setDrawerIsAdmin(e.target.checked)}
                  className="mt-0.5 h-3.5 w-3.5 accent-[var(--accent-primary)]"
                />
                <div>
                  <div className="font-semibold text-[var(--text-primary)]">
                    授予管理员权限 (is_admin)
                  </div>
                  <div className="mt-0.5 text-[11px] text-[var(--text-muted)]">
                    允许访问管理控制台、审批新注册用户、配置权限及查看只读审计日志。
                  </div>
                </div>
              </label>

              {/* User-level RLS Scopes Editor */}
              <div>
                <div className="mb-2 flex items-center justify-between">
                  <div>
                    <div className="font-semibold text-[var(--text-secondary)]">
                      用户级行权限范围 (user_rls_scopes)
                    </div>
                    <div className="text-[11px] text-[var(--text-muted)]">
                      table_fqn 填 <code>*</code> 可作为该用户跨表通配规则；多个值用英文逗号分隔。
                    </div>
                  </div>
                  <button
                    type="button"
                    onClick={() => setDrawerScopes((prev) => [...prev, makeEmptyScopeRow()])}
                    className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2.5 py-1 text-[11px] font-medium text-[var(--accent-primary)] hover:bg-[var(--accent-soft)]"
                  >
                    <Plus className="h-3 w-3" />
                    <span>新增规则</span>
                  </button>
                </div>

                {drawerScopes.length === 0 ? (
                  <div className="rounded-xl border border-dashed border-[var(--border-strong)] p-4 text-center text-[11px] text-[var(--text-muted)]">
                    暂未配置用户级行过滤。若角色包含必填 RLS 列且未配置此处规则，对应表将按 Fail-Closed 原则自动隐藏。
                  </div>
                ) : (
                  <div className="space-y-2.5">
                    {drawerScopes.map((row) => (
                      <div
                        key={row.localId}
                        className="rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-canvas)] p-3"
                      >
                        <div className="grid grid-cols-1 gap-2 sm:grid-cols-12">
                          <div className="sm:col-span-4">
                            <label className="mb-1 block text-[10px] text-[var(--text-muted)]">
                              目标表 (table_fqn)
                            </label>
                            <input
                              type="text"
                              value={row.table_fqn}
                              onChange={(e) =>
                                updateScopeRow(row.localId, { table_fqn: e.target.value })
                              }
                              placeholder="*"
                              className="w-full rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2 py-1.5 font-mono text-[11px] outline-none focus:border-[var(--accent-primary)]"
                            />
                          </div>
                          <div className="sm:col-span-3">
                            <label className="mb-1 block text-[10px] text-[var(--text-muted)]">
                              过滤列 (column)
                            </label>
                            <input
                              type="text"
                              disabled={row.allow_all_rows}
                              value={row.column_name}
                              onChange={(e) =>
                                updateScopeRow(row.localId, { column_name: e.target.value })
                              }
                              placeholder="country"
                              className="w-full rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2 py-1.5 font-mono text-[11px] outline-none focus:border-[var(--accent-primary)] disabled:opacity-50"
                            />
                          </div>
                          <div className="sm:col-span-2">
                            <label className="mb-1 block text-[10px] text-[var(--text-muted)]">
                              操作符
                            </label>
                            <select
                              disabled={row.allow_all_rows}
                              value={row.op}
                              onChange={(e) =>
                                updateScopeRow(row.localId, {
                                  op: e.target.value === "in" ? "in" : "eq",
                                })
                              }
                              className="w-full rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2 py-1.5 font-mono text-[11px] outline-none focus:border-[var(--accent-primary)] disabled:opacity-50"
                            >
                              <option value="eq">eq</option>
                              <option value="in">in</option>
                            </select>
                          </div>
                          <div className="sm:col-span-3">
                            <label className="mb-1 block text-[10px] text-[var(--text-muted)]">
                              允许值（逗号分隔）
                            </label>
                            <input
                              type="text"
                              disabled={row.allow_all_rows}
                              value={row.valuesText}
                              onChange={(e) =>
                                updateScopeRow(row.localId, { valuesText: e.target.value })
                              }
                              placeholder="US, UK"
                              className="w-full rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2 py-1.5 font-mono text-[11px] outline-none focus:border-[var(--accent-primary)] disabled:opacity-50"
                            />
                          </div>
                        </div>

                        <div className="mt-2 flex items-center justify-between">
                          <label className="inline-flex cursor-pointer items-center gap-1.5 text-[11px] text-[var(--text-secondary)]">
                            <input
                              type="checkbox"
                              checked={row.allow_all_rows}
                              onChange={(e) =>
                                updateScopeRow(row.localId, {
                                  allow_all_rows: e.target.checked,
                                })
                              }
                              className="h-3.5 w-3.5 accent-[var(--accent-primary)]"
                            />
                            <span>允许查看目标表全部行 (allow_all_rows)</span>
                          </label>
                          <button
                            type="button"
                            onClick={() =>
                              setDrawerScopes((prev) =>
                                prev.filter((item) => item.localId !== row.localId),
                              )
                            }
                            aria-label="删除行权限规则"
                            className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[11px] text-[var(--text-muted)] hover:bg-red-50 hover:text-[var(--danger)]"
                          >
                            <Trash2 className="h-3 w-3" />
                            <span>移除</span>
                          </button>
                        </div>
                      </div>
                    ))}
                  </div>
                )}
              </div>

              {drawerShowReject ? (
                <div className="rounded-xl border border-red-200 bg-[var(--danger-bg)] p-3.5">
                  <div className="mb-1.5 font-semibold text-red-900">拒绝注册申请（可选填说明）</div>
                  <input
                    type="text"
                    value={drawerRejectReason}
                    onChange={(e) => setDrawerRejectReason(e.target.value)}
                    placeholder="例如：请核实申请部门后再重新提交"
                    className="w-full rounded-lg border border-red-200 bg-white px-3 py-1.5 text-xs outline-none"
                  />
                  <div className="mt-2 flex items-center gap-2">
                    <button
                      type="button"
                      disabled={drawerBusy}
                      onClick={() => void handleRejectUser()}
                      className="rounded-lg bg-[var(--danger)] px-3 py-1.5 text-xs font-medium text-white hover:bg-red-700 disabled:opacity-50"
                    >
                      确认拒绝
                    </button>
                    <button
                      type="button"
                      onClick={() => setDrawerShowReject(false)}
                      className="rounded-lg bg-white px-3 py-1.5 text-xs text-[var(--text-secondary)] ring-1 ring-[var(--border-hairline)]"
                    >
                      取消
                    </button>
                  </div>
                </div>
              ) : null}
            </div>

            {/* Drawer Footer */}
            <div className="flex flex-wrap items-center justify-between gap-2 border-t border-[var(--border-hairline)] bg-[var(--bg-canvas)] px-5 py-3.5">
              {editingUser.status === "pending_approval" ? (
                <>
                  <button
                    type="button"
                    disabled={drawerBusy}
                    onClick={() => setDrawerShowReject(true)}
                    className="rounded-xl border border-red-200 bg-[var(--danger-bg)] px-3.5 py-2 text-xs font-medium text-[var(--danger)] hover:bg-red-100 disabled:opacity-50"
                  >
                    拒绝申请
                  </button>
                  <button
                    type="button"
                    disabled={drawerBusy}
                    onClick={() => void handleApproveUser()}
                    className="inline-flex items-center gap-1.5 rounded-xl bg-[var(--accent-primary)] px-4 py-2 text-xs font-medium text-white shadow-2xs hover:bg-[var(--accent-hover)] disabled:opacity-50"
                  >
                    {drawerBusy ? (
                      <Loader2 className="h-3.5 w-3.5 animate-spin" />
                    ) : (
                      <Check className="h-3.5 w-3.5" />
                    )}
                    <span>通过审批并生效</span>
                  </button>
                </>
              ) : (
                <>
                  <div className="flex items-center gap-2">
                    {editingUser.status === "active" && editingUser.id !== currentUser.id ? (
                      <button
                        type="button"
                        disabled={drawerBusy}
                        onClick={() => void handleToggleUserStatus(editingUser, "disabled")}
                        className="rounded-xl border border-red-200 bg-[var(--danger-bg)] px-3 py-2 text-xs font-medium text-[var(--danger)] hover:bg-red-100 disabled:opacity-50"
                      >
                        禁用账号
                      </button>
                    ) : null}
                    {editingUser.status === "disabled" ? (
                      <button
                        type="button"
                        disabled={drawerBusy}
                        onClick={() => void handleToggleUserStatus(editingUser, "active")}
                        className="rounded-xl border border-teal-200 bg-[var(--accent-soft)] px-3 py-2 text-xs font-medium text-[var(--accent-primary)]"
                      >
                        启用账号
                      </button>
                    ) : null}
                  </div>
                  <button
                    type="button"
                    disabled={drawerBusy}
                    onClick={() => void handleSavePermissions()}
                    className="inline-flex items-center gap-1.5 rounded-xl bg-[var(--accent-primary)] px-4 py-2 text-xs font-medium text-white shadow-2xs hover:bg-[var(--accent-hover)] disabled:opacity-50"
                  >
                    {drawerBusy ? (
                      <Loader2 className="h-3.5 w-3.5 animate-spin" />
                    ) : (
                      <Check className="h-3.5 w-3.5" />
                    )}
                    <span>保存权限变更</span>
                  </button>
                </>
              )}
            </div>
          </div>
        </div>
      ) : null}
    </div>
  );
}
