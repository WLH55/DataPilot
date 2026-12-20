"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { Check, ChevronDown, Keyboard, Plus, Search, X } from "lucide-react";
import type { SemanticTableFull } from "@/lib/types";

interface SearchableTableMultiSelectProps {
  tables: SemanticTableFull[];
  values: string[];
  onChange: (next: string[]) => void;
  placeholder?: string;
  allowManualFallback?: boolean;
  ariaLabel?: string;
}

/** Searchable multi-table picker rendering removable pill chips with optional manual add. */
export function SearchableTableMultiSelect({
  tables,
  values,
  onChange,
  placeholder = "点击选择适用数据表（留空表示全局通用）...",
  allowManualFallback = true,
  ariaLabel = "选择多张数据表",
}: SearchableTableMultiSelectProps) {
  const [open, setOpen] = useState(false);
  const [search, setSearch] = useState("");
  const [manualText, setManualText] = useState("");
  const [showManual, setShowManual] = useState(false);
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

  const tableByFqn = useMemo(
    () => new Map(tables.map((t) => [t.table_fqn, t])),
    [tables],
  );

  const selectedSet = useMemo(() => new Set(values), [values]);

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

  function toggleValue(fqn: string) {
    if (selectedSet.has(fqn)) {
      onChange(values.filter((v) => v !== fqn));
    } else {
      onChange([...values, fqn]);
    }
  }

  function addManual() {
    const cleaned = manualText.trim();
    if (!cleaned) return;
    if (!selectedSet.has(cleaned)) {
      onChange([...values, cleaned]);
    }
    setManualText("");
  }

  return (
    <div ref={containerRef} className="relative space-y-1.5">
      <button
        type="button"
        aria-label={ariaLabel}
        aria-expanded={open}
        onClick={() => setOpen((prev) => !prev)}
        className="flex min-h-[34px] w-full flex-wrap items-center justify-between gap-1.5 rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-left text-xs hover:border-[var(--border-strong)]"
      >
        <div className="flex min-w-0 flex-1 flex-wrap items-center gap-1">
          {values.length === 0 ? (
            <span className="text-[var(--text-muted)]">{placeholder}</span>
          ) : (
            values.map((fqn) => {
              const info = tableByFqn.get(fqn);
              return (
                <span
                  key={fqn}
                  className="inline-flex max-w-full items-center gap-1 rounded-md bg-[var(--accent-soft)] px-1.5 py-0.5 text-[11px] font-medium text-[var(--accent-primary)]"
                >
                  <span className="truncate">{info?.display_name || fqn}</span>
                  <span
                    role="button"
                    tabIndex={-1}
                    aria-label={`移除 ${fqn}`}
                    onClick={(e) => {
                      e.stopPropagation();
                      onChange(values.filter((v) => v !== fqn));
                    }}
                    className="rounded hover:bg-teal-200/60"
                  >
                    <X className="h-3 w-3" />
                  </span>
                </span>
              );
            })
          )}
        </div>
        <ChevronDown className="h-3.5 w-3.5 shrink-0 text-[var(--text-muted)]" />
      </button>

      {open ? (
        <div className="dp-popover absolute left-0 right-0 z-40 mt-1 overflow-hidden rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] shadow-lg">
          <div className="flex items-center gap-1.5 border-b border-[var(--border-hairline)] px-2.5 py-2">
            <Search className="h-3.5 w-3.5 shrink-0 text-[var(--text-muted)]" />
            <input
              type="text"
              autoFocus
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              placeholder="搜索表中文名或英文名..."
              className="min-w-0 flex-1 bg-transparent text-xs outline-none"
            />
            {values.length > 0 ? (
              <button
                type="button"
                onClick={() => onChange([])}
                className="shrink-0 text-[10px] text-[var(--danger)] hover:underline"
              >
                清空
              </button>
            ) : null}
          </div>
          <div className="max-h-56 overflow-y-auto p-1">
            {filtered.length === 0 ? (
              <div className="px-2.5 py-3 text-center text-[11px] text-[var(--text-muted)]">
                未找到匹配表
              </div>
            ) : (
              filtered.map((tbl) => {
                const checked = selectedSet.has(tbl.table_fqn);
                return (
                  <button
                    key={`${tbl.datasource_id}-${tbl.table_fqn}`}
                    type="button"
                    onClick={() => toggleValue(tbl.table_fqn)}
                    className={`flex w-full items-start justify-between gap-2 rounded-lg px-2.5 py-1.5 text-left text-xs hover:bg-[var(--bg-canvas)] ${
                      checked ? "bg-[var(--accent-soft)]/70" : ""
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
                    {checked ? (
                      <Check className="mt-1 h-3.5 w-3.5 shrink-0 text-[var(--accent-primary)]" />
                    ) : null}
                  </button>
                );
              })
            )}
          </div>
          {allowManualFallback ? (
            <div className="border-t border-[var(--border-hairline)] bg-[var(--bg-canvas)] px-2.5 py-2">
              {showManual ? (
                <div className="flex items-center gap-1.5">
                  <input
                    type="text"
                    value={manualText}
                    onChange={(e) => setManualText(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === "Enter") {
                        e.preventDefault();
                        addManual();
                      }
                    }}
                    placeholder="输入未录入表名并回车"
                    className="min-w-0 flex-1 rounded-lg border border-[var(--border-hairline)] bg-white px-2 py-1 font-mono text-[11px]"
                  />
                  <button
                    type="button"
                    onClick={addManual}
                    className="inline-flex items-center gap-0.5 rounded-lg bg-[var(--accent-primary)] px-2 py-1 text-[11px] text-white"
                  >
                    <Plus className="h-3 w-3" />
                    <span>添加</span>
                  </button>
                </div>
              ) : (
                <button
                  type="button"
                  onClick={() => setShowManual(true)}
                  className="inline-flex items-center gap-1 text-[11px] text-[var(--text-secondary)] hover:text-[var(--accent-primary)]"
                >
                  <Keyboard className="h-3 w-3" />
                  <span>手动添加未录入表名</span>
                </button>
              )}
            </div>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}
