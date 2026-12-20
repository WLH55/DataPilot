"use client";

import { useState } from "react";
import Link from "next/link";
import {
  AlertTriangle,
  BarChart3,
  Building2,
  Check,
  Database,
  FileBarChart2,
  History,
  Lock,
  LogOut,
  MessageSquare,
  PanelLeftClose,
  PanelLeftOpen,
  Plus,
  Power,
  Settings2,
  Shield,
  ShieldAlert,
  Sliders,
  Trash2,
  X,
} from "lucide-react";
import type {
  AuthUser,
  ChatSessionSummary,
  PreferencesResponse,
  ReportSummary,
  UserPreferenceRecord,
} from "@/lib/types";

interface WorkbenchSidebarProps {
  user: AuthUser;
  sessions: ChatSessionSummary[];
  reports: ReportSummary[];
  activeSessionId: string | null;
  activeReportTurnId: string | null;
  preferences: PreferencesResponse | null;
  collapsed: boolean;
  onToggleCollapse: () => void;
  onNewChat: () => void;
  onSelectSession: (sessionId: string) => void;
  onDeleteSession: (sessionId: string) => Promise<void>;
  onSelectReport: (report: ReportSummary) => void;
  onConfirmPreference: (id: string) => Promise<void>;
  onDeactivatePreference: (id: string) => Promise<void>;
  onDeletePreference: (id: string) => Promise<void>;
  onLogout: () => Promise<void>;
  permissionsModalOpen: boolean;
  onPermissionsModalOpenChange: (open: boolean) => void;
  onOpenDepartments?: () => void;
}

function formatShortDate(iso: string): string {
  if (!iso) return "";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) {
    return iso.slice(0, 10);
  }
  const month = String(date.getMonth() + 1).padStart(2, "0");
  const day = String(date.getDate()).padStart(2, "0");
  const hour = String(date.getHours()).padStart(2, "0");
  const min = String(date.getMinutes()).padStart(2, "0");
  return `${month}-${day} ${hour}:${min}`;
}

function formatPreferenceValue(value: unknown): string {
  if (value === null || value === undefined) return "—";
  if (typeof value === "string" || typeof value === "number" || typeof value === "boolean") {
    return String(value);
  }
  try {
    return JSON.stringify(value);
  } catch {
    return String(value);
  }
}

function formatRowFilter(col: string, op: string, values: (string | number | boolean)[]): string {
  if (op === "eq" && values.length === 1) {
    return `${col} = ${String(values[0])}`;
  }
  return `${col} IN (${values.map(String).join(", ")})`;
}

