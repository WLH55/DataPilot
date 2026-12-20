"use client";

import { useState } from "react";
import Link from "next/link";
import {
  Activity,
  ArrowLeft,
  BookOpenCheck,
  Building2,
  CheckCircle2,
  Cpu,
  Database,
  LogOut,
  Users,
  X,
} from "lucide-react";
import { DataPilotMark } from "@/components/AuthShell";
import { AuditPanel } from "@/components/admin/AuditPanel";
import { DatasourcesPanel } from "@/components/admin/DatasourcesPanel";
import { DepartmentsPanel } from "@/components/admin/DepartmentsPanel";
import { ModelsPanel } from "@/components/admin/ModelsPanel";
import { SemanticCatalogPanel } from "@/components/admin/SemanticCatalogPanel";
import { UsersRolesPanel } from "@/components/admin/UsersRolesPanel";
import type { AuthUser } from "@/lib/types";

interface AdminConsoleProps {
  currentUser: AuthUser;
  onLogout: () => Promise<void>;
}

type AdminSection =
  | "datasources"
  | "models"
  | "semantic"
  | "departments"
  | "users_roles"
  | "audit";

export function AdminConsole({ currentUser, onLogout }: AdminConsoleProps) {
  const isSuperAdmin = currentUser.is_admin;
  const [section, setSection] = useState<AdminSection>(
    isSuperAdmin ? "datasources" : "departments",
  );
  const [toast, setToast] = useState<string | null>(null);

  function pushToast(msg: string) {
    setToast(msg);
    setTimeout(() => {
      setToast((cur) => (cur === msg ? null : cur));
    }, 4500);
  }

  const navItems: Array<{
    key: AdminSection;
    label: string;
    icon: typeof Database;
    superOnly: boolean;
  }> = [
    { key: "datasources", label: "数据源管理", icon: Database, superOnly: true },
    { key: "models", label: "模型配置", icon: Cpu, superOnly: true },
    { key: "semantic", label: "语义资产", icon: BookOpenCheck, superOnly: true },
    { key: "departments", label: "部门与邀请", icon: Building2, superOnly: false },
    { key: "users_roles", label: "用户与角色权限", icon: Users, superOnly: true },
    { key: "audit", label: "合规审计", icon: Activity, superOnly: true },
  ];

  const visibleNav = navItems.filter((item) => !item.superOnly || isSuperAdmin);

  return (
    <div className="flex min-h-screen flex-col bg-[var(--bg-canvas)]">
      {/* Top Header */}
      <header className="sticky top-0 z-30 flex h-14 items-center justify-between border-b border-[var(--border-hairline)] bg-[var(--bg-surface)] px-5">
        <div className="flex items-center gap-3">
          <DataPilotMark />
          <span className="text-sm font-semibold text-[var(--text-primary)]">
            {isSuperAdmin ? "DataPilot 平台治理控制台" : "DataPilot 部门管理台"}
          </span>
          <span className="rounded-full bg-[var(--accent-soft)] px-2.5 py-0.5 text-[11px] font-medium text-[var(--accent-primary)]">
            {isSuperAdmin ? "平台超级管理员" : "部门管理员"}
          </span>
        </div>

        <div className="flex items-center gap-2.5 text-xs">
          <span className="hidden text-[var(--text-muted)] sm:inline">
            {currentUser.display_name} ({currentUser.email})
          </span>
          <Link
            href="/"
            className="inline-flex items-center gap-1.5 rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3 py-1.5 font-medium text-[var(--text-secondary)] hover:bg-[var(--bg-subtle)]"
          >
            <ArrowLeft className="h-3.5 w-3.5" />
            <span>返回工作台</span>
          </Link>
          <button
            type="button"
            onClick={() => void onLogout()}
            className="inline-flex items-center gap-1 rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-[var(--text-muted)] hover:border-red-200 hover:bg-red-50 hover:text-[var(--danger)]"
          >
            <LogOut className="h-3.5 w-3.5" />
            <span>退出</span>
          </button>
        </div>
      </header>

      {toast ? (
        <div
          role="status"
          className="fixed right-5 top-16 z-50 flex items-center gap-2 rounded-xl border border-teal-200 bg-[var(--accent-soft)] px-4 py-2.5 text-xs font-medium text-teal-950 shadow-md"
        >
          <CheckCircle2 className="h-4 w-4 text-[var(--accent-primary)]" />
          <span>{toast}</span>
          <button type="button" onClick={() => setToast(null)}>
            <X className="h-3.5 w-3.5" />
          </button>
        </div>
      ) : null}

      <div className="mx-auto flex w-full max-w-[1440px] flex-1 flex-col gap-5 p-5 md:flex-row">
        {/* Left Navigation */}
        <nav
          aria-label="治理控制台导航"
          className="flex shrink-0 flex-row gap-1 overflow-x-auto md:w-52 md:flex-col"
        >
          {visibleNav.map(({ key, label, icon: Icon }) => {
            const active = section === key;
            return (
              <button
                key={key}
                type="button"
                onClick={() => setSection(key)}
                className={`flex shrink-0 items-center gap-2.5 rounded-xl px-3.5 py-2.5 text-left text-xs font-medium transition ${
                  active
                    ? "bg-[var(--accent-primary)] text-white shadow-xs"
                    : "text-[var(--text-secondary)] hover:bg-[var(--bg-surface)] hover:text-[var(--text-primary)]"
                }`}
              >
                <Icon className="h-4 w-4 shrink-0" />
                <span>{label}</span>
              </button>
            );
          })}
        </nav>

        {/* Main Content */}
        <main className="min-w-0 flex-1">
          {section === "datasources" && isSuperAdmin ? (
            <DatasourcesPanel onToast={pushToast} />
          ) : null}
          {section === "models" && isSuperAdmin ? <ModelsPanel onToast={pushToast} /> : null}
          {section === "semantic" && isSuperAdmin ? (
            <SemanticCatalogPanel onToast={pushToast} />
          ) : null}
          {section === "departments" ? (
            <DepartmentsPanel currentUser={currentUser} onToast={pushToast} />
          ) : null}
          {section === "users_roles" && isSuperAdmin ? (
            <UsersRolesPanel currentUser={currentUser} onToast={pushToast} />
          ) : null}
          {section === "audit" && isSuperAdmin ? <AuditPanel /> : null}
        </main>
      </div>
    </div>
  );
}
