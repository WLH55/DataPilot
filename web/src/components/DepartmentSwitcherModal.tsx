"use client";

import { useState } from "react";
import {
  AlertCircle,
  Building2,
  Check,
  KeyRound,
  Loader2,
  Plus,
  X,
} from "lucide-react";
import { api, ApiError } from "@/lib/api";
import type { AuthUser } from "@/lib/types";

interface DepartmentSwitcherModalProps {
  open: boolean;
  user: AuthUser;
  onClose: () => void;
  onUserUpdated: (updated: AuthUser) => void;
}

export function DepartmentSwitcherModal({
  open,
  user,
  onClose,
  onUserUpdated,
}: DepartmentSwitcherModalProps) {
  const [tab, setTab] = useState<"switch" | "create" | "join">("switch");
  const [deptName, setDeptName] = useState("");
  const [deptKey, setDeptKey] = useState("");
  const [deptDesc, setDeptDesc] = useState("");
  const [inviteCode, setInviteCode] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [success, setSuccess] = useState<string | null>(null);

  if (!open) return null;

  const memberships = user.departments ?? [];

  async function handleSwitch(deptId: string) {
    setBusy(true);
    setError(null);
    setSuccess(null);
    try {
      const updated = await api.switchActiveDepartment(deptId);
      onUserUpdated(updated);
      setSuccess("已切换当前活跃部门，权限与偏好已实时生效。");
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "切换部门失败。");
    } finally {
      setBusy(false);
    }
  }

  async function handleCreate(e: React.FormEvent<HTMLFormElement>) {
    e.preventDefault();
    if (!deptName.trim()) {
      setError("请输入部门名称。");
      return;
    }
    setBusy(true);
    setError(null);
    setSuccess(null);
    try {
      await api.createDepartment({
        display_name: deptName.trim(),
        dept_key: deptKey.trim() || null,
        description: deptDesc.trim(),
      });
      const refreshed = await api.getMe();
      onUserUpdated(refreshed);
      setDeptName("");
      setDeptKey("");
      setDeptDesc("");
      setSuccess("部门已创建，您已成为该部门管理员，可前往管理后台生成邀请链接拉人。");
      setTab("switch");
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "创建部门失败。");
    } finally {
      setBusy(false);
    }
  }

  async function handleJoin(e: React.FormEvent<HTMLFormElement>) {
    e.preventDefault();
    if (!inviteCode.trim()) {
      setError("请输入部门邀请码。");
      return;
    }
    setBusy(true);
    setError(null);
    setSuccess(null);
    try {
      const updated = await api.joinDepartmentByCode(inviteCode.trim());
      onUserUpdated(updated);
      setInviteCode("");
      setSuccess("已成功加入部门并自动切换为当前活跃部门。");
      setTab("switch");
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "加入部门失败，请核对邀请码。");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label="部门切换与协作管理"
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/35 p-4 backdrop-blur-[1px]"
      onClick={onClose}
    >
      <div
        className="dp-popover w-full max-w-lg overflow-hidden rounded-2xl"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-center justify-between border-b border-[var(--border-hairline)] px-5 py-4">
          <div className="flex items-center gap-2">
            <Building2 className="h-4 w-4 text-[var(--accent-primary)]" />
            <h2 className="text-base font-semibold text-[var(--text-primary)]">部门与团队空间</h2>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="关闭部门弹窗"
            className="rounded-lg p-1.5 text-[var(--text-muted)] hover:bg-[var(--bg-subtle)]"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <div className="flex border-b border-[var(--border-hairline)] bg-[var(--bg-canvas)] px-5 pt-2">
          {(
            [
              ["switch", "我的部门"],
              ["create", "创建部门"],
              ["join", "邀请码加入"],
            ] as const
          ).map(([key, label]) => (
            <button
              key={key}
              type="button"
              onClick={() => {
                setTab(key);
                setError(null);
              }}
              className={`border-b-2 px-3 py-2 text-xs font-medium transition ${
                tab === key
                  ? "border-[var(--accent-primary)] text-[var(--accent-primary)]"
                  : "border-transparent text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
              }`}
            >
              {label}
            </button>
          ))}
        </div>

        <div className="space-y-4 p-5">
          {error ? (
            <div
              role="alert"
              className="flex items-start gap-2 rounded-xl border border-red-200 bg-[var(--danger-bg)] px-3 py-2 text-xs text-red-800"
            >
              <AlertCircle className="mt-0.5 h-4 w-4 shrink-0 text-[var(--danger)]" />
              <span>{error}</span>
            </div>
          ) : null}

          {success ? (
            <div
              role="status"
              className="flex items-start gap-2 rounded-xl border border-teal-200 bg-[var(--accent-soft)] px-3 py-2 text-xs text-teal-900"
            >
              <Check className="mt-0.5 h-4 w-4 shrink-0 text-[var(--accent-primary)]" />
              <span>{success}</span>
            </div>
          ) : null}

          {tab === "switch" ? (
            <div className="space-y-2.5">
              {memberships.length === 0 ? (
                <div className="rounded-xl border border-dashed border-[var(--border-strong)] p-5 text-center text-xs text-[var(--text-muted)]">
                  您当前尚未加入任何部门。可点击上方「创建部门」成为部门管理员，或用同事发来的「邀请码加入」。
                </div>
              ) : (
                memberships.map((m) => {
                  const isActive = user.dept_id === m.dept_id;
                  return (
                    <button
                      key={m.dept_id}
                      type="button"
                      disabled={busy || isActive}
                      onClick={() => void handleSwitch(m.dept_id)}
                      className={`flex w-full items-center justify-between rounded-xl border px-3.5 py-3 text-left transition ${
                        isActive
                          ? "border-teal-300 bg-[var(--accent-soft)]"
                          : "border-[var(--border-hairline)] bg-[var(--bg-surface)] hover:border-teal-300"
                      }`}
                    >
                      <div className="min-w-0">
                        <div className="flex items-center gap-2">
                          <span className="truncate text-sm font-medium text-[var(--text-primary)]">
                            {m.display_name}
                          </span>
                          <span className="rounded bg-[var(--bg-subtle)] px-1.5 py-0.5 font-mono text-[10px] text-[var(--text-muted)]">
                            {m.dept_key}
                          </span>
                          <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[10px] font-medium text-[var(--text-secondary)]">
                            {m.member_role === "owner"
                              ? "创建者"
                              : m.member_role === "admin"
                                ? "管理员"
                                : "成员"}
                          </span>
                        </div>
                        {m.description ? (
                          <p className="mt-0.5 truncate text-xs text-[var(--text-muted)]">
                            {m.description}
                          </p>
                        ) : null}
                      </div>
                      {isActive ? (
                        <span className="shrink-0 text-xs font-medium text-[var(--accent-primary)]">
                          当前部门
                        </span>
                      ) : (
                        <span className="shrink-0 text-xs text-[var(--text-secondary)]">切换</span>
                      )}
                    </button>
                  );
                })
              )}
            </div>
          ) : null}

          {tab === "create" ? (
            <form onSubmit={handleCreate} className="space-y-3">
              <div>
                <label className="mb-1 block text-xs font-medium text-[var(--text-secondary)]">
                  部门名称
                </label>
                <input
                  type="text"
                  required
                  value={deptName}
                  onChange={(e) => setDeptName(e.target.value)}
                  placeholder="例如：增长投放组"
                  className="w-full rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3 py-2 text-sm outline-none focus:border-[var(--accent-primary)]"
                />
              </div>
              <div>
                <label className="mb-1 block text-xs font-medium text-[var(--text-secondary)]">
                  部门英文标识（可选，默认自动生成）
                </label>
                <input
                  type="text"
                  value={deptKey}
                  onChange={(e) => setDeptKey(e.target.value)}
                  placeholder="例如：growth_ads"
                  className="w-full rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3 py-2 font-mono text-xs outline-none focus:border-[var(--accent-primary)]"
                />
              </div>
              <div>
                <label className="mb-1 block text-xs font-medium text-[var(--text-secondary)]">
                  部门说明（可选）
                </label>
                <input
                  type="text"
                  value={deptDesc}
                  onChange={(e) => setDeptDesc(e.target.value)}
                  placeholder="负责 Google 投放与实时 ROI 复盘"
                  className="w-full rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3 py-2 text-sm outline-none focus:border-[var(--accent-primary)]"
                />
              </div>
              <button
                type="submit"
                disabled={busy}
                className="flex w-full items-center justify-center gap-1.5 rounded-xl bg-[var(--accent-primary)] px-4 py-2 text-sm font-medium text-white hover:bg-[var(--accent-hover)] disabled:opacity-60"
              >
                {busy ? <Loader2 className="h-4 w-4 animate-spin" /> : <Plus className="h-4 w-4" />}
                <span>创建部门并成为管理员</span>
              </button>
            </form>
          ) : null}

          {tab === "join" ? (
            <form onSubmit={handleJoin} className="space-y-3">
              <div>
                <label className="mb-1 block text-xs font-medium text-[var(--text-secondary)]">
                  部门邀请码
                </label>
                <input
                  type="text"
                  required
                  value={inviteCode}
                  onChange={(e) => setInviteCode(e.target.value)}
                  placeholder="粘贴同事分享的邀请码，例如 dp-xxxxxxxx"
                  className="w-full rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3 py-2 font-mono text-sm outline-none focus:border-[var(--accent-primary)]"
                />
              </div>
              <button
                type="submit"
                disabled={busy}
                className="flex w-full items-center justify-center gap-1.5 rounded-xl bg-[var(--accent-primary)] px-4 py-2 text-sm font-medium text-white hover:bg-[var(--accent-hover)] disabled:opacity-60"
              >
                {busy ? <Loader2 className="h-4 w-4 animate-spin" /> : <KeyRound className="h-4 w-4" />}
                <span>加入该部门</span>
              </button>
            </form>
          ) : null}
        </div>
      </div>
    </div>
  );
}
