"use client";

import type { ReactNode } from "react";

interface FieldHintProps {
  label: string;
  hint?: string;
  optional?: boolean;
  htmlFor?: string;
  children?: ReactNode;
  className?: string;
}

/** Consistent Chinese field label with optional badge and concise plain-language hint. */
export function FieldHint({
  label,
  hint,
  optional = false,
  htmlFor,
  children,
  className = "",
}: FieldHintProps) {
  return (
    <div className={`space-y-1 ${className}`}>
      <div className="flex flex-wrap items-center justify-between gap-1">
        <label
          htmlFor={htmlFor}
          className="inline-flex items-center gap-1.5 text-[11px] font-medium text-[var(--text-secondary)]"
        >
          <span>{label}</span>
          {optional ? (
            <span className="rounded bg-slate-100 px-1 py-0.5 text-[10px] font-normal text-[var(--text-muted)]">
              可选
            </span>
          ) : null}
        </label>
        {children}
      </div>
      {hint ? <p className="text-[10px] leading-snug text-[var(--text-muted)]">{hint}</p> : null}
    </div>
  );
}
