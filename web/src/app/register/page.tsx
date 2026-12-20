"use client";

import { Suspense, useEffect, useState } from "react";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { AlertCircle, Eye, EyeOff, KeyRound, Loader2, UserPlus } from "lucide-react";
import { AuthShell } from "@/components/AuthShell";
import { api, ApiError } from "@/lib/api";

function RegisterFormContent() {
  const router = useRouter();
  const searchParams = useSearchParams();
  const initialInvite = searchParams.get("invite") ?? "";

  const [email, setEmail] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [password, setPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [inviteCode, setInviteCode] = useState(initialInvite);
  const [showPassword, setShowPassword] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    api
      .getSetupStatus(controller.signal)
      .then((res) => {
        if (!controller.signal.aborted && res.needs_setup) {
          router.replace("/setup");
        }
      })
      .catch(() => {
        // Ignore transient status check failure.
      });
    return () => controller.abort();
  }, [router]);

  async function handleSubmit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const cleanedEmail = email.trim();
    const cleanedName = displayName.trim();

    if (!cleanedEmail || !cleanedName) {
      setErrorMessage("请完整填写工作邮箱与姓名。");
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
      await api.register({
        email: cleanedEmail,
        display_name: cleanedName,
        password,
        invite_code: inviteCode.trim() || undefined,
      });
      router.replace("/");
    } catch (err) {
      if (err instanceof ApiError) {
        setErrorMessage(err.message || "注册失败，请检查输入信息。");
      } else {
        setErrorMessage("网络异常，暂时无法完成注册，请稍后重试。");
      }
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <AuthShell
      title="注册 DataPilot 账号"
      subtitle="注册后立即进入工作台：可随时创建部门邀请同事，或填入邀请码直接加入团队（数据表权限默认零信任，由管理员按角色授权）。"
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
            htmlFor="reg-invite"
            className="mb-1.5 flex items-center gap-1.5 text-xs font-medium text-[var(--text-secondary)]"
          >
            <KeyRound className="h-3.5 w-3.5 text-[var(--text-muted)]" />
            <span>部门邀请码（可选）</span>
          </label>
          <input
            id="reg-invite"
            type="text"
            value={inviteCode}
            onChange={(e) => setInviteCode(e.target.value)}
            placeholder="例如：dp-xxxxxxxx（无邀请码可留空，登录后可自建部门）"
            className="w-full rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3.5 py-2.5 text-sm text-[var(--text-primary)] outline-none transition placeholder:text-[var(--text-muted)] focus:border-[var(--accent-primary)] focus:ring-2 focus:ring-teal-600/15"
          />
        </div>

        <button
          type="submit"
          disabled={submitting}
          className="flex w-full items-center justify-center gap-2 rounded-xl bg-[var(--accent-primary)] px-4 py-2.5 text-sm font-medium text-white shadow-xs transition hover:bg-[var(--accent-hover)] disabled:cursor-not-allowed disabled:opacity-60"
        >
          {submitting ? <Loader2 className="h-4 w-4 animate-spin" /> : <UserPlus className="h-4 w-4" />}
          <span>{submitting ? "正在创建账号..." : "完成注册并进入工作台"}</span>
        </button>
      </form>
    </AuthShell>
  );
}

export default function RegisterPage() {
  return (
    <Suspense
      fallback={
        <div className="flex min-h-screen items-center justify-center bg-[var(--bg-canvas)] text-sm text-[var(--text-muted)]">
          <Loader2 className="mr-2 h-4 w-4 animate-spin text-[var(--accent-primary)]" />
          <span>正在加载注册页...</span>
        </div>
      }
    >
      <RegisterFormContent />
    </Suspense>
  );
}
