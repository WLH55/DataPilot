"use client";

import { useCallback, useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import { Clock, Loader2, LogOut, RefreshCw, ShieldAlert } from "lucide-react";
import { AuthShell } from "@/components/AuthShell";
import { api, ApiError } from "@/lib/api";
import type { AuthUser } from "@/lib/types";

export default function PendingApprovalPage() {
  const router = useRouter();
  const [user, setUser] = useState<AuthUser | null>(null);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [statusNotice, setStatusNotice] = useState<string | null>(null);

  const checkStatus = useCallback(
    async (isManualRefresh: boolean) => {
      if (isManualRefresh) {
        setRefreshing(true);
        setStatusNotice(null);
      }
      try {
        const me = await api.getMe();
        if (me.status === "active") {
          router.replace("/");
          return;
        }
        setUser(me);
        if (isManualRefresh) {
          setStatusNotice("已刷新状态：当前仍等待管理员审批。");
        }
      } catch (err) {
        if (err instanceof ApiError && err.status === 401) {
          router.replace("/login");
          return;
        }
        if (isManualRefresh) {
          setStatusNotice("状态刷新失败，请稍后重试。");
        } else {
          router.replace("/login");
        }
      } finally {
        setLoading(false);
        setRefreshing(false);
      }
    },
    [router],
  );

  useEffect(() => {
    void checkStatus(false);
  }, [checkStatus]);

  async function handleLogout() {
    try {
      await api.logout();
    } catch {
      // Even if cookie already expired, redirect back to login.
    }
    router.replace("/login");
  }

  if (loading) {
    return (
      <div className="flex min-h-screen items-center justify-center bg-[var(--bg-canvas)] text-sm text-[var(--text-muted)]">
        <Loader2 className="mr-2 h-4 w-4 animate-spin text-[var(--accent-primary)]" />
        <span>正在核验账号状态...</span>
      </div>
    );
  }

  if (!user) {
    return null;
  }

  const isRejectedOrDisabled = user.status === "rejected" || user.status === "disabled";

  return (
    <AuthShell
      title={isRejectedOrDisabled ? "账号暂不可用" : "账号审批中"}
      subtitle={
        isRejectedOrDisabled
          ? "当前账号未处于激活状态，请联系管理员了解详情。"
          : "您的账号已安全创建。管理员完成审批并分配角色与行级数据范围后，即可立即进入工作台。"
      }
      maxWidthClass="max-w-[480px]"
    >
      <div
        className={`mb-5 flex items-center gap-3 rounded-xl border px-4 py-3 ${
          isRejectedOrDisabled
            ? "border-red-200 bg-[var(--danger-bg)] text-red-900"
            : "border-amber-200 bg-[var(--warn-bg)] text-amber-900"
        }`}
      >
        {isRejectedOrDisabled ? (
          <ShieldAlert className="h-5 w-5 shrink-0 text-[var(--danger)]" />
        ) : (
          <Clock className="h-5 w-5 shrink-0 text-[var(--warn-amber)]" />
        )}
        <div className="text-xs leading-relaxed">
          <div className="font-semibold">
            {isRejectedOrDisabled ? "账号状态受限" : "等待管理员审批与授权（默认零数据权限）"}
          </div>
          <div className="mt-0.5 opacity-90">
            {isRejectedOrDisabled
              ? "出于数据安全要求，非激活账号无法访问任何数仓表或历史分析记录。"
              : "审批通过后无需重新登录，点击下方“刷新审批状态”即可直接进入工作台。"}
          </div>
        </div>
      </div>

      <dl className="divide-y divide-[var(--border-hairline)] rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-canvas)] text-sm">
        <div className="flex items-center justify-between gap-4 px-4 py-2.5">
          <dt className="text-xs text-[var(--text-muted)]">申请账号</dt>
          <dd className="truncate font-mono text-xs font-medium text-[var(--text-primary)]">
            {user.email}
          </dd>
        </div>
        <div className="flex items-center justify-between gap-4 px-4 py-2.5">
          <dt className="text-xs text-[var(--text-muted)]">姓名</dt>
          <dd className="text-xs font-medium text-[var(--text-primary)]">{user.display_name}</dd>
        </div>
        <div className="flex items-center justify-between gap-4 px-4 py-2.5">
          <dt className="text-xs text-[var(--text-muted)]">申请部门</dt>
          <dd className="text-xs font-medium text-[var(--text-primary)]">
            {user.requested_dept || user.dept_id || "未填写"}
          </dd>
        </div>
        <div className="px-4 py-2.5">
          <dt className="mb-1 text-xs text-[var(--text-muted)]">申请说明</dt>
          <dd className="text-xs leading-relaxed text-[var(--text-secondary)]">
            {user.apply_reason || "—"}
          </dd>
        </div>
      </dl>

      {statusNotice ? (
        <div className="mt-3 rounded-lg bg-[var(--bg-subtle)] px-3 py-2 text-xs text-[var(--text-secondary)]">
          {statusNotice}
        </div>
      ) : null}

      <div className="mt-5 flex flex-col gap-2.5 sm:flex-row">
        <button
          type="button"
          onClick={() => void checkStatus(true)}
          disabled={refreshing}
          className="flex flex-1 items-center justify-center gap-2 rounded-xl bg-[var(--accent-primary)] px-4 py-2.5 text-sm font-medium text-white shadow-xs transition hover:bg-[var(--accent-hover)] disabled:opacity-60"
        >
          <RefreshCw className={`h-4 w-4 ${refreshing ? "animate-spin" : ""}`} />
          <span>{refreshing ? "正在检查..." : "刷新审批状态"}</span>
        </button>

        <button
          type="button"
          onClick={() => void handleLogout()}
          className="flex items-center justify-center gap-2 rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-4 py-2.5 text-sm font-medium text-[var(--text-secondary)] transition hover:bg-[var(--bg-subtle)] hover:text-[var(--text-primary)]"
        >
          <LogOut className="h-4 w-4" />
          <span>退出登录</span>
        </button>
      </div>
    </AuthShell>
  );
}
