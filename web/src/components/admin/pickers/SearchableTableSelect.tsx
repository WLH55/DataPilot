"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { Check, ChevronDown, Keyboard, Search, X } from "lucide-react";
import type { SemanticTableFull } from "@/lib/types";

interface SearchableTableSelectProps {
  tables: SemanticTableFull[];
  value: string;
  onChange: (value: string) => void;
  placeholder?: string;
  allowWildcard?: boolean;
  wildcardLabel?: string;
  allowManualFallback?: boolean;
  disabled?: boolean;
  className?: string;
  ariaLabel?: string;
}

/** Searchable single-table picker showing Chinese display_name, table_fqn, and dialect badge. */
export function SearchableTableSelect({
  tables,
  value,
  onChange,
  placeholder = "选择数据表...",
  allowWildcard = false,
  wildcardLabel = "全部已授权表 (*)",
  allowManualFallback = true,
  disabled = false,
  className = "",
  ariaLabel = "选择数据表",
}: SearchableTableSelectProps) {
  const [open, setOpen] = useState(false);
  const [search, setSearch] = useState("");
  const [manualMode, setManualMode] = useState(false);
  const containerRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    if (!open) return;
    function handleOutside(e: MouseEvent) {
      if (containerRef.current && !containerRef.current.contains(e.target as Node)) {
        setOpen(false);
      }
    }
    document.addEventListener("mousedown", handleOutside);
    return () => document.removeEventListener("mousedown", handleOutside);
  }, [open]);

  const selectedTable = useMemo(
    () => tables.find((t) => t.table_fqn === value) ?? null,
    [tables, value],
  );

  const filtered = useMemo(() => {
    const q = search.trim().toLowerCase();
    if (!q) return tables;
    return tables.filter(
      (t) =>
        t.table_fqn.toLowerCase().includes(q) ||
        (t.display_name || "").toLowerCase().includes(q) ||
        (t.dialect || "").toLowerCase().includes(q),
    );
  }, [tables, search]);

  if (manualMode) {
    return (
      <div className={`flex items-center gap-1.5 ${className}`}>
        <input
          type="text"
          value={value}
          disabled={disabled}
          aria-label={ariaLabel}
          onChange={(e) => onChange(e.target.value)}
          placeholder={allowWildcard ? "输入表名或 *" : "手动输入表全名（如 db.table）"}
          className="min-w-0 flex-1 rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2.5 py-1.5 font-mono text-xs outline-none focus:border-[var(--accent-primary)]"
        />
        <button
          type="button"
          onClick={() => setManualMode(false)}
          title="切回下拉选择"
          className="shrink-0 rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2 py-1.5 text-[11px] text-[var(--accent-primary)] hover:bg-[var(--accent-soft)]"
        >
          下拉
        </button>
      </div>
    );
  }

  return (
    <div ref={containerRef} className={`relative min-w-0 ${className}`}>
      <button
        type="button"
        disabled={disabled}
        aria-label={ariaLabel}
        aria-expanded={open}
        onClick={() => setOpen((prev) => !prev)}
        className="flex w-full items-center justify-between gap-2 rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-left text-xs transition hover:border-[var(--border-strong)] disabled:opacity-50"
      >
        <div className="min-w-0 flex-1 truncate">
          {value === "*" && allowWildcard ? (
            <span className="font-medium text-[var(--accent-primary)]">{wildcardLabel}</span>
          ) : selectedTable ? (
            <span className="inline-flex max-w-full items-center gap-1.5">
              <span className="truncate font-medium text-[var(--text-primary)]">
                {selectedTable.display_name || selectedTable.table_fqn}
              </span>
              <span className="hidden truncate font-mono text-[10px] text-[var(--text-muted)] sm:inline">
                ({selectedTable.table_fqn})
              </span>
            </span>
          ) : value ? (
            <span className="font-mono text-[var(--text-primary)]">{value}</span>
          ) : (
            <span className="text-[var(--text-muted)]">{placeholder}</span>
          )}
        </div>
        <div className="flex shrink-0 items-center gap-1">
          {value && !disabled ? (
            <span
              role="button"
              tabIndex={-1}
              aria-label="清空所选表"
              onClick={(e) => {
                e.stopPropagation();
                onChange("");
              }}
              className="rounded p-0.5 text-[var(--text-muted)] hover:bg-[var(--bg-subtle)] hover:text-[var(--danger)]"
            >
              <X className="h-3 w-3" />
            </span>
          ) : null}
          <ChevronDown className="h-3.5 w-3.5 text-[var(--text-muted)]" />
        </div>
      </button>

      {open ? (
        <div className="dp-popover absolute left-0 right-0 top-full z-40 mt-1 overflow-hidden rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] shadow-lg">
          <div className="flex items-center gap-1.5 border-b border-[var(--border-hairline)] px-2.5 py-2">
            <Search className="h-3.5 w-3.5 shrink-0 text-[var(--text-muted)]" />
            <input
              type="text"
              autoFocus
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              placeholder="搜索中文名 / 英文表名 / 方言..."
              className="min-w-0 flex-1 bg-transparent text-xs outline-none placeholder:text-[var(--text-muted)]"
            />
          </div>
          <div className="max-h-56 overflow-y-auto p-1">
            {allowWildcard ? (
              <button
                type="button"
                onClick={() => {
                  onChange("*");
                  setOpen(false);
                  setSearch("");
                }}
                className={`flex w-full items-center justify-between rounded-lg px-2.5 py-1.5 text-left text-xs hover:bg-[var(--accent-soft)] ${
                  value === "*" ? "bg-[var(--accent-soft)] text-[var(--accent-primary)]" : ""
                }`}
              >
                <span className="font-medium">{wildcardLabel}</span>
                {value === "*" ? <Check className="h-3.5 w-3.5" /> : null}
              </button>
            ) : null}

            {filtered.length === 0 ? (
              <div className="px-2.5 py-3 text-center text-[11px] text-[var(--text-muted)]">
                未找到匹配的语义表
              </div>
            ) : (
              filtered.map((tbl) => {
                const active = value === tbl.table_fqn;
                return (
                  <button
                    key={`${tbl.datasource_id}-${tbl.table_fqn}`}
                    type="button"
                    onClick={() => {
                      onChange(tbl.table_fqn);
                      setOpen(false);
                      setSearch("");
                    }}
                    className={`flex w-full items-start justify-between gap-2 rounded-lg px-2.5 py-1.5 text-left text-xs hover:bg-[var(--bg-canvas)] ${
                      active ? "bg-[var(--accent-soft)]/70" : ""
                    }`}
                  >
                    <div className="min-w-0 flex-1">
                      <div className="flex items-center gap-1.5">
                        <span className="truncate font-medium text-[var(--text-primary)]">
                          {tbl.display_name || tbl.table_fqn}
                        </span>
                        <span className="shrink-0 rounded bg-slate-100 px-1 py-0.5 font-mono text-[9px] uppercase text-slate-600">
                          {tbl.dialect}
                        </span>
                      </div>
                      <div className="truncate font-mono text-[10px] text-[var(--text-muted)]">
                        {tbl.table_fqn}
                      </div>
                    </div>
                    {active ? (
                      <Check className="mt-1 h-3.5 w-3.5 shrink-0 text-[var(--accent-primary)]" />
                    ) : null}
                  </button>
                );
              })
            )}
          </div>
          {allowManualFallback ? (
            <div className="border-t border-[var(--border-hairline)] bg-[var(--bg-canvas)] px-2.5 py-1.5">
              <button
                type="button"
                onClick={() => {
                  setOpen(false);
                  setManualMode(true);
                }}
                className="inline-flex items-center gap-1 text-[11px] text-[var(--text-secondary)] hover:text-[var(--accent-primary)]"
              >
                <Keyboard className="h-3 w-3" />
                <span>表未录入？切换手动输入</span>
              </button>
            </div>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}