export function WorkbenchSidebar({
  user,
  sessions,
  reports,
  activeSessionId,
  activeReportTurnId,
  preferences,
  collapsed,
  onToggleCollapse,
  onNewChat,
  onSelectSession,
  onDeleteSession,
  onSelectReport,
  onConfirmPreference,
  onDeactivatePreference,
  onDeletePreference,
  onLogout,
  permissionsModalOpen,
  onPermissionsModalOpenChange,
  onOpenDepartments,
}: WorkbenchSidebarProps) {
  const [activeTab, setActiveTab] = useState<"sessions" | "reports">("sessions");
  const [preferencesOpen, setPreferencesOpen] = useState(false);
  const [deletingSessionId, setDeletingSessionId] = useState<string | null>(null);
  const [busyPrefId, setBusyPrefId] = useState<string | null>(null);

  const initials = (user.display_name || user.email || "U").trim().slice(0, 1).toUpperCase();
  const userPrefs = preferences?.user_preferences ?? [];
  const deptPrefs = preferences?.department_preferences ?? [];
  const activeUserPrefCount = userPrefs.filter((p) => p.status === "active").length;
  const proposedPrefCount = userPrefs.filter((p) => p.status === "proposed").length;

  async function handleDeleteSessionClick(
    e: React.MouseEvent<HTMLButtonElement>,
    sessionId: string,
  ) {
    e.stopPropagation();
    setDeletingSessionId(sessionId);
    try {
      await onDeleteSession(sessionId);
    } finally {
      setDeletingSessionId(null);
    }
  }

  async function runPrefAction(id: string, fn: (prefId: string) => Promise<void>) {
    setBusyPrefId(id);
    try {
      await fn(id);
    } finally {
      setBusyPrefId(null);
    }
  }

  return (
    <>
      <aside
        className={`flex h-full shrink-0 flex-col border-r border-[var(--border-hairline)] bg-[var(--bg-surface)] transition-[width] duration-200 ${
          collapsed ? "w-[56px]" : "w-[260px]"
        }`}
      >
        {/* Top brand + collapse + new chat */}
        <div className="flex flex-col gap-2.5 border-b border-[var(--border-hairline)] p-3">
          <div className={`flex items-center ${collapsed ? "justify-center" : "justify-between"}`}>
            {!collapsed ? (
              <div className="flex items-center gap-2 overflow-hidden">
                <div className="flex h-7 w-7 shrink-0 items-center justify-center rounded-lg bg-[var(--accent-primary)] text-white shadow-2xs">
                  <BarChart3 className="h-4 w-4" />
                </div>
                <div className="min-w-0">
                  <div className="truncate text-sm font-semibold tracking-tight text-[var(--text-primary)]">
                    DataPilot
                  </div>
                  <div className="truncate text-[11px] text-[var(--text-muted)]">
                    智能问数工作台
                  </div>
                </div>
              </div>
            ) : null}

            <button
              type="button"
              onClick={onToggleCollapse}
              title={collapsed ? "展开侧边栏" : "收起侧边栏"}
              aria-label={collapsed ? "展开侧边栏" : "收起侧边栏"}
              className="rounded-lg p-1.5 text-[var(--text-muted)] transition hover:bg-[var(--bg-subtle)] hover:text-[var(--text-primary)]"
            >
              {collapsed ? (
                <PanelLeftOpen className="h-4 w-4" />
              ) : (
                <PanelLeftClose className="h-4 w-4" />
              )}
            </button>
          </div>

          <button
            type="button"
            onClick={onNewChat}
            title="新建分析"
            className={`flex items-center justify-center gap-1.5 rounded-xl bg-[var(--accent-primary)] text-xs font-medium text-white shadow-2xs transition hover:bg-[var(--accent-hover)] ${
              collapsed ? "h-8 w-8 self-center p-0" : "w-full px-3 py-2"
            }`}
          >
            <Plus className="h-4 w-4 shrink-0" />
            {!collapsed ? <span>新建分析</span> : null}
          </button>
        </div>

        {/* Middle: Dual tabs or collapsed icons */}
        {collapsed ? (
          <div className="flex flex-1 flex-col items-center gap-2 py-3">
            <button
              type="button"
              onClick={() => {
                setActiveTab("sessions");
                onToggleCollapse();
              }}
              title={`历史对话 (${sessions.length})`}
              className={`rounded-lg p-2 transition ${
                activeTab === "sessions"
                  ? "bg-[var(--accent-soft)] text-[var(--accent-primary)]"
                  : "text-[var(--text-muted)] hover:bg-[var(--bg-subtle)] hover:text-[var(--text-primary)]"
              }`}
            >
              <History className="h-4 w-4" />
            </button>
            <button
              type="button"
              onClick={() => {
                setActiveTab("reports");
                onToggleCollapse();
              }}
              title={`我的报告 (${reports.length})`}
              className={`rounded-lg p-2 transition ${
                activeTab === "reports"
                  ? "bg-[var(--accent-soft)] text-[var(--accent-primary)]"
                  : "text-[var(--text-muted)] hover:bg-[var(--bg-subtle)] hover:text-[var(--text-primary)]"
              }`}
            >
              <FileBarChart2 className="h-4 w-4" />
            </button>
          </div>
        ) : (
          <div className="flex min-h-0 flex-1 flex-col">
            <div className="px-3 pt-2.5 pb-2">
              <div className="grid grid-cols-2 rounded-xl bg-[var(--bg-subtle)] p-0.5 text-xs">
                <button
                  type="button"
                  onClick={() => setActiveTab("sessions")}
                  className={`flex items-center justify-center gap-1.5 rounded-[10px] py-1.5 font-medium transition ${
                    activeTab === "sessions"
                      ? "bg-[var(--bg-surface)] text-[var(--text-primary)] shadow-2xs"
                      : "text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                  }`}
                >
                  <MessageSquare className="h-3.5 w-3.5" />
                  <span>历史对话</span>
                  <span className="tabular-nums text-[10px] text-[var(--text-muted)]">
                    {sessions.length}
                  </span>
                </button>
                <button
                  type="button"
                  onClick={() => setActiveTab("reports")}
                  className={`flex items-center justify-center gap-1.5 rounded-[10px] py-1.5 font-medium transition ${
                    activeTab === "reports"
                      ? "bg-[var(--bg-surface)] text-[var(--text-primary)] shadow-2xs"
                      : "text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                  }`}
                >
                  <FileBarChart2 className="h-3.5 w-3.5" />
                  <span>我的报告</span>
                  <span className="tabular-nums text-[10px] text-[var(--text-muted)]">
                    {reports.length}
                  </span>
                </button>
              </div>
            </div>

            <div className="min-h-0 flex-1 overflow-y-auto px-2 pb-3">
              {activeTab === "sessions" ? (
                sessions.length === 0 ? (
                  <div className="px-3 py-8 text-center text-xs text-[var(--text-muted)]">
                    暂无历史对话，在右侧开始一次数据提问吧。
                  </div>
                ) : (
                  <ul className="space-y-1">
                    {sessions.map((session) => {
                      const isActive = session.session_id === activeSessionId;
                      const isInterrupted = Boolean(session.pending_interrupt);
                      return (
                        <li key={session.session_id}>
                          <div
                            role="button"
                            tabIndex={0}
                            onClick={() => onSelectSession(session.session_id)}
                            onKeyDown={(e) => {
                              if (e.key === "Enter" || e.key === " ") {
                                e.preventDefault();
                                onSelectSession(session.session_id);
                              }
                            }}
                            className={`group flex cursor-pointer items-start justify-between gap-2 rounded-xl px-2.5 py-2 transition ${
                              isActive
                                ? "bg-[var(--accent-soft)] text-[var(--text-primary)] ring-1 ring-inset ring-teal-600/20"
                                : "text-[var(--text-secondary)] hover:bg-[var(--bg-subtle)]/70 hover:text-[var(--text-primary)]"
                            }`}
                          >
                            <div className="min-w-0 flex-1">
                              <div className="truncate text-xs font-medium text-[var(--text-primary)]">
                                {session.title || "未命名对话"}
                              </div>
                              <div className="mt-1 flex items-center gap-1.5 text-[11px] text-[var(--text-muted)]">
                                <span className="tabular-nums">
                                  {formatShortDate(session.updated_at || session.created_at)}
                                </span>
                                {isInterrupted ? (
                                  <span className="rounded bg-[var(--warn-bg)] px-1 py-0.2 text-[10px] font-medium text-[var(--warn-amber)]">
                                    待确认
                                  </span>
                                ) : null}
                              </div>
                            </div>
                            <button
                              type="button"
                              disabled={deletingSessionId === session.session_id}
                              onClick={(e) => void handleDeleteSessionClick(e, session.session_id)}
                              title="删除对话"
                              aria-label="删除对话"
                              className="shrink-0 rounded-md p-1 text-[var(--text-muted)] opacity-0 transition hover:bg-red-50 hover:text-[var(--danger)] group-hover:opacity-100 focus:opacity-100 disabled:opacity-50"
                            >
                              <Trash2 className="h-3.5 w-3.5" />
                            </button>
                          </div>
                        </li>
                      );
                    })}
                  </ul>
                )
              ) : reports.length === 0 ? (
                <div className="px-3 py-8 text-center text-xs text-[var(--text-muted)]">
                  暂无已保存报告。生成图表或 Deep 深度分析后将自动沉淀至此。
                </div>
              ) : (
                <ul className="space-y-1.5">
                  {reports.map((report) => {
                    const isActive = report.turn_id === activeReportTurnId;
                    return (
                      <li key={report.turn_id}>
                        <button
                          type="button"
                          onClick={() => onSelectReport(report)}
                          className={`w-full rounded-xl border px-2.5 py-2 text-left transition ${
                            isActive
                              ? "border-teal-600/30 bg-[var(--accent-soft)]"
                              : "border-transparent bg-transparent hover:border-[var(--border-hairline)] hover:bg-[var(--bg-canvas)]"
                          }`}
                        >
                          <div className="line-clamp-2 text-xs font-medium text-[var(--text-primary)]">
                            {report.report_title || report.question}
                          </div>
                          <div className="mt-1.5 flex flex-wrap items-center gap-1.5 text-[11px] text-[var(--text-muted)]">
                            <span className="rounded bg-[var(--bg-subtle)] px-1.5 py-0.5 text-[10px] font-medium text-[var(--text-secondary)]">
                              {report.resolved_mode === "deep" ? "Deep" : "Fast"}
                            </span>
                            <span className="tabular-nums">
                              {report.chart_count} 张图表
                            </span>
                            <span>·</span>
                            <span className="tabular-nums">
                              {formatShortDate(report.created_at)}
                            </span>
                            {report.risk_banner ? (
                              <AlertTriangle className="h-3 w-3 text-[var(--warn-amber)]" />
                            ) : null}
                          </div>
                        </button>
                      </li>
                    );
                  })}
                </ul>
              )}
            </div>
          </div>
        )}

        {/* Footer controls */}
        <div className="border-t border-[var(--border-hairline)] p-2.5">
          {collapsed ? (
            <div className="flex flex-col items-center gap-1.5">
              <button
                type="button"
                onClick={() => onPermissionsModalOpenChange(true)}
                title={`${user.display_name} · 查看权限范围`}
                className="flex h-8 w-8 items-center justify-center rounded-full bg-[var(--accent-soft)] text-xs font-semibold text-[var(--accent-primary)] ring-1 ring-teal-600/20"
              >
                {initials}
              </button>
              <button
                type="button"
                onClick={() => setPreferencesOpen(true)}
                title="个人偏好管理"
                className="rounded-lg p-1.5 text-[var(--text-muted)] hover:bg-[var(--bg-subtle)] hover:text-[var(--text-primary)]"
              >
                <Sliders className="h-4 w-4" />
              </button>
              {user.is_admin || (user.managed_departments?.length ?? 0) > 0 ? (
                <Link
                  href="/admin"
                  title={user.is_admin ? "管理后台" : "部门管理"}
                  className="rounded-lg p-1.5 text-[var(--text-muted)] hover:bg-[var(--bg-subtle)] hover:text-[var(--accent-primary)]"
                >
                  <Settings2 className="h-4 w-4" />
                </Link>
              ) : null}
              <button
                type="button"
                onClick={() => void onLogout()}
                title="退出登录"
                className="rounded-lg p-1.5 text-[var(--text-muted)] hover:bg-red-50 hover:text-[var(--danger)]"
              >
                <LogOut className="h-4 w-4" />
              </button>
            </div>
          ) : (
            <div className="space-y-1.5">
              <div className="flex items-center gap-1.5">
                <button
                  type="button"
                  onClick={() => onPermissionsModalOpenChange(true)}
                  className="flex flex-1 items-center gap-2 rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-canvas)] px-2.5 py-2 text-left transition hover:border-[var(--accent-primary)]/40 hover:bg-[var(--accent-soft)]/50"
                >
                  <div className="flex h-7 w-7 shrink-0 items-center justify-center rounded-full bg-[var(--accent-primary)] text-xs font-semibold text-white">
                    {initials}
                  </div>
                  <div className="min-w-0 flex-1">
                    <div className="truncate text-xs font-semibold text-[var(--text-primary)]">
                      {user.display_name}
                    </div>
                    <div className="tabular-nums truncate text-[11px] text-[var(--text-muted)]">
                      {user.dept_id || "未分配部门"} · {user.table_grants_summary.length} 张授权表
                    </div>
                  </div>
                  <Shield className="h-3.5 w-3.5 shrink-0 text-[var(--accent-primary)]" />
                </button>
              </div>

              <div className="flex items-center gap-1">
                <button
                  type="button"
                  onClick={() => setPreferencesOpen(true)}
                  className="flex flex-1 items-center justify-center gap-1.5 rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2 py-1.5 text-xs font-medium text-[var(--text-secondary)] transition hover:bg-[var(--bg-subtle)] hover:text-[var(--text-primary)]"
                >
                  <Sliders className="h-3.5 w-3.5" />
                  <span>偏好</span>
                  {activeUserPrefCount > 0 || proposedPrefCount > 0 ? (
                    <span className="tabular-nums rounded-full bg-[var(--accent-soft)] px-1.5 text-[10px] font-semibold text-[var(--accent-primary)]">
                      {activeUserPrefCount}
                      {proposedPrefCount > 0 ? `+${proposedPrefCount}` : ""}
                    </span>
                  ) : null}
                </button>

                {onOpenDepartments ? (
                  <button
                    type="button"
                    onClick={onOpenDepartments}
                    title="切换或创建部门"
                    className="flex items-center justify-center gap-1 rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2 py-1.5 text-xs font-medium text-[var(--text-secondary)] transition hover:border-teal-600/30 hover:bg-[var(--accent-soft)] hover:text-[var(--accent-primary)]"
                  >
                    <Building2 className="h-3.5 w-3.5" />
                    <span>部门</span>
                  </button>
                ) : null}

                {user.is_admin || (user.managed_departments?.length ?? 0) > 0 ? (
                  <Link
                    href="/admin"
                    className="flex flex-1 items-center justify-center gap-1.5 rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2 py-1.5 text-xs font-medium text-[var(--accent-primary)] transition hover:border-teal-600/30 hover:bg-[var(--accent-soft)]"
                  >
                    <Settings2 className="h-3.5 w-3.5" />
                    <span>{user.is_admin ? "管理后台" : "部门管理"}</span>
                  </Link>
                ) : null}

                <button
                  type="button"
                  onClick={() => void onLogout()}
                  title="退出登录"
                  aria-label="退出登录"
                  className="rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-surface)] p-1.5 text-[var(--text-muted)] transition hover:border-red-200 hover:bg-red-50 hover:text-[var(--danger)]"
                >
                  <LogOut className="h-3.5 w-3.5" />
                </button>
              </div>
            </div>
          )}
        </div>
      </aside>

      {/* Permissions Scope Modal */}
      {permissionsModalOpen ? (
        <div
          role="dialog"
          aria-modal="true"
          aria-label="当前账号数据权限范围"
          className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/30 p-4 backdrop-blur-[1px]"
          onClick={() => onPermissionsModalOpenChange(false)}
        >
          <div
            className="dp-popover flex max-h-[82vh] w-full max-w-2xl flex-col overflow-hidden rounded-2xl"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between border-b border-[var(--border-hairline)] px-5 py-4">
              <div>
                <h2 className="text-base font-semibold text-[var(--text-primary)]">
                  我的数据权限范围
                </h2>
                <p className="mt-0.5 text-xs text-[var(--text-muted)]">
                  所有 SQL 查询均实时受角色表列策略与用户级行权限（RLS）硬约束
                </p>
              </div>
              <button
                type="button"
                onClick={() => onPermissionsModalOpenChange(false)}
                aria-label="关闭权限弹窗"
                className="rounded-lg p-1.5 text-[var(--text-muted)] hover:bg-[var(--bg-subtle)] hover:text-[var(--text-primary)]"
              >
                <X className="h-4 w-4" />
              </button>
            </div>

            <div className="flex-1 space-y-4 overflow-y-auto p-5">
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
                <div className="rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-canvas)] p-3">
                  <div className="text-[11px] text-[var(--text-muted)]">登录账号</div>
                  <div className="mt-1 truncate font-mono text-xs font-medium text-[var(--text-primary)]">
                    {user.email}
                  </div>
                </div>
                <div className="rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-canvas)] p-3">
                  <div className="text-[11px] text-[var(--text-muted)]">所属部门</div>
                  <div className="mt-1 text-xs font-semibold text-[var(--text-primary)]">
                    {user.dept_id || "未分配"}
                  </div>
                </div>
                <div className="rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-canvas)] p-3">
                  <div className="text-[11px] text-[var(--text-muted)]">已分配角色</div>
                  <div className="mt-1 flex flex-wrap gap-1">
                    {user.roles.length > 0 ? (
                      user.roles.map((role) => (
                        <span
                          key={role}
                          className="rounded-md bg-[var(--accent-soft)] px-1.5 py-0.5 text-[11px] font-medium text-[var(--accent-primary)]"
                        >
                          {role}
                        </span>
                      ))
                    ) : (
                      <span className="text-xs text-[var(--text-muted)]">无角色</span>
                    )}
                  </div>
                </div>
              </div>

              <div>
                <div className="mb-2 flex items-center justify-between">
                  <h3 className="text-xs font-semibold text-[var(--text-secondary)]">
                    已授权数据表与行级过滤（{user.table_grants_summary.length} 张表）
                  </h3>
                </div>
                {user.table_grants_summary.length === 0 ? (
                  <div className="rounded-xl border border-dashed border-[var(--border-strong)] p-6 text-center text-xs text-[var(--text-muted)]">
                    当前账号暂无有效授权表（可能未绑定必填行级权限范围，默认 Fail-Closed 保护）。
                  </div>
                ) : (
                  <div className="space-y-2.5">
                    {user.table_grants_summary.map((grant) => (
                      <div
                        key={grant.table_fqn}
                        className="rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] p-3.5"
                      >
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <div className="flex items-center gap-2">
                            <Database className="h-3.5 w-3.5 text-[var(--accent-primary)]" />
                            <span className="font-mono text-xs font-semibold text-[var(--text-primary)]">
                              {grant.table_fqn}
                            </span>
                          </div>
                          <span className="tabular-nums text-[11px] text-[var(--text-muted)]">
                            允许 {grant.allowed_columns.length} 列
                          </span>
                        </div>

                        <div className="mt-2.5 flex flex-wrap gap-1.5">
                          {grant.row_filters.length > 0 ? (
                            grant.row_filters.map((rf, idx) => (
                              <span
                                key={`${grant.table_fqn}-rf-${idx}`}
                                className="inline-flex items-center gap-1 rounded-md border border-teal-200 bg-[var(--accent-soft)] px-2 py-0.5 font-mono text-[11px] font-medium text-[var(--accent-primary)]"
                              >
                                <Lock className="h-3 w-3" />
                                <span>RLS: {formatRowFilter(rf.column, rf.op, rf.values)}</span>
                              </span>
                            ))
                          ) : (
                            <span className="inline-flex items-center gap-1 rounded-md bg-[var(--bg-subtle)] px-2 py-0.5 text-[11px] text-[var(--text-secondary)]">
                              全行只读（无额外行过滤）
                            </span>
                          )}

                          {grant.pii_columns.map((pii) => (
                            <span
                              key={`${grant.table_fqn}-pii-${pii}`}
                              className="inline-flex items-center gap-1 rounded-md border border-red-200 bg-[var(--danger-bg)] px-2 py-0.5 font-mono text-[11px] font-medium text-[var(--danger)]"
                            >
                              <ShieldAlert className="h-3 w-3" />
                              <span>禁查敏感列: {pii}</span>
                            </span>
                          ))}
                        </div>

                        {grant.allowed_columns.length > 0 ? (
                          <div className="mt-2 flex flex-wrap gap-1">
                            {grant.allowed_columns.map((col) => (
                              <span
                                key={`${grant.table_fqn}-col-${col}`}
                                className="rounded bg-[var(--bg-canvas)] px-1.5 py-0.5 font-mono text-[10px] text-[var(--text-secondary)]"
                              >
                                {col}
                              </span>
                            ))}
                          </div>
                        ) : null}
                      </div>
                    ))}
                  </div>
                )}
              </div>
            </div>
          </div>
        </div>
      ) : null}

      {/* Preferences Drawer / Modal */}
      {preferencesOpen ? (
        <div
          role="dialog"
          aria-modal="true"
          aria-label="个人偏好与部门继承偏好"
          className="fixed inset-0 z-50 flex justify-end bg-slate-900/25 backdrop-blur-[1px]"
          onClick={() => setPreferencesOpen(false)}
        >
          <div
            className="flex h-full w-full max-w-md flex-col border-l border-[var(--border-hairline)] bg-[var(--bg-surface)] shadow-xl"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between border-b border-[var(--border-hairline)] px-5 py-4">
              <div>
                <h2 className="text-base font-semibold text-[var(--text-primary)]">
                  分析偏好管理
                </h2>
                <p className="mt-0.5 text-xs text-[var(--text-muted)]">
                  偏好采用显式确认制，仅影响展示格式与默认筛选，绝不覆盖指标口径或权限边界
                </p>
              </div>
              <button
                type="button"
                onClick={() => setPreferencesOpen(false)}
                aria-label="关闭偏好抽屉"
                className="rounded-lg p-1.5 text-[var(--text-muted)] hover:bg-[var(--bg-subtle)] hover:text-[var(--text-primary)]"
              >
                <X className="h-4 w-4" />
              </button>
            </div>

            <div className="flex-1 space-y-5 overflow-y-auto p-5">
              {/* Personal preferences */}
              <section>
                <h3 className="mb-2.5 text-xs font-semibold text-[var(--text-secondary)]">
                  我的个人偏好（{userPrefs.length}）
                </h3>
                {userPrefs.length === 0 ? (
                  <div className="rounded-xl border border-dashed border-[var(--border-strong)] p-4 text-center text-xs text-[var(--text-muted)]">
                    暂无个人偏好。在对话中提出长期展示习惯后，助手会生成待确认卡片供您一键记住。
                  </div>
                ) : (
                  <div className="space-y-2.5">
                    {userPrefs.map((pref: UserPreferenceRecord) => {
                      const isBusy = busyPrefId === pref.id;
                      const statusLabel =
                        pref.status === "active"
                          ? "生效中"
                          : pref.status === "proposed"
                            ? "待确认"
                            : pref.status === "dormant"
                              ? "已停用"
                              : "已替换";
                      const statusClass =
                        pref.status === "active"
                          ? "bg-[var(--accent-soft)] text-[var(--accent-primary)]"
                          : pref.status === "proposed"
                            ? "bg-[var(--warn-bg)] text-[var(--warn-amber)]"
                            : "bg-[var(--bg-subtle)] text-[var(--text-muted)]";

                      return (
                        <div
                          key={pref.id}
                          className="rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-canvas)] p-3"
                        >
                          <div className="flex items-start justify-between gap-2">
                            <div className="min-w-0">
                              <div className="flex flex-wrap items-center gap-1.5">
                                <span className="font-mono text-xs font-semibold text-[var(--text-primary)]">
                                  {pref.preference_key}
                                </span>
                                <span
                                  className={`rounded-md px-1.5 py-0.5 text-[10px] font-medium ${statusClass}`}
                                >
                                  {statusLabel}
                                </span>
                              </div>
                              <div className="mt-1 font-mono text-xs text-[var(--text-secondary)]">
                                值：{formatPreferenceValue(pref.preference_value)}
                              </div>
                              {pref.description ? (
                                <div className="mt-1 text-xs text-[var(--text-muted)]">
                                  {pref.description}
                                </div>
                              ) : null}
                            </div>
                          </div>

                          <div className="mt-2.5 flex items-center gap-1.5">
                            {pref.status === "proposed" || pref.status === "dormant" ? (
                              <button
                                type="button"
                                disabled={isBusy}
                                onClick={() => void runPrefAction(pref.id, onConfirmPreference)}
                                className="inline-flex items-center gap-1 rounded-lg bg-[var(--accent-primary)] px-2.5 py-1 text-[11px] font-medium text-white transition hover:bg-[var(--accent-hover)] disabled:opacity-50"
                              >
                                <Check className="h-3 w-3" />
                                <span>{pref.status === "proposed" ? "确认记住" : "重新启用"}</span>
                              </button>
                            ) : null}

                            {pref.status === "active" ? (
                              <button
                                type="button"
                                disabled={isBusy}
                                onClick={() => void runPrefAction(pref.id, onDeactivatePreference)}
                                className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2.5 py-1 text-[11px] font-medium text-[var(--text-secondary)] transition hover:bg-[var(--bg-subtle)] disabled:opacity-50"
                              >
                                <Power className="h-3 w-3" />
                                <span>暂时停用</span>
                              </button>
                            ) : null}

                            <button
                              type="button"
                              disabled={isBusy}
                              onClick={() => void runPrefAction(pref.id, onDeletePreference)}
                              className="inline-flex items-center gap-1 rounded-lg border border-transparent px-2 py-1 text-[11px] text-[var(--text-muted)] transition hover:border-red-200 hover:bg-red-50 hover:text-[var(--danger)] disabled:opacity-50"
                            >
                              <Trash2 className="h-3 w-3" />
                              <span>删除</span>
                            </button>
                          </div>
                        </div>
                      );
                    })}
                  </div>
                )}
              </section>

              {/* Department inherited preferences */}
              <section>
                <div className="mb-2.5 flex items-center justify-between">
                  <h3 className="text-xs font-semibold text-[var(--text-secondary)]">
                    部门继承偏好（{deptPrefs.length}）
                  </h3>
                  <span className="rounded bg-[var(--bg-subtle)] px-1.5 py-0.5 text-[10px] text-[var(--text-muted)]">
                    只读继承
                  </span>
                </div>
                {deptPrefs.length === 0 ? (
                  <div className="rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-canvas)] p-3.5 text-xs text-[var(--text-muted)]">
                    当前部门暂无全局继承偏好。
                  </div>
                ) : (
                  <div className="space-y-2">
                    {deptPrefs.map((pref) => (
                      <div
                        key={pref.id}
                        className="rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-canvas)] p-3"
                      >
                        <div className="font-mono text-xs font-semibold text-[var(--text-primary)]">
                          {pref.preference_key}
                        </div>
                        <div className="mt-1 font-mono text-xs text-[var(--text-secondary)]">
                          值：{formatPreferenceValue(pref.preference_value)}
                        </div>
                        {pref.description ? (
                          <div className="mt-1 text-xs text-[var(--text-muted)]">
                            {pref.description}
                          </div>
                        ) : null}
                      </div>
                    ))}
                  </div>
                )}
              </section>
            </div>
          </div>
        </div>
      ) : null}
    </>
  );
}
