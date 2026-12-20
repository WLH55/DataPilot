"use client";

import { useMemo, useState } from "react";
import {
  AlertCircle,
  ArrowRight,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Loader2,
  X,
} from "lucide-react";
import { ColumnSingleSelect, FieldHint } from "@/components/admin/pickers";
import { api, ApiError } from "@/lib/api";
import type {
  Additivity,
  DraftCommitResponse,
  DraftPreviewResponse,
  DraftPreviewTableItem,
  SemanticTableFull,
} from "@/lib/types";

interface DraftReviewModalProps {
  preview: DraftPreviewResponse;
  onClose: () => void;
  onCommitted: (res: DraftCommitResponse) => void;
  onJumpToSemantic: (filter: { datasourceId: string; status: string }) => void;
}

const SYNC_BADGE: Record<DraftPreviewTableItem["sync_state"], { label: string; cls: string }> = {
  new: { label: "新增", cls: "bg-[var(--accent-soft)] text-[var(--accent-primary)]" },
  drifted: { label: "结构漂移", cls: "bg-amber-100 text-amber-900" },
  unchanged: { label: "无变更", cls: "bg-slate-100 text-slate-600" },
};

export function DraftReviewModal({
  preview,
  onClose,
  onCommitted,
  onJumpToSemantic,
}: DraftReviewModalProps) {
  const [items, setItems] = useState<DraftPreviewTableItem[]>(() => structuredClone(preview.tables));
  const [selectedFqns, setSelectedFqns] = useState<Set<string>>(
    () =>
      new Set(
        preview.tables
          .filter((item) => item.sync_state === "new" || item.sync_state === "drifted")
          .map((item) => item.table.table_fqn),
      ),
  );
  const [expandedFqn, setExpandedFqn] = useState<string | null>(null);
  const [targetStatus, setTargetStatus] = useState<"draft" | "certified">("draft");
  const [rebuildEmbeddings, setRebuildEmbeddings] = useState(true);
  const [committing, setCommitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [commitResult, setCommitResult] = useState<DraftCommitResponse | null>(null);

  const counts = useMemo(() => {
    let n = 0;
    let d = 0;
    let u = 0;
    for (const item of items) {
      if (item.sync_state === "new") n += 1;
      else if (item.sync_state === "drifted") d += 1;
      else u += 1;
    }
    return { newCount: n, driftedCount: d, unchangedCount: u };
  }, [items]);

  const anchorsByTable = useMemo(() => {
    const map = new Map<string, number>();
    for (const a of preview.anchors) {
      const k = a.table_fqn.toLowerCase();
      map.set(k, (map.get(k) ?? 0) + 1);
    }
    return map;
  }, [preview.anchors]);

  function toggleSelect(fqn: string) {
    setSelectedFqns((prev) => {
      const next = new Set(prev);
      if (next.has(fqn)) next.delete(fqn);
      else next.add(fqn);
      return next;
    });
  }

  function updateTable(fqn: string, updater: (tbl: SemanticTableFull) => SemanticTableFull) {
    setItems((prev) =>
      prev.map((item) =>
        item.table.table_fqn === fqn ? { ...item, table: updater(item.table) } : item,
      ),
    );
  }

  async function handleCommit() {
    const selectedTables = items
      .filter((item) => selectedFqns.has(item.table.table_fqn))
      .map((item) => item.table);
    if (selectedTables.length === 0) {
      setError("请至少勾选 1 张需要入库的数据表。");
      return;
    }
    setCommitting(true);
    setError(null);
    try {
      const fqnSet = new Set(selectedTables.map((t) => t.table_fqn.toLowerCase()));
      const matchedAnchors = preview.anchors.filter((a) =>
        fqnSet.has(a.table_fqn.toLowerCase()),
      );
      const res = await api.draftCommitDatasource(preview.datasource_id, {
        tables: selectedTables,
        anchors: matchedAnchors,
        target_status: targetStatus,
        rebuild_embeddings: rebuildEmbeddings,
      });
      setCommitResult(res);
      onCommitted(res);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "提交入库失败。");
    } finally {
      setCommitting(false);
    }
  }

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label="扫描结果预览与审核入库"
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/40 p-4"
      onClick={onClose}
    >
      <div
        onClick={(e) => e.stopPropagation()}
        className="dp-popover flex max-h-[90vh] w-full max-w-5xl flex-col overflow-hidden rounded-2xl text-xs"
      >
        <div className="flex items-start justify-between gap-3 border-b border-[var(--border-hairline)] px-5 py-3.5">
          <div>
            <h3 className="text-sm font-semibold text-[var(--text-primary)]">
              扫描预览与审核：{preview.datasource_name}（{preview.dialect.toUpperCase()}）
            </h3>
            <p className="mt-0.5 text-[11px] text-[var(--text-muted)]">
              本次扫描为<strong>只读预览，尚未写入数据库</strong>。请勾选需要入库的表，可展开微调中文名、表类型、分区保护与禁查列后确认导入。
            </p>
          </div>
          <button type="button" onClick={onClose} className="rounded-lg p-1 hover:bg-[var(--bg-subtle)]">
            <X className="h-4 w-4" />
          </button>
        </div>

        <div className="flex-1 space-y-3 overflow-y-auto px-5 py-4">
          {error ? (
            <div
              role="alert"
              className="flex items-start gap-2 rounded-xl border border-red-200 bg-[var(--danger-bg)] px-3 py-2 text-red-800"
            >
              <AlertCircle className="mt-0.5 h-4 w-4 shrink-0 text-[var(--danger)]" />
              <span>{error}</span>
            </div>
          ) : null}

          {commitResult ? (
            <div className="rounded-2xl border border-teal-200 bg-[var(--accent-soft)] p-5 text-teal-950">
              <div className="flex items-center gap-2 text-sm font-semibold">
                <CheckCircle2 className="h-5 w-5 text-[var(--accent-primary)]" />
                <span>已完成审核入库（状态：{commitResult.target_status === "certified" ? "已认证" : "草稿"}）</span>
              </div>
              <div className="mt-2 tabular-nums">
                入库表：{commitResult.tables_committed} 张 · 字段：{commitResult.columns_committed} 列 ·
                值锚点：{commitResult.value_anchors_upserted} 条 · 结构漂移：
                {commitResult.drifted_tables} 张
              </div>
              {commitResult.affected_metrics && commitResult.affected_metrics.length > 0 ? (
                <div
                  role="alert"
                  className="mt-3 rounded-xl border border-amber-300 bg-amber-50 p-3 text-amber-950"
                >
                  <div className="font-semibold">
                    受结构漂移影响的已认证指标（已自动标为不兼容，请核对后一键重新认证）：
                  </div>
                  <ul className="mt-1.5 list-disc space-y-0.5 pl-4">
                    {commitResult.affected_metrics.map((metric) => (
                      <li key={metric.id}>
                        <span className="font-medium">{metric.display_name || metric.name}</span>{" "}
                        <span className="font-mono text-[10px] text-amber-800">
                          ({metric.name} · {metric.table_fqn})
                        </span>
                      </li>
                    ))}
                  </ul>
                </div>
              ) : null}
              {commitResult.warnings.length > 0 ? (
                <div className="mt-1.5 text-amber-800">{commitResult.warnings.join("；")}</div>
              ) : null}
              <div className="mt-4 flex flex-wrap gap-2">
                <button
                  type="button"
                  onClick={() =>
                    onJumpToSemantic({
                      datasourceId: commitResult.datasource_id,
                      status: commitResult.target_status,
                    })
                  }
                  className="inline-flex items-center gap-1.5 rounded-xl bg-[var(--accent-primary)] px-4 py-2 text-xs font-medium text-white hover:bg-[var(--accent-hover)]"
                >
                  <span>前往语义资产查看本次入库表</span>
                  <ArrowRight className="h-3.5 w-3.5" />
                </button>
                <button
                  type="button"
                  onClick={onClose}
                  className="rounded-xl border border-teal-300 bg-white px-3.5 py-2 text-xs font-medium"
                >
                  关闭
                </button>
              </div>
            </div>
          ) : (
            <>
              <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl bg-[var(--bg-canvas)] px-3.5 py-2">
                <div className="flex flex-wrap items-center gap-2 tabular-nums">
                  <span className="font-medium">发现 {items.length} 张表</span>
                  <span className="rounded bg-[var(--accent-soft)] px-1.5 py-0.5 text-[10px] text-[var(--accent-primary)]">
                    新增 {counts.newCount}
                  </span>
                  <span className="rounded bg-amber-100 px-1.5 py-0.5 text-[10px] text-amber-900">
                    结构漂移 {counts.driftedCount}
                  </span>
                  <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[10px] text-slate-600">
                    无变更 {counts.unchangedCount}
                  </span>
                  <span className="text-[11px] text-[var(--text-muted)]">
                    已选 {selectedFqns.size} 张 · 采样值锚点 {preview.anchors.length} 条
                  </span>
                </div>
                <div className="flex items-center gap-2 text-[11px]">
                  <button
                    type="button"
                    onClick={() => setSelectedFqns(new Set(items.map((i) => i.table.table_fqn)))}
                    className="text-[var(--accent-primary)] hover:underline"
                  >
                    全选
                  </button>
                  <button
                    type="button"
                    onClick={() =>
                      setSelectedFqns(
                        new Set(
                          items
                            .filter((i) => i.sync_state !== "unchanged")
                            .map((i) => i.table.table_fqn),
                        ),
                      )
                    }
                    className="text-[var(--accent-primary)] hover:underline"
                  >
                    仅选新增/漂移
                  </button>
                  <button
                    type="button"
                    onClick={() => setSelectedFqns(new Set())}
                    className="text-[var(--text-muted)] hover:underline"
                  >
                    清空
                  </button>
                </div>
              </div>

              {preview.errors.length > 0 ? (
                <div className="rounded-xl border border-amber-200 bg-[var(--warn-bg)] px-3 py-2 text-[11px] text-amber-900">
                  部分表扫描提示：{preview.errors.slice(0, 3).join("；")}
                </div>
              ) : null}

              <div className="space-y-2">
                {items.map((item) => {
                  const tbl = item.table;
                  const checked = selectedFqns.has(tbl.table_fqn);
                  const expanded = expandedFqn === tbl.table_fqn;
                  const badge = SYNC_BADGE[item.sync_state];
                  const partEnabled = Boolean(tbl.partition_column);
                  const anchorCnt = anchorsByTable.get(tbl.table_fqn.toLowerCase()) ?? 0;

                  return (
                    <div
                      key={tbl.table_fqn}
                      className={`rounded-xl border ${
                        checked ? "border-teal-300 bg-[var(--accent-soft)]/20" : "border-[var(--border-hairline)] bg-[var(--bg-surface)]"
                      }`}
                    >
                      <div className="flex flex-wrap items-center gap-2 px-3 py-2.5">
                        <input
                          type="checkbox"
                          checked={checked}
                          aria-label={`勾选表 ${tbl.table_fqn}`}
                          onChange={() => toggleSelect(tbl.table_fqn)}
                        />
                        <button
                          type="button"
                          onClick={() => setExpandedFqn(expanded ? null : tbl.table_fqn)}
                          className="flex min-w-0 flex-1 items-center gap-2 text-left"
                        >
                          {expanded ? (
                            <ChevronDown className="h-3.5 w-3.5 shrink-0 text-[var(--text-muted)]" />
                          ) : (
                            <ChevronRight className="h-3.5 w-3.5 shrink-0 text-[var(--text-muted)]" />
                          )}
                          <span className="truncate font-medium text-[var(--text-primary)]">
                            {tbl.display_name || tbl.table_fqn}
                          </span>
                          <span className="truncate font-mono text-[11px] text-[var(--text-muted)]">
                            {tbl.table_fqn}
                          </span>
                          <span className={`shrink-0 rounded px-1.5 py-0.5 text-[10px] font-medium ${badge.cls}`}>
                            {badge.label}
                          </span>
                          <span className="shrink-0 rounded bg-slate-100 px-1.5 py-0.5 text-[10px] text-slate-600">
                            {tbl.table_role === "fact" ? "事实表" : "维表"}
                          </span>
                        </button>
                        <div className="shrink-0 text-[10px] text-[var(--text-muted)] tabular-nums">
                          {tbl.columns.length} 列 · {anchorCnt} 锚点
                        </div>
                      </div>

                      {item.sync_state === "drifted" &&
                      (item.added_columns.length > 0 || item.removed_columns.length > 0) ? (
                        <div className="border-t border-amber-200/70 bg-amber-50/50 px-9 py-1 text-[10px] text-amber-900">
                          {item.added_columns.length > 0
                            ? `新增字段：${item.added_columns.join(", ")} `
                            : ""}
                          {item.removed_columns.length > 0
                            ? `缺失字段：${item.removed_columns.join(", ")}`
                            : ""}
                        </div>
                      ) : null}

                      {expanded ? (
                        <div className="space-y-3 border-t border-[var(--border-hairline)] bg-[var(--bg-surface)] p-3.5">
                          <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-3">
                            <div>
                              <FieldHint label="中文显示名" />
                              <input
                                value={tbl.display_name}
                                onChange={(e) =>
                                  updateTable(tbl.table_fqn, (t) => ({
                                    ...t,
                                    display_name: e.target.value,
                                  }))
                                }
                                className="mt-1 w-full rounded-lg border border-[var(--border-hairline)] px-2.5 py-1.5"
                              />
                            </div>
                            <div>
                              <FieldHint label="表类型" hint="防多事实表直连数据翻倍" />
                              <select
                                value={tbl.table_role}
                                onChange={(e) => {
                                  const role = e.target.value as "fact" | "dimension";
                                  updateTable(tbl.table_fqn, (t) => ({
                                    ...t,
                                    table_role: role,
                                    ...(role === "dimension"
                                      ? { partition_column: null, max_partition_span_days: null }
                                      : {}),
                                  }));
                                }}
                                className="mt-1 w-full rounded-lg border border-[var(--border-hairline)] px-2 py-1.5"
                              >
                                <option value="fact">事实表 (fact)</option>
                                <option value="dimension">维表 (dimension)</option>
                              </select>
                            </div>
                            <div>
                              <FieldHint label="时间/分区保护" optional>
                                <input
                                  type="checkbox"
                                  checked={partEnabled}
                                  onChange={(e) =>
                                    updateTable(tbl.table_fqn, (t) => ({
                                      ...t,
                                      partition_column: e.target.checked
                                        ? (t.columns.find((c) => c.is_partition_key || c.is_time_column)
                                            ?.column_name ?? t.columns[0]?.column_name ?? null)
                                        : null,
                                      max_partition_span_days: e.target.checked ? 90 : null,
                                    }))
                                  }
                                />
                              </FieldHint>
                              {partEnabled ? (
                                <ColumnSingleSelect
                                  columns={tbl.columns}
                                  value={tbl.partition_column ?? ""}
                                  onChange={(col) =>
                                    updateTable(tbl.table_fqn, (t) => ({
                                      ...t,
                                      partition_column: col || null,
                                    }))
                                  }
                                  className="mt-1"
                                />
                              ) : (
                                <div className="mt-1.5 text-[10px] text-[var(--text-muted)]">
                                  已关闭（维表/小表无需设置）
                                </div>
                              )}
                            </div>
                          </div>

                          <div className="max-h-52 space-y-1 overflow-y-auto pr-1">
                            {tbl.columns.map((c, cIdx) => (
                              <div
                                key={c.column_name}
                                className="grid grid-cols-12 items-center gap-1.5 rounded-lg border border-[var(--border-hairline)] px-2 py-1"
                              >
                                <span className="col-span-3 truncate font-mono text-[11px]" title={c.data_type}>
                                  {c.column_name}
                                </span>
                                <input
                                  value={c.description}
                                  onChange={(e) =>
                                    updateTable(tbl.table_fqn, (t) => ({
                                      ...t,
                                      columns: t.columns.map((col, idx) =>
                                        idx === cIdx ? { ...col, description: e.target.value } : col,
                                      ),
                                    }))
                                  }
                                  placeholder="中文说明"
                                  className="col-span-4 rounded border border-[var(--border-hairline)] px-1.5 py-0.5 text-[11px]"
                                />
                                <select
                                  value={c.additivity}
                                  onChange={(e) =>
                                    updateTable(tbl.table_fqn, (t) => ({
                                      ...t,
                                      columns: t.columns.map((col, idx) =>
                                        idx === cIdx
                                          ? { ...col, additivity: e.target.value as Additivity }
                                          : col,
                                      ),
                                    }))
                                  }
                                  className="col-span-2 rounded border border-[var(--border-hairline)] px-1 py-0.5 text-[10px]"
                                >
                                  <option value="none">维度</option>
                                  <option value="additive">可加</option>
                                  <option value="semi_additive">半可加</option>
                                  <option value="non_additive">不可加</option>
                                </select>
                                <label className="col-span-1 flex items-center gap-0.5 text-[10px]">
                                  <input
                                    type="checkbox"
                                    checked={c.is_pii}
                                    onChange={(e) =>
                                      updateTable(tbl.table_fqn, (t) => ({
                                        ...t,
                                        columns: t.columns.map((col, idx) =>
                                          idx === cIdx ? { ...col, is_pii: e.target.checked } : col,
                                        ),
                                      }))
                                    }
                                  />
                                  <span>PII</span>
                                </label>
                                <label className="col-span-2 flex items-center gap-0.5 text-[10px] text-[var(--danger)]">
                                  <input
                                    type="checkbox"
                                    checked={c.is_forbidden}
                                    onChange={(e) =>
                                      updateTable(tbl.table_fqn, (t) => ({
                                        ...t,
                                        columns: t.columns.map((col, idx) =>
                                          idx === cIdx
                                            ? { ...col, is_forbidden: e.target.checked }
                                            : col,
                                        ),
                                      }))
                                    }
                                  />
                                  <span>禁查列</span>
                                </label>
                              </div>
                            ))}
                          </div>
                        </div>
                      ) : null}
                    </div>
                  );
                })}
              </div>
            </>
          )}
        </div>

        {!commitResult ? (
          <div className="flex flex-wrap items-center justify-between gap-3 border-t border-[var(--border-hairline)] bg-[var(--bg-canvas)] px-5 py-3">
            <div className="flex flex-wrap items-center gap-3">
              <div className="flex items-center gap-2">
                <span className="text-[11px] font-medium text-[var(--text-secondary)]">入库状态：</span>
                <select
                  value={targetStatus}
                  onChange={(e) => setTargetStatus(e.target.value as "draft" | "certified")}
                  className="rounded-lg border border-[var(--border-hairline)] bg-white px-2 py-1 text-xs"
                >
                  <option value="draft">存为草稿 (draft)</option>
                  <option value="certified">直接认证 (certified)</option>
                </select>
              </div>
              <label className="flex items-center gap-1.5 text-[11px] text-[var(--text-secondary)]">
                <input
                  type="checkbox"
                  checked={rebuildEmbeddings}
                  onChange={(e) => setRebuildEmbeddings(e.target.checked)}
                />
                <span>入库后同步重建向量</span>
              </label>
            </div>
            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={onClose}
                className="rounded-xl border border-[var(--border-hairline)] bg-white px-3.5 py-1.5"
              >
                取消
              </button>
              <button
                type="button"
                disabled={committing || selectedFqns.size === 0}
                onClick={() => void handleCommit()}
                className="inline-flex items-center gap-1.5 rounded-xl bg-[var(--accent-primary)] px-4 py-1.5 font-medium text-white hover:bg-[var(--accent-hover)] disabled:opacity-50"
              >
                {committing ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : null}
                <span>确认入库 ({selectedFqns.size} 张表)</span>
              </button>
            </div>
          </div>
        ) : null}
      </div>
    </div>
  );
}
