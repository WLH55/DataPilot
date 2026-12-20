"use client";

import { Suspense, useEffect, useRef, useState } from "react";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import {
  AlertCircle,
  CheckCircle2,
  Eye,
  EyeOff,
  Loader2,
  LogIn,
  Sparkles,
} from "lucide-react";
import { AuthShell } from "@/components/AuthShell";
import { api, ApiError } from "@/lib/api";
import type { DemoAccountHint } from "@/lib/types";

function LoginFormContent() {
  const router = useRouter();
  const searchParams = useSearchParams();
  const registeredFlag = searchParams.get("registered") === "1";
  const initialEmail = searchParams.get("email") ?? "";

  const [email, setEmail] = useState(initialEmail);
  const [password, setPassword] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);
  const [demoHints, setDemoHints] = useState<DemoAccountHint[]>([]);
  const [selectedDemoHint, setSelectedDemoHint] = useState<DemoAccountHint | null>(null);
  const passwordInputRef = useRef<HTMLInputElement | null>(null);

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
        // Ignore transient status failure.
      });
    api
      .getDemoAccounts(controller.signal)
      .then((hints) => {
        if (!controller.signal.aborted && hints.length > 0) {
          setDemoHints(hints);
        }
      })
      .catch(() => {
        // Demo accounts are dev-only and optional; stay silent when unavailable.
      });
    return () => controller.abort();
  }, [router]);

  async function handleSubmit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const cleanedEmail = email.trim();
    if (!cleanedEmail || !password) {
      setErrorMessage("请填写工作邮箱和密码。");
      return;
    }

    setSubmitting(true);
    setErrorMessage(null);
    try {
      const user = await api.login({ email: cleanedEmail, password });
      if (user.status === "pending_approval") {
        router.replace("/pending");
        return;
      }
      if (user.status === "active") {
        router.replace("/");
        return;
      }
      setErrorMessage("当前账号不可登录，请联系管理员核实账号状态。");
    } catch (err) {
      if (err instanceof ApiError) {
        setErrorMessage(err.message || "登录失败，请检查邮箱与密码。");
      } else {
        setErrorMessage("网络异常，暂时无法连接服务，请稍后重试。");
      }
    } finally {
      setSubmitting(false);
    }
  }

  function applyDemoHint(hint: DemoAccountHint) {
    setEmail(hint.email);
    setPassword("");
    setSelectedDemoHint(hint);
    setErrorMessage(null);
    passwordInputRef.current?.focus();
  }

  return (
    <AuthShell
      title="登录工作台"
      subtitle="使用企业邮箱登录，仅展示您已获授权的数仓表与行级数据范围。"
      footer={
        <>
          还没有账号？{" "}
          <Link
            href="/register"
            className="font-medium text-[var(--accent-primary)] hover:text-[var(--accent-hover)] hover:underline"
          >
            申请注册账号
          </Link>
        </>
      }
    >
      {registeredFlag ? (
        <div
          role="status"
          className="mb-4 flex items-start gap-2.5 rounded-xl border border-teal-200 bg-[var(--accent-soft)] px-3.5 py-2.5 text-sm text-teal-900"
        >
          <CheckCircle2 className="mt-0.5 h-4 w-4 shrink-0 text-[var(--accent-primary)]" />
          <div>
            注册申请已提交。您现在可登录查看审批进度，待管理员审批配置权限后即可进入分析工作台。
          </div>
        </div>
      ) : null}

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
        <div>
          <label
            htmlFor="login-email"
            className="mb-1.5 block text-xs font-medium text-[var(--text-secondary)]"
          >
            工作邮箱
          </label>
          <input
            id="login-email"
            type="email"
            autoComplete="email"
            required
            value={email}
            onChange={(e) => setEmail(e.target.value)}
            placeholder="name@company.com"
            className="w-full rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3.5 py-2.5 text-sm text-[var(--text-primary)] outline-none transition placeholder:text-[var(--text-muted)] focus:border-[var(--accent-primary)] focus:ring-2 focus:ring-teal-600/15"
          />
        </div>

        <div>
          <label
            htmlFor="login-password"
            className="mb-1.5 block text-xs font-medium text-[var(--text-secondary)]"
          >
            登录密码
          </label>
          <div className="relative">
            <input
              ref={passwordInputRef}
              id="login-password"
              type={showPassword ? "text" : "password"}
              autoComplete="current-password"
              required
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              placeholder="请输入密码"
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

        <button
          type="submit"
          disabled={submitting}
          className="flex w-full items-center justify-center gap-2 rounded-xl bg-[var(--accent-primary)] px-4 py-2.5 text-sm font-medium text-white shadow-xs transition hover:bg-[var(--accent-hover)] disabled:cursor-not-allowed disabled:opacity-60"
        >
          {submitting ? (
            <Loader2 className="h-4 w-4 animate-spin" />
          ) : (
            <LogIn className="h-4 w-4" />
          )}
          <span>{submitting ? "正在验证..." : "登录"}</span>
        </button>
      </form>

      {demoHints.length > 0 ? (
        <div className="mt-6 border-t border-[var(--border-hairline)] pt-5">
          <div className="mb-2.5 flex items-center gap-1.5 text-xs font-medium text-[var(--text-secondary)]">
            <Sparkles className="h-3.5 w-3.5 text-[var(--accent-primary)]" />
            <span>开发环境演示账号（点击快速填充邮箱）</span>
          </div>
          <div className="space-y-2">
            {demoHints.map((hint) => (
              <button
                key={hint.email}
                type="button"
                onClick={() => applyDemoHint(hint)}
                className={`flex w-full items-start justify-between gap-2 rounded-xl border px-3 py-2 text-left transition ${
                  selectedDemoHint?.email === hint.email
                    ? "border-[var(--accent-primary)] bg-[var(--accent-soft)]/60"
                    : "border-[var(--border-hairline)] bg-[var(--bg-canvas)] hover:border-[var(--accent-primary)]/50 hover:bg-[var(--accent-soft)]/50"
                }`}
              >
                <div className="min-w-0">
                  <div className="flex items-center gap-2">
                    <span className="truncate text-xs font-semibold text-[var(--text-primary)]">
                      {hint.display_name}
                    </span>
                    <span className="rounded-md bg-[var(--bg-surface)] px-1.5 py-0.5 text-[11px] font-medium text-[var(--accent-primary)] ring-1 ring-inset ring-[var(--border-hairline)]">
                      {hint.role_label}
                    </span>
                  </div>
                  <div className="mt-0.5 truncate font-mono text-[11px] text-[var(--text-muted)]">
                    {hint.email}
                  </div>
                  {hint.scope_summary ? (
                    <div className="mt-0.5 text-[11px] text-[var(--text-secondary)]">
                      {hint.scope_summary}
                    </div>
                  ) : null}
                </div>
                <span className="shrink-0 text-[11px] font-medium text-[var(--accent-primary)]">
                  填入邮箱
                </span>
              </button>
            ))}
          </div>
          {selectedDemoHint?.password_hint || demoHints[0]?.password_hint ? (
            <p className="mt-2.5 rounded-lg bg-[var(--bg-canvas)] px-3 py-2 text-[11px] leading-relaxed text-[var(--text-secondary)]">
              <span className="font-medium text-[var(--text-primary)]">密码提示：</span>
              {selectedDemoHint?.password_hint || demoHints[0]?.password_hint}
            </p>
          ) : null}
        </div>
      ) : null}
    </AuthShell>
  );
}

export default function LoginPage() {
  return (
    <Suspense
      fallback={
        <div className="flex min-h-screen items-center justify-center bg-[var(--bg-canvas)] text-sm text-[var(--text-muted)]">
          正在加载登录页...
        </div>
      }
    >
      <LoginFormContent />
    </Suspense>
  );
}
