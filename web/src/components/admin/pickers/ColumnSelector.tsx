"use client";

import { useMemo, useState } from "react";
import { Ban, Keyboard, Search } from "lucide-react";
import type { SemanticColumnItem, ValueAnchorItem } from "@/lib/types";

interface ColumnSingleSelectProps {
  columns: SemanticColumnItem[];
  value: string;
  onChange: (value: string) => void;
  placeholder?: string;
  allowWildcard?: boolean;
  wildcardLabel?: string;
  allowManualFallback?: boolean;
  disabled?: boolean;
  ariaLabel?: string;
  className?: string;
}

/** Cascading single-column dropdown populated from the selected table's catalog columns. */
export function ColumnSingleSelect({
  columns,
  value,
  onChange,
  placeholder = "选择列名...",
  allowWildcard = false,
  wildcardLabel = "全部列 (*)",
  allowManualFallback = true,
  disabled = false,
  ariaLabel = "选择列名",
  className = "",
}: ColumnSingleSelectProps) {
  const [manualMode, setManualMode] = useState(columns.length === 0 && Boolean(value));

  if (manualMode || (columns.length === 0 && allowManualFallback)) {
    return (
      <div className={`flex items-center gap-1 ${className}`}>
        <input
          type="text"
          value={value}
          disabled={disabled}
          aria-label={ariaLabel}
          onChange={(e) => onChange(e.target.value)}
          placeholder={allowWildcard ? "列名或 *" : "手动输入列名"}
          className="min-w-0 flex-1 rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2.5 py-1.5 font-mono text-xs outline-none focus:border-[var(--accent-primary)]"
        />
        {columns.length > 0 ? (
          <button
            type="button"
            onClick={() => setManualMode(false)}
            className="shrink-0 rounded-lg border border-[var(--border-hairline)] px-2 py-1.5 text-[11px] text-[var(--accent-primary)]"
          >
            下拉
          </button>
        ) : null}
      </div>
    );
  }

  return (
    <div className={`flex items-center gap-1 ${className}`}>
      <select
        value={value}
        disabled={disabled}
        aria-label={ariaLabel}
        onChange={(e) => onChange(e.target.value)}
        className="min-w-0 flex-1 rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2 py-1.5 font-mono text-xs outline-none focus:border-[var(--accent-primary)] disabled:opacity-50"
      >
        <option value="">{placeholder}</option>
        {allowWildcard ? <option value="*">{wildcardLabel}</option> : null}
        {columns.map((c) => (
          <option key={c.column_name} value={c.column_name}>
            {c.column_name}
            {c.description ? ` — ${c.description.slice(0, 22)}` : ` (${c.data_type})`}
          </option>
        ))}
        {value && value !== "*" && !columns.some((c) => c.column_name === value) ? (
          <option value={value}>{value}（自定义）</option>
        ) : null}
      </select>
      {allowManualFallback ? (
        <button
          type="button"
          title="手动输入列名"
          onClick={() => setManualMode(true)}
          className="shrink-0 rounded-lg border border-[var(--border-hairline)] p-1.5 text-[var(--text-muted)] hover:bg-[var(--bg-subtle)] hover:text-[var(--accent-primary)]"
        >
          <Keyboard className="h-3.5 w-3.5" />
        </button>
      ) : null}
    </div>
  );
}

interface ColumnCheckboxMatrixProps {
  columns: SemanticColumnItem[];
  selected: string[];
  onChange: (next: string[]) => void;
  lockForbidden?: boolean;
  label?: string;
  compact?: boolean;
  emptyHint?: string;
}

