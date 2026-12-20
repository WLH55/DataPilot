"use client";

import { useEffect, useState } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { Loader2, ShieldAlert } from "lucide-react";
import { AdminConsole } from "@/components/AdminConsole";
import { api, ApiError } from "@/lib/api";
import type { AuthUser } from "@/lib/types";

export default function AdminPage() {
  const router = useRouter();
  const [user, setUser] = useState<AuthUser | null>(null);
  const [loading, setLoading] = useState(true);
  const [denied, setDenied] = useState(false);

  useEffect(() => {
    let active = true;
    const controller = new AbortController();

    api
      .getMe(controller.signal)
      .then((me) => {
        if (!active) return;
        if (me.status === "pending_approval") {
          router.replace("/pending");
          return;
        }
        if (me.status !== "active") {
          router.replace("/login");
          return;
        }
        const canManage = me.is_admin || (me.managed_departments?.length ?? 0) > 0;
        if (!canManage) {
          setDenied(true);
          setTimeout(() => {
            if (active) router.replace("/");
          }, 1500);
          return;
        }
        setUser(me);
      })
      .catch((err) => {
        if (!active) return;
        if (err instanceof ApiError && err.status === 401) {
          router.replace("/login");
          return;
        }
        router.replace("/login");
      })
      .finally(() => {
        if (active) setLoading(false);
      });

    return () => {
      active = false;
      controller.abort();
    };
  }, [router]);

  async function handleLogout() {
    try {
      await api.logout();
    } catch {
      // Redirect regardless.
    }
    router.replace("/login");
  }

  if (loading) {
    return (
      <div className="flex min-h-screen items-center justify-center bg-[var(--bg-canvas)] text-sm text-[var(--text-muted)]">
        <Loader2 className="mr-2 h-4 w-4 animate-spin text-[var(--accent-primary)]" />
        <span>正在核验管理员权限...</span>
      </div>
    );
  }

  if (denied) {
    return (
      <div className="flex min-h-screen items-center justify-center bg-[var(--bg-canvas)] px-4">
        <div className="dp-card max-w-md rounded-2xl p-6 text-center">
          <ShieldAlert className="mx-auto h-8 w-8 text-[var(--danger)]" />
          <h1 className="mt-3 text-base font-semibold text-[var(--text-primary)]">
            仅管理员可访问控制台
          </h1>
          <p className="mt-1 text-xs text-[var(--text-secondary)]">
            当前账号不具备管理员角色，正在为您返回分析工作台...
          </p>
          <Link
            href="/"
            className="mt-4 inline-flex rounded-xl bg-[var(--accent-primary)] px-4 py-2 text-xs font-medium text-white hover:bg-[var(--accent-hover)]"
          >
            立即返回工作台
          </Link>
        </div>
      </div>
    );
  }

  if (!user) {
    return null;
  }

  return <AdminConsole currentUser={user} onLogout={handleLogout} />;
}
