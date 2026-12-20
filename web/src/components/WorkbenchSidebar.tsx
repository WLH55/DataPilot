"use client";

import { useState } from "react";
import Link from "next/link";
import {
  BarChart3,
  Database,
  History,
  Lock,
  LogOut,
  MessageSquare,
  PanelLeftClose,
  PanelLeftOpen,
  Plus,
  Settings2,
  Shield,
  ShieldAlert,
  Trash2,
  X,
} from "lucide-react";
import type { AuthUser, ChatSessionSummary } from "@/lib/types";

interface WorkbenchSidebarProps {
  user: AuthUser;
  sessions: ChatSessionSummary[];
  activeSessionId: string | null;
  collapsed: boolean;
  onToggleCollapse: () => void;
  onNewChat: () => void;
  onSelectSession: (sessionId: string) => void;
  onDeleteSession: (sessionId: string) => Promise<void>;
  onLogout: () => Promise<void>;
  permissionsModalOpen: boolean;
  onPermissionsModalOpenChange: (open: boolean) => void;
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

function formatRowFilter(col: string, op: string, values: (string | number | boolean)[]): string {
  if (op === "eq" && values.length === 1) {
    return `${col} = ${String(values[0])}`;
  }
  return `${col} IN (${values.map(String).join(", ")})`;
}

export function WorkbenchSidebar({
  user,
  sessions,
  activeSessionId,
  collapsed,
  onToggleCollapse,
  onNewChat,
  onSelectSession,
  onDeleteSession,
  onLogout,
  permissionsModalOpen,
  onPermissionsModalOpenChange,
}: WorkbenchSidebarProps) {
  const [deletingSessionId, setDeletingSessionId] = useState<string | null>(null);
  const initials = (user.display_name || user.email || "U").trim().slice(0, 1).toUpperCase();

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

        {/* Middle: History sessions */}
        {collapsed ? (
          <div className="flex flex-1 flex-col items-center gap-2 py-3">
            <button
              type="button"
              onClick={onToggleCollapse}
              title={`历史对话 (${sessions.length})`}
              className="rounded-lg bg-[var(--accent-soft)] p-2 text-[var(--accent-primary)]"
            >
              <History className="h-4 w-4" />
            </button>
          </div>
        ) : (
          <div className="flex min-h-0 flex-1 flex-col">
            <div className="flex items-center gap-1.5 px-4 pt-3 pb-2 text-xs font-medium text-[var(--text-secondary)]">
              <MessageSquare className="h-3.5 w-3.5" />
              <span>历史对话</span>
              <span className="tabular-nums text-[10px] text-[var(--text-muted)]">
                {sessions.length}
              </span>
            </div>

            <div className="min-h-0 flex-1 overflow-y-auto px-2 pb-3">
              {sessions.length === 0 ? (
                <div className="px-3 py-8 text-center text-xs text-[var(--text-muted)]">
                  暂无历史对话，在右侧开始一次数据提问吧。
                </div>
              ) : (
                <ul className="space-y-1">
                  {sessions.map((session) => {
                    const isActive = session.session_id === activeSessionId;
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
                            <div className="mt-1 text-[11px] text-[var(--text-muted)]">
                              <span className="tabular-nums">
                                {formatShortDate(session.updated_at || session.created_at)}
                              </span>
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
              {user.is_admin ? (
                <Link
                  href="/admin"
                  title="管理后台"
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
                      {user.table_grants_summary.length} 张授权表
                    </div>
                  </div>
                  <Shield className="h-3.5 w-3.5 shrink-0 text-[var(--accent-primary)]" />
                </button>
              </div>

              <div className="flex items-center gap-1">
                {user.is_admin ? (
                  <Link
                    href="/admin"
                    className="flex flex-1 items-center justify-center gap-1.5 rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2 py-1.5 text-xs font-medium text-[var(--accent-primary)] transition hover:border-teal-600/30 hover:bg-[var(--accent-soft)]"
                  >
                    <Settings2 className="h-3.5 w-3.5" />
                    <span>管理后台</span>
                  </Link>
                ) : null}

                <button
                  type="button"
                  onClick={() => void onLogout()}
                  title="退出登录"
                  aria-label="退出登录"
                  className={`flex items-center justify-center gap-1.5 rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-surface)] p-1.5 text-xs text-[var(--text-muted)] transition hover:border-red-200 hover:bg-red-50 hover:text-[var(--danger)] ${
                    user.is_admin ? "" : "flex-1"
                  }`}
                >
                  <LogOut className="h-3.5 w-3.5" />
                  {!user.is_admin ? <span>退出登录</span> : null}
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
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <div className="rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-canvas)] p-3">
                  <div className="text-[11px] text-[var(--text-muted)]">登录账号</div>
                  <div className="mt-1 truncate font-mono text-xs font-medium text-[var(--text-primary)]">
                    {user.email}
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
    </>
  );
}
