"use client";

import type { ReactNode } from "react";
import { ShieldCheck } from "lucide-react";

interface AuthShellProps {
  title: string;
  subtitle: string;
  children: ReactNode;
  footer?: ReactNode;
  maxWidthClass?: string;
}

export function DataPilotMark({ className = "h-7 w-7" }: { className?: string }) {
  return (
    <svg
      viewBox="0 0 32 32"
      fill="none"
      aria-hidden="true"
      className={className}
    >
      <rect width="32" height="32" rx="8" fill="#0F766E" />
      <path
        d="M8.5 22V15.5M14 22V11.5M19.5 22V14M23.5 10.5L19.5 14L14 11.5L8.5 15.5"
        stroke="#FFFFFF"
        strokeWidth="2.2"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
      <circle cx="23.5" cy="10.5" r="2" fill="#99F6E4" />
    </svg>
  );
}

export function AuthShell({
  title,
  subtitle,
  children,
  footer,
  maxWidthClass = "max-w-[440px]",
}: AuthShellProps) {
  return (
    <div
      className="relative flex min-h-screen flex-col items-center justify-center px-4 py-10"
      style={{
        backgroundColor: "var(--bg-canvas)",
        backgroundImage:
          "radial-gradient(circle at 1px 1px, rgba(148, 163, 184, 0.22) 1px, transparent 0)",
        backgroundSize: "24px 24px",
      }}
    >
      <div className={`w-full ${maxWidthClass}`}>
        <div className="mb-6 flex flex-col items-center text-center">
          <div className="mb-3 flex items-center gap-2.5">
            <DataPilotMark className="h-9 w-9 shadow-sm" />
            <div className="text-left">
              <div className="text-lg font-semibold tracking-tight text-[var(--text-primary)]">
                DataPilot
              </div>
              <div className="text-xs text-[var(--text-muted)]">
                企业级智能问数与分析工作台
              </div>
            </div>
          </div>
          <div className="inline-flex items-center gap-1.5 rounded-full border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3 py-1 text-xs font-medium text-[var(--text-secondary)] shadow-2xs">
            <ShieldCheck className="h-3.5 w-3.5 text-[var(--accent-primary)]" />
            <span>HttpOnly 会话保护 · 权限实时生效</span>
          </div>
        </div>

        <div className="dp-card rounded-2xl p-6 sm:p-7">
          <div className="mb-5">
            <h1 className="text-xl font-semibold tracking-tight text-[var(--text-primary)]">
              {title}
            </h1>
            <p className="mt-1 text-sm text-[var(--text-secondary)]">{subtitle}</p>
          </div>
          {children}
        </div>

        {footer ? (
          <div className="mt-5 text-center text-sm text-[var(--text-secondary)]">{footer}</div>
        ) : null}
      </div>
    </div>
  );
}
