"use client";

import { useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import { AlertCircle, Eye, EyeOff, Loader2, ShieldCheck } from "lucide-react";
import { AuthShell } from "@/components/AuthShell";
import { api, ApiError } from "@/lib/api";

export default function SetupPage() {
  const router = useRouter();
  const [checking, setChecking] = useState(true);
  const [email, setEmail] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [password, setPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [initialDepartmentName, setInitialDepartmentName] = useState("平台数据部");
  const [showPassword, setShowPassword] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    api
      .getSetupStatus(controller.signal)
      .then((res) => {
        if (controller.signal.aborted) return;
        if (!res.needs_setup) {
          router.replace("/login");
          return;
        }
        setChecking(false);
      })
      .catch(() => {
        if (!controller.signal.aborted) {
          setChecking(false);
        }
      });
    return () => controller.abort();
  }, [router]);

  async function handleSubmit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const cleanedEmail = email.trim();
    const cleanedName = displayName.trim();
    if (!cleanedEmail || !cleanedName) {
      setErrorMessage("请填写管理员邮箱与显示名。");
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
      await api.setupInitialAdmin({
        email: cleanedEmail,
        display_name: cleanedName,
        password,
        initial_department_name: initialDepartmentName.trim(),
      });
      router.replace("/admin");
    } catch (err) {
      if (err instanceof ApiError) {
        if (err.code === "SETUP_ALREADY_COMPLETED") {
          router.replace("/login");
          return;
        }
        setErrorMessage(err.message || "初始化失败，请检查输入信息。");
      } else {
        setErrorMessage("网络异常，暂时无法完成初始化。");
      }
    } finally {
      setSubmitting(false);
    }
  }

  if (checking) {
    return (
      <div className="flex min-h-screen items-center justify-center bg-[var(--bg-canvas)] text-sm text-[var(--text-muted)]">
        <Loader2 className="mr-2 h-4 w-4 animate-spin text-[var(--accent-primary)]" />
        <span>正在检测系统初始化状态...</span>
      </div>
    );
  }

  return (
    <AuthShell
      title="初始化 DataPilot 平台管理员"
      subtitle="当前系统尚未创建任何账号。首个创建的账号将成为平台超级管理员，完成后该引导页将永久锁死。"
      maxWidthClass="max-w-[500px]"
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
              htmlFor="setup-email"
              className="mb-1.5 block text-xs font-medium text-[var(--text-secondary)]"
            >
              管理员工作邮箱
            </label>
            <input
              id="setup-email"
              type="email"
              required
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              placeholder="admin@company.com"
              className="w-full rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3.5 py-2.5 text-sm text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)] focus:ring-2 focus:ring-teal-600/15"
            />
          </div>
          <div>
            <label
              htmlFor="setup-name"
              className="mb-1.5 block text-xs font-medium text-[var(--text-secondary)]"
            >
              管理员姓名
            </label>
            <input
              id="setup-name"
              type="text"
              required
              value={displayName}
              onChange={(e) => setDisplayName(e.target.value)}
              placeholder="例如：平台管理员"
              className="w-full rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3.5 py-2.5 text-sm text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)] focus:ring-2 focus:ring-teal-600/15"
            />
          </div>
        </div>

        <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
          <div>
            <label
              htmlFor="setup-password"
              className="mb-1.5 block text-xs font-medium text-[var(--text-secondary)]"
            >
              设置密码（8–128 位）
            </label>
            <div className="relative">
              <input
                id="setup-password"
                type={showPassword ? "text" : "password"}
                minLength={8}
                maxLength={128}
                required
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                placeholder="至少 8 位字符"
                className="w-full rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] py-2.5 pl-3.5 pr-10 text-sm text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)] focus:ring-2 focus:ring-teal-600/15"
              />
              <button
                type="button"
                onClick={() => setShowPassword((prev) => !prev)}
                aria-label={showPassword ? "隐藏密码" : "显示密码"}
                className="absolute right-2.5 top-1/2 -translate-y-1/2 rounded-lg p-1 text-[var(--text-muted)] hover:bg-[var(--bg-subtle)]"
              >
                {showPassword ? <EyeOff className="h-4 w-4" /> : <Eye className="h-4 w-4" />}
              </button>
            </div>
          </div>

          <div>
            <label
              htmlFor="setup-confirm"
              className="mb-1.5 block text-xs font-medium text-[var(--text-secondary)]"
            >
              确认密码
            </label>
            <input
              id="setup-confirm"
              type={showPassword ? "text" : "password"}
              minLength={8}
              maxLength={128}
              required
              value={confirmPassword}
              onChange={(e) => setConfirmPassword(e.target.value)}
              placeholder="再次输入密码"
              className="w-full rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3.5 py-2.5 text-sm text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)] focus:ring-2 focus:ring-teal-600/15"
            />
          </div>
        </div>

        <div>
          <label
            htmlFor="setup-dept"
            className="mb-1.5 block text-xs font-medium text-[var(--text-secondary)]"
          >
            初始部门名称（可选）
          </label>
          <input
            id="setup-dept"
            type="text"
            value={initialDepartmentName}
            onChange={(e) => setInitialDepartmentName(e.target.value)}
            placeholder="例如：平台数据部（留空则稍后在工作台创建）"
            className="w-full rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3.5 py-2.5 text-sm text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)] focus:ring-2 focus:ring-teal-600/15"
          />
        </div>

        <button
          type="submit"
          disabled={submitting}
          className="flex w-full items-center justify-center gap-2 rounded-xl bg-[var(--accent-primary)] px-4 py-2.5 text-sm font-medium text-white shadow-xs transition hover:bg-[var(--accent-hover)] disabled:opacity-60"
        >
          {submitting ? <Loader2 className="h-4 w-4 animate-spin" /> : <ShieldCheck className="h-4 w-4" />}
          <span>{submitting ? "正在初始化..." : "创建平台超级管理员并进入控制台"}</span>
        </button>
      </form>
    </AuthShell>
  );
}
