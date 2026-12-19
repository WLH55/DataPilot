"use client";

import { useState } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { AlertCircle, Eye, EyeOff, Loader2, UserPlus } from "lucide-react";
import { AuthShell } from "@/components/AuthShell";
import { api, ApiError } from "@/lib/api";

const COMMON_DEPTS = [
  { key: "growth", label: "增长投放 (growth)" },
  { key: "subscription", label: "会员订阅 (subscription)" },
  { key: "product", label: "产品分析 (product)" },
  { key: "finance", label: "财务经营 (finance)" },
];

export default function RegisterPage() {
  const router = useRouter();
  const [email, setEmail] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [password, setPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const [requestedDept, setRequestedDept] = useState("");
  const [applyReason, setApplyReason] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);

  async function handleSubmit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const cleanedEmail = email.trim();
    const cleanedName = displayName.trim();
    const cleanedDept = requestedDept.trim();
    const cleanedReason = applyReason.trim();

    if (!cleanedEmail || !cleanedName || !cleanedDept || !cleanedReason) {
      setErrorMessage("请完整填写邮箱、姓名、申请部门及申请原因。");
      return;
    }
    if (password.length < 8 || password.length > 128) {
      setErrorMessage("密码长度需在 8 至 128 位之间。");
      return;
    }
    if (password !== confirmPassword) {
      setErrorMessage("两次输入的密码不一致，请核对。");
      return;
    }

    setSubmitting(true);
    setErrorMessage(null);
    try {
      const created = await api.register({
        email: cleanedEmail,
        display_name: cleanedName,
        password,
        requested_dept: cleanedDept,
        apply_reason: cleanedReason,
      });

      const params = new URLSearchParams({
        registered: "1",
        email: created.email || cleanedEmail,
      });
      router.replace(`/login?${params.toString()}`);
    } catch (err) {
      if (err instanceof ApiError) {
        setErrorMessage(err.message || "提交注册申请失败，请检查输入信息。");
      } else {
        setErrorMessage("网络异常，暂时无法提交申请，请稍后重试。");
      }
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <AuthShell
      title="申请工作台账号"
      subtitle="新注册账号默认为待审批状态且零数据权限，需经管理员分配角色与行级范围（RLS）后生效。"
      maxWidthClass="max-w-[490px]"
      footer={
        <>
          已有账号？{" "}
          <Link
            href="/login"
            className="font-medium text-[var(--accent-primary)] hover:text-[var(--accent-hover)] hover:underline"
          >
            返回登录
          </Link>
        </>
      }
    >
      {errorMessage ? (
        <div
          role="alert"
          className="mb-4 flex items-start gap-2.5 rounded-xl border border-red-200 bg-[var(--danger-bg)] px-3.5 py-2.5 text-sm text-red-800"
        >
          <AlertCircle className="mt-0.5 h-4 w-4 shrink-0 text-[var(--danger)]" />
          <span>{errorMessage}</span>
        </div>
      ) : null}

      <form onSubmit={handleSubmit} className="space-y-4">
        <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
          <div>
            <label
              htmlFor="reg-email"
              className="mb-1.5 block text-xs font-medium text-[var(--text-secondary)]"
            >
              工作邮箱
            </label>
            <input
              id="reg-email"
              type="email"
              autoComplete="email"
              required
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              placeholder="you@company.com"
              className="w-full rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3.5 py-2.5 text-sm text-[var(--text-primary)] outline-none transition placeholder:text-[var(--text-muted)] focus:border-[var(--accent-primary)] focus:ring-2 focus:ring-teal-600/15"
            />
          </div>
          <div>
            <label
              htmlFor="reg-name"
              className="mb-1.5 block text-xs font-medium text-[var(--text-secondary)]"
            >
              姓名 / 显示名
            </label>
            <input
              id="reg-name"
              type="text"
              autoComplete="name"
              required
              value={displayName}
              onChange={(e) => setDisplayName(e.target.value)}
              placeholder="例如：张明"
              className="w-full rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3.5 py-2.5 text-sm text-[var(--text-primary)] outline-none transition placeholder:text-[var(--text-muted)] focus:border-[var(--accent-primary)] focus:ring-2 focus:ring-teal-600/15"
            />
          </div>
        </div>

        <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
          <div>
            <label
              htmlFor="reg-password"
              className="mb-1.5 block text-xs font-medium text-[var(--text-secondary)]"
            >
              设置密码（8–128 位）
            </label>
            <div className="relative">
              <input
                id="reg-password"
                type={showPassword ? "text" : "password"}
                autoComplete="new-password"
                minLength={8}
                maxLength={128}
                required
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                placeholder="至少 8 位字符"
                className="w-full rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] py-2.5 pl-3.5 pr-10 text-sm text-[var(--text-primary)] outline-none transition placeholder:text-[var(--text-muted)] focus:border-[var(--accent-primary)] focus:ring-2 focus:ring-teal-600/15"
              />
              <button
                type="button"
                onClick={() => setShowPassword((prev) => !prev)}
                aria-label={showPassword ? "隐藏密码" : "显示密码"}
                className="absolute right-2.5 top-1/2 -translate-y-1/2 rounded-lg p-1 text-[var(--text-muted)] hover:bg-[var(--bg-subtle)] hover:text-[var(--text-primary)]"
              >
                {showPassword ? <EyeOff className="h-4 w-4" /> : <Eye className="h-4 w-4" />}
              </button>
            </div>
          </div>

          <div>
            <label
              htmlFor="reg-confirm"
              className="mb-1.5 block text-xs font-medium text-[var(--text-secondary)]"
            >
              确认密码
            </label>
            <input
              id="reg-confirm"
              type={showPassword ? "text" : "password"}
              autoComplete="new-password"
              minLength={8}
              maxLength={128}
              required
              value={confirmPassword}
              onChange={(e) => setConfirmPassword(e.target.value)}
              placeholder="再次输入密码"
              className="w-full rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3.5 py-2.5 text-sm text-[var(--text-primary)] outline-none transition placeholder:text-[var(--text-muted)] focus:border-[var(--accent-primary)] focus:ring-2 focus:ring-teal-600/15"
            />
          </div>
        </div>

        <div>
          <label
            htmlFor="reg-dept"
            className="mb-1.5 block text-xs font-medium text-[var(--text-secondary)]"
          >
            申请所属部门
          </label>
          <input
            id="reg-dept"
            type="text"
            required
            value={requestedDept}
            onChange={(e) => setRequestedDept(e.target.value)}
            placeholder="例如：growth / subscription / product"
            className="w-full rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3.5 py-2.5 text-sm text-[var(--text-primary)] outline-none transition placeholder:text-[var(--text-muted)] focus:border-[var(--accent-primary)] focus:ring-2 focus:ring-teal-600/15"
          />
          <div className="mt-2 flex flex-wrap gap-1.5">
            {COMMON_DEPTS.map((dept) => (
              <button
                key={dept.key}
                type="button"
                onClick={() => setRequestedDept(dept.key)}
                className={`rounded-lg border px-2 py-1 text-[11px] transition ${
                  requestedDept === dept.key
                    ? "border-[var(--accent-primary)] bg-[var(--accent-soft)] font-medium text-[var(--accent-primary)]"
                    : "border-[var(--border-hairline)] bg-[var(--bg-canvas)] text-[var(--text-secondary)] hover:border-[var(--border-strong)]"
                }`}
              >
                {dept.label}
              </button>
            ))}
          </div>
        </div>

        <div>
          <label
            htmlFor="reg-reason"
            className="mb-1.5 block text-xs font-medium text-[var(--text-secondary)]"
          >
            申请理由与数据范围说明
          </label>
          <textarea
            id="reg-reason"
            rows={3}
            required
            value={applyReason}
            onChange={(e) => setApplyReason(e.target.value)}
            placeholder="例如：负责美国区 Google 投放效果分析，需查询广告投放明细与 ROAS 指标。"
            className="w-full resize-none rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3.5 py-2.5 text-sm text-[var(--text-primary)] outline-none transition placeholder:text-[var(--text-muted)] focus:border-[var(--accent-primary)] focus:ring-2 focus:ring-teal-600/15"
          />
        </div>

        <button
          type="submit"
          disabled={submitting}
          className="flex w-full items-center justify-center gap-2 rounded-xl bg-[var(--accent-primary)] px-4 py-2.5 text-sm font-medium text-white shadow-xs transition hover:bg-[var(--accent-hover)] disabled:cursor-not-allowed disabled:opacity-60"
        >
          {submitting ? (
            <Loader2 className="h-4 w-4 animate-spin" />
          ) : (
            <UserPlus className="h-4 w-4" />
          )}
          <span>{submitting ? "正在提交申请..." : "提交注册申请"}</span>
        </button>
      </form>
    </AuthShell>
  );
}