/** Searchable checkbox picker for column grants, PII, and required RLS columns. */
export function ColumnCheckboxMatrix({
  columns,
  selected,
  onChange,
  lockForbidden = false,
  label,
  compact = false,
  emptyHint = "当前表暂无目录字段，请先在语义资产中录入字段。",
}: ColumnCheckboxMatrixProps) {
  const [search, setSearch] = useState("");
  const selectedSet = useMemo(() => new Set(selected), [selected]);

  const selectableColumns = useMemo(
    () => (lockForbidden ? columns.filter((c) => !c.is_forbidden) : columns),
    [columns, lockForbidden],
  );

  const filtered = useMemo(() => {
    const q = search.trim().toLowerCase();
    if (!q) return columns;
    return columns.filter(
      (c) =>
        c.column_name.toLowerCase().includes(q) ||
        (c.description || "").toLowerCase().includes(q),
    );
  }, [columns, search]);

  function toggle(colName: string) {
    if (selectedSet.has(colName)) {
      onChange(selected.filter((c) => c !== colName));
    } else {
      onChange([...selected, colName]);
    }
  }

  if (columns.length === 0) {
    return (
      <div className="rounded-xl border border-dashed border-[var(--border-hairline)] px-3 py-2 text-[11px] text-[var(--text-muted)]">
        {emptyHint}
      </div>
    );
  }

  return (
    <div className="space-y-1.5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          {label ? <span className="text-[11px] font-medium text-[var(--text-secondary)]">{label}</span> : null}
          <span className="text-[10px] text-[var(--text-muted)] tabular-nums">
            已选 {selected.length} / {selectableColumns.length}
          </span>
        </div>
        <div className="flex items-center gap-2 text-[11px]">
          <button
            type="button"
            onClick={() => onChange(selectableColumns.map((c) => c.column_name))}
            className="text-[var(--accent-primary)] hover:underline"
          >
            全选可用列
          </button>
          <button
            type="button"
            onClick={() => onChange([])}
            className="text-[var(--text-muted)] hover:text-[var(--danger)] hover:underline"
          >
            清空
          </button>
        </div>
      </div>

      {columns.length > 8 ? (
        <div className="flex items-center gap-1.5 rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2 py-1">
          <Search className="h-3 w-3 shrink-0 text-[var(--text-muted)]" />
          <input
            type="text"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder="筛选列名或中文说明..."
            className="min-w-0 flex-1 bg-transparent text-[11px] outline-none"
          />
        </div>
      ) : null}

      <div
        className={`grid gap-1.5 overflow-y-auto rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-canvas)] p-2 ${
          compact ? "max-h-36 grid-cols-2 sm:grid-cols-3" : "max-h-48 grid-cols-1 sm:grid-cols-2"
        }`}
      >
        {filtered.map((col) => {
          const isLocked = lockForbidden && col.is_forbidden;
          const checked = !isLocked && selectedSet.has(col.column_name);
          return (
            <label
              key={col.column_name}
              title={
                isLocked
                  ? "语义资产已将该列标为禁查列，禁止授权"
                  : col.description || col.data_type
              }
              className={`flex items-start gap-1.5 rounded-lg border px-2 py-1 text-[11px] ${
                isLocked
                  ? "cursor-not-allowed border-red-200/80 bg-red-50/70 text-red-700 opacity-75"
                  : checked
                    ? "cursor-pointer border-teal-300 bg-[var(--accent-soft)]/70 text-[var(--text-primary)]"
                    : "cursor-pointer border-[var(--border-hairline)] bg-[var(--bg-surface)] hover:bg-slate-50"
              }`}
            >
              <input
                type="checkbox"
                checked={checked}
                disabled={isLocked}
                onChange={() => toggle(col.column_name)}
                className="mt-0.5 shrink-0"
              />
              <div className="min-w-0 flex-1">
                <div className="flex flex-wrap items-center gap-1">
                  <span className="truncate font-mono font-medium">{col.column_name}</span>
                  {col.is_forbidden ? (
                    <span className="inline-flex items-center gap-0.5 rounded bg-red-100 px-1 py-0 text-[9px] text-red-700">
                      <Ban className="h-2.5 w-2.5" />
                      禁查
                    </span>
                  ) : null}
                  {col.is_pii && !col.is_forbidden ? (
                    <span className="rounded bg-amber-100 px-1 py-0 text-[9px] text-amber-800">
                      PII
                    </span>
                  ) : null}
                </div>
                {col.description && !compact ? (
                  <div className="truncate text-[10px] text-[var(--text-muted)]">
                    {col.description}
                  </div>
                ) : null}
              </div>
            </label>
          );
        })}
      </div>
    </div>
  );
}

interface ValueAnchorChipsProps {
  anchors: ValueAnchorItem[];
  tableFqn: string;
  columnName: string;
  currentValuesText: string;
  onPickValue: (rawValue: string) => void;
}

/** Clickable value-anchor candidate chips for RLS value inputs. */
export function ValueAnchorChips({
  anchors,
  tableFqn,
  columnName,
  currentValuesText,
  onPickValue,
}: ValueAnchorChipsProps) {
  const candidates = useMemo(() => {
    if (!columnName || columnName === "*") return [];
    const targetCol = columnName.toLowerCase();
    const targetTbl = tableFqn.toLowerCase();
    const matched = anchors.filter(
      (a) =>
        a.column_name.toLowerCase() === targetCol &&
        (targetTbl === "*" || !targetTbl || a.table_fqn.toLowerCase() === targetTbl),
    );
    const seen = new Set<string>();
    const deduped: ValueAnchorItem[] = [];
    for (const item of matched) {
      if (!seen.has(item.raw_value)) {
        seen.add(item.raw_value);
        deduped.push(item);
      }
      if (deduped.length >= 12) break;
    }
    return deduped;
  }, [anchors, tableFqn, columnName]);

  if (candidates.length === 0) return null;
  const activeVals = new Set(
    currentValuesText
      .split(/[,，]/)
      .map((s) => s.trim())
      .filter(Boolean),
  );

  return (
    <div className="flex flex-wrap items-center gap-1 pt-1">
      <span className="text-[10px] text-[var(--text-muted)]">值锚点建议：</span>
      {candidates.map((item) => {
        const picked = activeVals.has(item.raw_value);
        return (
          <button
            key={item.raw_value}
            type="button"
            onClick={() => onPickValue(item.raw_value)}
            className={`rounded-md border px-1.5 py-0.5 text-[10px] transition ${
              picked
                ? "border-teal-300 bg-[var(--accent-soft)] text-[var(--accent-primary)]"
                : "border-[var(--border-hairline)] bg-[var(--bg-surface)] text-[var(--text-secondary)] hover:border-[var(--accent-primary)]"
            }`}
          >
            <span className="font-mono">{item.raw_value}</span>
            {item.display_label ? ` (${item.display_label})` : ""}
          </button>
        );
      })}
    </div>
  );
}
