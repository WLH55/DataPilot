"use client";

import { useCallback, useEffect, useState } from "react";
import {
  AlertCircle,
  BookOpen,
  CheckCircle2,
  Download,
  Edit3,
  FileCode2,
  Loader2,
  Plus,
  RefreshCw,
  Scale,
  ShieldAlert,
  Sparkles,
  Table2,
  Tag,
  Trash2,
  Upload,
  X,
} from "lucide-react";
import {
  ColumnSingleSelect,
  FieldHint,
  SearchableTableMultiSelect,
  SearchableTableSelect,
} from "@/components/admin/pickers";
import { api, ApiError, type SemanticAssetKind } from "@/lib/api";
import type {
  Additivity,
  DatasourceItem,
  SemanticBundlePayload,
  SemanticFewShotItem,
  SemanticImportResponse,
  SemanticMetricItem,
  SemanticRuleItem,
  SemanticStatus,
  SemanticTableFull,
  SemanticTermItem,
  ValueAnchorItem,
} from "@/lib/types";

interface SemanticCatalogPanelProps {
  onToast: (msg: string) => void;
  initialDatasourceId?: string;
  initialStatus?: string;
}

type SemanticTab = "tables" | "metrics" | "terms" | "rules" | "fewshots" | "anchors";

const SEMANTIC_STATUS_META: Record<SemanticStatus, { label: string; cls: string }> = {
  certified: { label: "已认证", cls: "bg-[var(--accent-soft)] text-[var(--accent-primary)]" },
  draft: { label: "草稿", cls: "bg-amber-50 text-amber-800" },
  incompatible: { label: "冲突待复核", cls: "bg-red-50 text-[var(--danger)]" },
  deprecated: { label: "已废弃", cls: "bg-slate-100 text-slate-500" },
};

const ACTIVE_STATUS_META: Record<"active" | "inactive" | "deprecated", { label: string; cls: string }> = {
  active: { label: "生效中", cls: "bg-[var(--accent-soft)] text-[var(--accent-primary)]" },
  inactive: { label: "已停用", cls: "bg-slate-100 text-slate-600" },
  deprecated: { label: "已废弃", cls: "bg-slate-100 text-slate-500" },
};

function splitCsv(raw: string): string[] {
  return raw
    .split(/[,，]/)
    .map((s) => s.trim())
    .filter(Boolean);
}

export function SemanticCatalogPanel({
  onToast,
  initialDatasourceId,
  initialStatus,
}: SemanticCatalogPanelProps) {
  const [subTab, setSubTab] = useState<SemanticTab>("tables");
  const [catalog, setCatalog] = useState<SemanticBundlePayload | null>(null);
  const [datasources, setDatasources] = useState<DatasourceItem[]>([]);
  const [dsFilter, setDsFilter] = useState(initialDatasourceId ?? "");
  const [statusFilter, setStatusFilter] = useState(initialStatus ?? "all");
  const [domainFilter, setDomainFilter] = useState("");
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // Import modal
  const [importOpen, setImportOpen] = useState(false);
  const [importText, setImportText] = useState("");
  const [importAutoEmbed, setImportAutoEmbed] = useState(true);
  const [importPreview, setImportPreview] = useState<SemanticImportResponse | null>(null);
  const [importError, setImportError] = useState<string | null>(null);
  const [selectedIds, setSelectedIds] = useState<Set<string>>(() => new Set());

  // Table editor modal
  const [editingTable, setEditingTable] = useState<SemanticTableFull | null>(null);
  const [tablePartitionEnabled, setTablePartitionEnabled] = useState(false);

  // Metric editor modal
  const [editingMetric, setEditingMetric] = useState<SemanticMetricItem | null>(null);

  // Term editor modal
  const [editingTerm, setEditingTerm] = useState<SemanticTermItem | null>(null);

  // Rule editor modal
  const [editingRule, setEditingRule] = useState<SemanticRuleItem | null>(null);

  // Few-shot editor modal
  const [editingShot, setEditingShot] = useState<SemanticFewShotItem | null>(null);

  // Anchor editor modal
  const [editingAnchor, setEditingAnchor] = useState<ValueAnchorItem | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [cat, dsList] = await Promise.all([
        api.getSemanticCatalog({
          datasource_id: dsFilter || undefined,
          domain: domainFilter.trim() || undefined,
        }),
        api.listDatasources().catch(() => []),
      ]);
      setCatalog(cat);
      setDatasources(dsList);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "加载语义资产失败。");
    } finally {
      setLoading(false);
    }
  }, [domainFilter, dsFilter]);

  useEffect(() => {
    if (initialDatasourceId !== undefined) setDsFilter(initialDatasourceId);
    if (initialStatus !== undefined) setStatusFilter(initialStatus || "all");
  }, [initialDatasourceId, initialStatus]);

  useEffect(() => {
    void load();
  }, [load]);

  async function handleFileUpload(e: React.ChangeEvent<HTMLInputElement>) {
    const file = e.target.files?.[0];
    if (!file) return;
    const text = await file.text();
    setImportText(text);
    setImportPreview(null);
    setImportError(null);
  }

  async function handleRunImport(dryRun: boolean) {
    if (!importText.trim()) {
      setImportError("请先上传或粘贴 YAML / JSON 语义资产包内容。");
      return;
    }
    setBusy(true);
    setError(null);
    setImportError(null);
    try {
      const res = await api.importSemanticBundle({
        content: importText,
        dry_run: dryRun,
        rebuild_embeddings: !dryRun && importAutoEmbed,
      });
      setImportPreview(res);
      if (!dryRun) {
        onToast(
          `语义包导入成功：表 ${res.counts.tables ?? 0}、指标 ${res.counts.metrics ?? 0}、规则 ${res.counts.rules ?? 0}、样例 ${res.counts.fewshots ?? 0}。`,
        );
        await load();
      }
    } catch (err) {
      const msg = err instanceof ApiError ? err.message : "YAML 导入校验失败。";
      setImportError(msg);
      setError(msg);
    } finally {
      setBusy(false);
    }
  }

  function toggleSelect(id: string) {
    setSelectedIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) {
        next.delete(id);
      } else {
        next.add(id);
      }
      return next;
    });
  }

  function toggleSelectAll(allIds: string[]) {
    setSelectedIds((prev) => {
      if (allIds.length > 0 && allIds.every((id) => prev.has(id))) {
        return new Set();
      }
      return new Set(allIds);
    });
  }

  async function handleBatchDelete(assetType: SemanticAssetKind, label: string) {
    const ids = Array.from(selectedIds);
    if (ids.length === 0) return;
    if (!window.confirm(`确定批量删除已选中的 ${ids.length} 条${label}吗？此操作不可撤销。`)) {
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const res = await api.batchDeleteSemanticAssets({ asset_type: assetType, ids });
      setSelectedIds(new Set());
      onToast(`已批量删除 ${res.deleted} 条${label}。`);
      await load();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "批量删除失败。");
    } finally {
      setBusy(false);
    }
  }

  function renderBatchToolbar(assetType: SemanticAssetKind, label: string, allIds: string[]) {
    if (allIds.length === 0) return null;
    const allSelected = allIds.every((id) => selectedIds.has(id));
    const count = allIds.filter((id) => selectedIds.has(id)).length;
    return (
      <div className="flex flex-wrap items-center gap-2 text-xs">
        <label className="inline-flex cursor-pointer items-center gap-1.5 rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2.5 py-1 text-[var(--text-secondary)]">
          <input
            type="checkbox"
            checked={allSelected}
            onChange={() => toggleSelectAll(allIds)}
          />
          <span>全选 ({count}/{allIds.length})</span>
        </label>
        {count > 0 ? (
          <button
            type="button"
            disabled={busy}
            onClick={() => void handleBatchDelete(assetType, label)}
            className="inline-flex items-center gap-1 rounded-lg border border-red-200 bg-[var(--danger-bg)] px-2.5 py-1 font-medium text-[var(--danger)] hover:bg-red-100 disabled:opacity-50"
          >
            <Trash2 className="h-3.5 w-3.5" />
            <span>批量删除 ({count})</span>
          </button>
        ) : null}
      </div>
    );
  }

  async function handleExportYaml() {
    setBusy(true);
    setError(null);
    try {
      const text = await api.exportSemanticBundleText({
        datasource_id: dsFilter || undefined,
        domain: domainFilter.trim() || undefined,
        format: "yaml",
      });
      const blob = new Blob([text], { type: "application/x-yaml;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `datapilot_semantic_${domainFilter.trim() || "all"}.yaml`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
      onToast("已导出语义资产 YAML 文件。");
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "导出失败。");
    } finally {
      setBusy(false);
    }
  }

  async function handleRebuildEmbeddings() {
    setBusy(true);
    setError(null);
    try {
      const res = await api.rebuildSemanticEmbeddings();
      onToast(
        `向量重建完成（${res.model_name}, ${res.dimensions}维）：新写入 ${res.indexed} 条，跳过 ${res.skipped} 条，总计 ${res.total} 条。`,
      );
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "重建向量索引失败。");
    } finally {
      setBusy(false);
    }
  }

  async function handleSaveTable(e: React.FormEvent<HTMLFormElement>) {
    e.preventDefault();
    if (!editingTable) return;
    setBusy(true);
    setError(null);
    try {
      await api.upsertSemanticTable(editingTable);
      onToast(`语义表「${editingTable.table_fqn}」已保存。`);
      setEditingTable(null);
      await load();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "保存语义表失败。");
    } finally {
      setBusy(false);
    }
  }

  async function handleCertifyTable(tableId: string) {
    try {
      await api.certifySemanticTable(tableId);
      onToast("表及其字段已晋升为已认证 (certified)。");
      await load();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "认证失败。");
    }
  }

  async function handleCertifyMetric(metricName: string) {
    try {
      await api.certifySemanticMetric(metricName);
      onToast(`指标「${metricName}」已晋升为已认证 (certified)。`);
      await load();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "指标认证失败。");
    }
  }

  async function handleCertifyTerm(term: SemanticTermItem) {
    try {
      await api.upsertSemanticTerm({ ...term, status: "certified" });
      onToast(`术语「${term.name}」已晋升为已认证 (certified)。`);
      await load();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "术语认证失败。");
    }
  }

  async function handleCertifyFewShot(shot: SemanticFewShotItem) {
    try {
      await api.upsertSemanticFewShot({ ...shot, status: "certified" });
      onToast("问答样例已晋升为已认证 (certified)。");
      await load();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "样例认证失败。");
    }
  }

  async function handleToggleRuleStatus(rule: SemanticRuleItem) {
    const nextStatus = rule.status === "active" ? "inactive" : "active";
    try {
      await api.upsertSemanticRule({ ...rule, status: nextStatus });
      onToast(`规则「${rule.rule_key}」已${nextStatus === "active" ? "启用" : "停用"}。`);
      await load();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "切换规则状态失败。");
    }
  }

  async function handleDeleteTable(tableId: string, fqn: string) {
    if (!window.confirm(`确认删除语义表「${fqn}」及其列与值锚点？`)) return;
    try {
      await api.deleteSemanticTable(tableId);
      onToast(`已删除「${fqn}」。`);
      await load();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "删除失败。");
    }
  }

  async function handleSaveMetric(e: React.FormEvent<HTMLFormElement>) {
    e.preventDefault();
    if (!editingMetric) return;
    setBusy(true);
    setError(null);
    try {
      await api.upsertSemanticMetric(editingMetric);
      onToast(`指标「${editingMetric.name}」已保存。`);
      setEditingMetric(null);
      await load();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "保存指标失败。");
    } finally {
      setBusy(false);
    }
  }

  async function handleSaveTerm(e: React.FormEvent<HTMLFormElement>) {
    e.preventDefault();
    if (!editingTerm) return;
    setBusy(true);
    setError(null);
    try {
      await api.upsertSemanticTerm(editingTerm);
      onToast(`术语「${editingTerm.name}」已保存。`);
      setEditingTerm(null);
      await load();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "保存术语失败。");
    } finally {
      setBusy(false);
    }
  }

  async function handleSaveRule(e: React.FormEvent<HTMLFormElement>) {
    e.preventDefault();
    if (!editingRule) return;
    setBusy(true);
    setError(null);
    try {
      await api.upsertSemanticRule(editingRule);
      onToast(`规则「${editingRule.rule_key}」已保存。`);
      setEditingRule(null);
      await load();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "保存规则失败。");
    } finally {
      setBusy(false);
    }
  }

  async function handleSaveShot(e: React.FormEvent<HTMLFormElement>) {
    e.preventDefault();
    if (!editingShot) return;
    setBusy(true);
    setError(null);
    try {
      await api.upsertSemanticFewShot(editingShot);
      onToast("问答 SQL 样例已保存。");
      setEditingShot(null);
      await load();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "保存样例失败。");
    } finally {
      setBusy(false);
    }
  }

  async function handleSaveAnchor(e: React.FormEvent<HTMLFormElement>) {
    e.preventDefault();
    if (!editingAnchor) return;
    setBusy(true);
    setError(null);
    try {
      await api.upsertValueAnchor(editingAnchor);
      onToast("高频值锚点已保存。");
      setEditingAnchor(null);
      await load();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "保存值锚点失败。");
    } finally {
      setBusy(false);
    }
  }

  const allTables = catalog?.tables ?? [];
  const tables =
    statusFilter === "all" ? allTables : allTables.filter((t) => t.status === statusFilter);
  const allMetrics = catalog?.metrics ?? [];
  const metrics =
    statusFilter === "all" ? allMetrics : allMetrics.filter((m) => m.status === statusFilter);
  const allTerms = catalog?.terms ?? [];
  const terms =
    statusFilter === "all" ? allTerms : allTerms.filter((t) => t.status === statusFilter);
  const rules = catalog?.rules ?? [];
  const allFewshots = catalog?.fewshots ?? [];
  const fewshots =
    statusFilter === "all" ? allFewshots : allFewshots.filter((s) => s.status === statusFilter);
  const anchors = catalog?.value_anchors ?? [];
  const anchorSelectedTable = editingAnchor
    ? allTables.find((t) => t.table_fqn === editingAnchor.table_fqn)
    : undefined;

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 className="text-base font-semibold text-[var(--text-primary)]">语义资产治理中心</h2>
          <p className="mt-0.5 text-xs text-[var(--text-muted)]">
            维护表与列、认证指标（多路由 routes[]）、术语、防错业务规则、问答样例与值锚点；支持单包 YAML 预检导入导出与一键重建向量。
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <select
            value={dsFilter}
            onChange={(e) => setDsFilter(e.target.value)}
            className="rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs"
          >
            <option value="">全部数据源</option>
            {datasources.map((d) => (
              <option key={d.id} value={d.id}>
                {d.name} ({d.dialect})
              </option>
            ))}
          </select>
          <select
            aria-label="语义状态筛选"
            value={statusFilter}
            onChange={(e) => setStatusFilter(e.target.value)}
            className="rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs"
          >
            <option value="all">全部状态</option>
            <option value="draft">草稿 (draft)</option>
            <option value="certified">已认证 (certified)</option>
            <option value="incompatible">冲突待复核 (incompatible)</option>
            <option value="deprecated">已废弃 (deprecated)</option>
          </select>
          <input
            value={domainFilter}
            onChange={(e) => setDomainFilter(e.target.value)}
            placeholder="按主题标签筛选（可选）"
            className="w-40 rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs"
          />
          <button
            type="button"
            onClick={() => {
              setImportPreview(null);
              setImportOpen(true);
            }}
            className="inline-flex items-center gap-1 rounded-xl bg-[var(--accent-primary)] px-3 py-1.5 text-xs font-medium text-white hover:bg-[var(--accent-hover)]"
          >
            <Upload className="h-3.5 w-3.5" />
            <span>导入 YAML</span>
          </button>
          <button
            type="button"
            disabled={busy}
            onClick={() => void handleExportYaml()}
            className="inline-flex items-center gap-1 rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3 py-1.5 text-xs font-medium text-[var(--text-secondary)] hover:bg-[var(--bg-subtle)]"
          >
            <Download className="h-3.5 w-3.5" />
            <span>导出 YAML</span>
          </button>
          <button
            type="button"
            disabled={busy}
            onClick={() => void handleRebuildEmbeddings()}
            className="inline-flex items-center gap-1 rounded-xl border border-teal-200 bg-[var(--accent-soft)] px-3 py-1.5 text-xs font-medium text-[var(--accent-primary)] hover:bg-teal-100"
          >
            {busy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Sparkles className="h-3.5 w-3.5" />}
            <span>重建向量</span>
          </button>
          <button
            type="button"
            onClick={() => void load()}
            className="rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] p-1.5 text-[var(--text-secondary)]"
            aria-label="刷新语义资产"
          >
            <RefreshCw className="h-3.5 w-3.5" />
          </button>
        </div>
      </div>

      {error ? (
        <div
          role="alert"
          className="flex items-start gap-2 rounded-xl border border-red-200 bg-[var(--danger-bg)] px-3.5 py-2.5 text-xs text-red-800"
        >
          <AlertCircle className="mt-0.5 h-4 w-4 shrink-0 text-[var(--danger)]" />
          <span>{error}</span>
        </div>
      ) : null}

      {/* 6 Sub-tabs */}
      <div className="flex flex-wrap items-center gap-1.5 border-b border-[var(--border-hairline)] pb-2">
        {(
          [
            ["tables", `表与列 (${tables.length})`, Table2],
            ["metrics", `认证指标 (${metrics.length})`, Scale],
            ["terms", `业务术语 (${terms.length})`, BookOpen],
            ["rules", `业务规则 (${rules.length})`, ShieldAlert],
            ["fewshots", `问答样例 (${fewshots.length})`, FileCode2],
            ["anchors", `值锚点 (${anchors.length})`, Tag],
          ] as const
        ).map(([key, label, Icon]) => (
          <button
            key={key}
            type="button"
            onClick={() => {
              setSubTab(key);
              setSelectedIds(new Set());
            }}
            className={`inline-flex items-center gap-1.5 rounded-xl px-3 py-1.5 text-xs font-medium ${
              subTab === key
                ? "bg-[var(--accent-primary)] text-white"
                : "border border-[var(--border-hairline)] bg-[var(--bg-surface)] text-[var(--text-secondary)] hover:bg-[var(--bg-subtle)]"
            }`}
          >
            <Icon className="h-3.5 w-3.5" />
            <span>{label}</span>
          </button>
        ))}
      </div>

      {loading ? (
        <div className="flex items-center justify-center py-12 text-xs text-[var(--text-muted)]">
          <Loader2 className="mr-2 h-4 w-4 animate-spin text-[var(--accent-primary)]" />
          <span>正在加载语义资产...</span>
        </div>
      ) : null}

      {/* Tab 1: Tables & Columns */}
      {!loading && subTab === "tables" ? (
        <div className="space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            {renderBatchToolbar(
              "tables",
              "语义表",
              tables.map((t) => t.id).filter((id): id is string => Boolean(id)),
            )}
            <button
              type="button"
              onClick={() => {
                setTablePartitionEnabled(false);
                setEditingTable({
                  datasource_id: datasources[0]?.id ?? "default",
                  dialect: datasources[0]?.dialect ?? "doris",
                  table_fqn: "",
                  display_name: "",
                  description: "",
                  synonyms: [],
                  table_role: "fact",
                  primary_key: [],
                  partition_column: null,
                  partition_format: "date",
                  max_partition_span_days: null,
                  status: "draft",
                  metadata_json: {},
                  columns: [],
                });
              }}
              className="inline-flex items-center gap-1 rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3 py-1.5 text-xs font-medium"
            >
              <Plus className="h-3.5 w-3.5" />
              <span>新增语义表</span>
            </button>
          </div>

          {tables.length === 0 ? (
            <div className="dp-card rounded-2xl p-8 text-center text-xs text-[var(--text-muted)]">
              暂无语义表。请先到「数据源管理」点「一键扫描建草稿」，或点击右上角「导入 YAML」直接导入 `tianji_bi` 语义包。
            </div>
          ) : (
            <div className="space-y-2.5">
              {tables.map((t) => {
                const domainTag = String(t.metadata_json?.domain ?? "");
                const forbiddenCount = t.columns.filter((c) => c.is_forbidden).length;
                const piiCount = t.columns.filter((c) => c.is_pii).length;
                return (
                  <div key={t.id ?? t.table_fqn} className="dp-card rounded-2xl p-4 text-xs">
                    <div className="flex flex-wrap items-start justify-between gap-2">
                      <div>
                        <div className="flex flex-wrap items-center gap-2">
                          {t.id ? (
                            <input
                              type="checkbox"
                              aria-label={`选择表 ${t.table_fqn}`}
                              checked={selectedIds.has(t.id)}
                              onChange={() => toggleSelect(t.id!)}
                            />
                          ) : null}
                          <span className="font-mono text-sm font-semibold text-[var(--text-primary)]">
                            {t.table_fqn}
                          </span>
                          <span className="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[10px] uppercase">
                            {t.dialect}
                          </span>
                          <span
                            className={`rounded px-1.5 py-0.5 text-[10px] font-medium ${SEMANTIC_STATUS_META[t.status].cls}`}
                          >
                            {SEMANTIC_STATUS_META[t.status].label}
                          </span>
                          {domainTag ? (
                            <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[10px] text-slate-600">
                              主题:{domainTag}
                            </span>
                          ) : null}
                        </div>
                        <div className="mt-1 text-[var(--text-secondary)]">
                          {t.display_name ? `${t.display_name} — ` : ""}
                          {t.description || "暂无业务说明"}
                        </div>
                        <div className="mt-1 text-[11px] text-[var(--text-muted)] tabular-nums">
                          {t.columns.length} 列 · 分区列：{t.partition_column || "无"} · 禁查列：
                          {forbiddenCount} · PII 列：{piiCount}
                        </div>
                      </div>

                      <div className="flex items-center gap-2">
                        {t.id && t.status !== "certified" ? (
                          <button
                            type="button"
                            onClick={() => void handleCertifyTable(t.id!)}
                            className="inline-flex items-center gap-1 rounded-lg border border-teal-200 bg-[var(--accent-soft)] px-2.5 py-1 text-[11px] font-medium text-[var(--accent-primary)]"
                          >
                            <CheckCircle2 className="h-3.5 w-3.5" />
                            <span>{t.status === "incompatible" ? "重新认证" : "认证"}</span>
                          </button>
                        ) : null}
                        <button
                          type="button"
                          onClick={() => {
                            const cloned = structuredClone(t);
                            setTablePartitionEnabled(Boolean(cloned.partition_column));
                            setEditingTable(cloned);
                          }}
                          className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-hairline)] px-2.5 py-1 text-[11px]"
                        >
                          <Edit3 className="h-3.5 w-3.5" />
                          <span>编辑表与列</span>
                        </button>
                        {t.id ? (
                          <button
                            type="button"
                            onClick={() => void handleDeleteTable(t.id!, t.table_fqn)}
                            className="text-[var(--danger)]"
                          >
                            <Trash2 className="h-3.5 w-3.5" />
                          </button>
                        ) : null}
                      </div>
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </div>
      ) : null}

      {/* Tab 2: Metrics */}
      {!loading && subTab === "metrics" ? (
        <div className="space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            {renderBatchToolbar(
              "metrics",
              "认证指标",
              metrics.map((m) => m.id).filter((id): id is string => Boolean(id)),
            )}
            <button
              type="button"
              onClick={() =>
                setEditingMetric({
                  name: "",
                  display_name: "",
                  description: "",
                  synonyms: [],
                  expression: "",
                  additivity: "additive",
                  unit: null,
                  routes: [],
                  domain: domainFilter.trim() || null,
                  status: "certified",
                })
              }
              className="inline-flex items-center gap-1 rounded-xl bg-[var(--accent-primary)] px-3 py-1.5 text-xs font-medium text-white"
            >
              <Plus className="h-3.5 w-3.5" />
              <span>新增指标</span>
            </button>
          </div>
          <div className="grid grid-cols-1 gap-3 lg:grid-cols-2">
            {metrics.map((m) => (
              <div key={m.id ?? m.name} className="dp-card rounded-2xl p-4 text-xs">
                <div className="flex items-start justify-between gap-2">
                  <div>
                    <div className="flex items-center gap-2">
                      {m.id ? (
                        <input
                          type="checkbox"
                          aria-label={`选择指标 ${m.name}`}
                          checked={selectedIds.has(m.id)}
                          onChange={() => toggleSelect(m.id!)}
                        />
                      ) : null}
                      <span className="font-semibold text-[var(--text-primary)]">
                        {m.display_name || m.name}
                      </span>
                      <span className="font-mono text-[11px] text-[var(--text-muted)]">
                        {m.name}
                      </span>
                      <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[10px]">
                        {m.additivity}
                      </span>
                      <span
                        className={`rounded px-1.5 py-0.5 text-[10px] font-medium ${SEMANTIC_STATUS_META[m.status].cls}`}
                      >
                        {SEMANTIC_STATUS_META[m.status].label}
                      </span>
                    </div>
                    <div className="mt-1 font-mono text-[11px] text-[var(--accent-primary)]">
                      {m.expression}
                    </div>
                    <div className="mt-1 text-[11px] text-[var(--text-muted)]">
                      路由数：{m.routes.length} · 主题：{m.domain || "通用"}
                    </div>
                  </div>
                  <div className="flex shrink-0 items-center gap-2">
                    {m.status !== "certified" ? (
                      <button
                        type="button"
                        onClick={() => void handleCertifyMetric(m.name)}
                        className="inline-flex items-center gap-1 whitespace-nowrap rounded-lg border border-teal-200 bg-[var(--accent-soft)] px-2 py-1 text-[11px] font-medium text-[var(--accent-primary)]"
                      >
                        <CheckCircle2 className="h-3.5 w-3.5" />
                        <span>{m.status === "incompatible" ? "重新认证" : "认证"}</span>
                      </button>
                    ) : null}
                    <button
                      type="button"
                      onClick={() => setEditingMetric(structuredClone(m))}
                      className="whitespace-nowrap text-[var(--accent-primary)] hover:underline"
                    >
                      编辑
                    </button>
                    {m.id ? (
                      <button
                        type="button"
                        onClick={async () => {
                          await api.deleteSemanticMetric(m.id!);
                          onToast("指标已删除。");
                          await load();
                        }}
                        className="text-[var(--danger)]"
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </button>
                    ) : null}
                  </div>
                </div>
              </div>
            ))}
          </div>
        </div>
      ) : null}

      {/* Tab 3: Terms */}
      {!loading && subTab === "terms" ? (
        <div className="space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            {renderBatchToolbar(
              "terms",
              "业务术语",
              terms.map((t) => t.id).filter((id): id is string => Boolean(id)),
            )}
            <button
              type="button"
              onClick={() =>
                setEditingTerm({
                  name: "",
                  display_name: "",
                  description: "",
                  synonyms: [],
                  related_tables: [],
                  related_columns: [],
                  domain: domainFilter.trim() || null,
                  status: "certified",
                })
              }
              className="inline-flex items-center gap-1 rounded-xl bg-[var(--accent-primary)] px-3 py-1.5 text-xs font-medium text-white"
            >
              <Plus className="h-3.5 w-3.5" />
              <span>新增术语</span>
            </button>
          </div>
          <div className="grid grid-cols-1 gap-3 lg:grid-cols-2">
            {terms.map((t) => (
              <div key={t.id ?? t.name} className="dp-card rounded-2xl p-4 text-xs">
                <div className="flex items-start justify-between">
                  <div>
                    <div className="flex flex-wrap items-center gap-2 font-semibold text-[var(--text-primary)]">
                      {t.id ? (
                        <input
                          type="checkbox"
                          aria-label={`选择术语 ${t.name}`}
                          checked={selectedIds.has(t.id)}
                          onChange={() => toggleSelect(t.id!)}
                        />
                      ) : null}
                      <span>
                        {t.display_name || t.name} ({t.name})
                      </span>
                      <span
                        className={`rounded px-1.5 py-0.5 text-[10px] font-medium ${SEMANTIC_STATUS_META[t.status].cls}`}
                      >
                        {SEMANTIC_STATUS_META[t.status].label}
                      </span>
                    </div>
                    <p className="mt-1 text-[var(--text-secondary)]">{t.description}</p>
                    <div className="mt-1 text-[11px] text-[var(--text-muted)]">
                      同义词：{t.synonyms.join(", ") || "—"}
                    </div>
                  </div>
                  <div className="flex shrink-0 items-center gap-2">
                    {t.status !== "certified" ? (
                      <button
                        type="button"
                        onClick={() => void handleCertifyTerm(t)}
                        className="inline-flex items-center gap-1 whitespace-nowrap rounded-lg border border-teal-200 bg-[var(--accent-soft)] px-2 py-1 text-[11px] font-medium text-[var(--accent-primary)]"
                      >
                        <CheckCircle2 className="h-3.5 w-3.5" />
                        <span>{t.status === "incompatible" ? "重新认证" : "认证"}</span>
                      </button>
                    ) : null}
                    <button
                      type="button"
                      onClick={() => setEditingTerm(structuredClone(t))}
                      className="whitespace-nowrap text-[var(--accent-primary)] hover:underline"
                    >
                      编辑
                    </button>
                    {t.id ? (
                      <button
                        type="button"
                        onClick={async () => {
                          await api.deleteSemanticTerm(t.id!);
                          onToast("术语已删除。");
                          await load();
                        }}
                        className="text-[var(--danger)]"
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </button>
                    ) : null}
                  </div>
                </div>
              </div>
            ))}
          </div>
        </div>
      ) : null}

      {/* Tab 4: Rules */}
      {!loading && subTab === "rules" ? (
        <div className="space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            {renderBatchToolbar(
              "rules",
              "业务规则",
              rules.map((r) => r.id).filter((id): id is string => Boolean(id)),
            )}
            <button
              type="button"
              onClick={() =>
                setEditingRule({
                  rule_key: "",
                  name: "",
                  description: "",
                  rule_type: "general",
                  rule_body: "",
                  applies_to_tables: [],
                  applies_to_metrics: [],
                  severity: "error",
                  status: "active",
                })
              }
              className="inline-flex items-center gap-1 rounded-xl bg-[var(--accent-primary)] px-3 py-1.5 text-xs font-medium text-white"
            >
              <Plus className="h-3.5 w-3.5" />
              <span>新增业务规则</span>
            </button>
          </div>
          <div className="space-y-2.5">
            {rules.map((r) => (
              <div key={r.id ?? r.rule_key} className="dp-card rounded-2xl p-4 text-xs">
                <div className="flex items-start justify-between gap-2">
                  <div>
                    <div className="flex items-center gap-2">
                      {r.id ? (
                        <input
                          type="checkbox"
                          aria-label={`选择规则 ${r.rule_key}`}
                          checked={selectedIds.has(r.id)}
                          onChange={() => toggleSelect(r.id!)}
                        />
                      ) : null}
                      <span className="font-semibold text-[var(--text-primary)]">{r.name}</span>
                      <span className="font-mono text-[11px] text-[var(--text-muted)]">
                        {r.rule_key}
                      </span>
                      <span
                        className={`rounded px-1.5 py-0.5 text-[10px] font-medium ${
                          r.severity === "error"
                            ? "bg-red-50 text-[var(--danger)]"
                            : "bg-amber-50 text-amber-800"
                        }`}
                      >
                        {r.severity}
                      </span>
                      <span
                        className={`rounded px-1.5 py-0.5 text-[10px] font-medium ${ACTIVE_STATUS_META[r.status].cls}`}
                      >
                        {ACTIVE_STATUS_META[r.status].label}
                      </span>
                    </div>
                    <p className="mt-1 whitespace-pre-wrap text-[var(--text-secondary)]">
                      {r.rule_body}
                    </p>
                    <div className="mt-1 font-mono text-[11px] text-[var(--text-muted)]">
                      适用表：{r.applies_to_tables.join(", ") || "全局"}
                    </div>
                  </div>
                  <div className="flex shrink-0 items-center gap-2">
                    <button
                      type="button"
                      onClick={() => void handleToggleRuleStatus(r)}
                      className="whitespace-nowrap rounded-lg border border-[var(--border-hairline)] px-2 py-1 text-[11px] text-[var(--text-secondary)] hover:bg-[var(--bg-subtle)]"
                    >
                      {r.status === "active" ? "停用" : "启用"}
                    </button>
                    <button
                      type="button"
                      onClick={() => setEditingRule(structuredClone(r))}
                      className="whitespace-nowrap text-[var(--accent-primary)] hover:underline"
                    >
                      编辑
                    </button>
                    {r.id ? (
                      <button
                        type="button"
                        onClick={async () => {
                          await api.deleteSemanticRule(r.id!);
                          onToast("规则已删除。");
                          await load();
                        }}
                        className="text-[var(--danger)]"
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </button>
                    ) : null}
                  </div>
                </div>
              </div>
            ))}
          </div>
        </div>
      ) : null}

      {/* Tab 5: Few-shots */}
      {!loading && subTab === "fewshots" ? (
        <div className="space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            {renderBatchToolbar(
              "fewshots",
              "问答样例",
              fewshots.map((s) => s.id).filter((id): id is string => Boolean(id)),
            )}
            <button
              type="button"
              onClick={() =>
                setEditingShot({
                  question: "",
                  sql: "",
                  dialect: "doris",
                  referenced_tables: [],
                  referenced_metrics: [],
                  notes: "",
                  status: "certified",
                })
              }
              className="inline-flex items-center gap-1 rounded-xl bg-[var(--accent-primary)] px-3 py-1.5 text-xs font-medium text-white"
            >
              <Plus className="h-3.5 w-3.5" />
              <span>新增问答样例</span>
            </button>
          </div>
          <div className="space-y-2.5">
            {fewshots.map((s) => (
              <div key={s.id ?? s.question} className="dp-card rounded-2xl p-4 text-xs">
                <div className="flex items-start justify-between gap-2">
                  <div className="min-w-0 flex-1">
                    <div className="flex flex-wrap items-center gap-2 font-semibold text-[var(--text-primary)]">
                      {s.id ? (
                        <input
                          type="checkbox"
                          aria-label={`选择样例 ${s.question}`}
                          checked={selectedIds.has(s.id)}
                          onChange={() => toggleSelect(s.id!)}
                        />
                      ) : null}
                      <span>
                        [{s.dialect}] {s.question}
                      </span>
                      <span
                        className={`rounded px-1.5 py-0.5 text-[10px] font-medium ${SEMANTIC_STATUS_META[s.status].cls}`}
                      >
                        {SEMANTIC_STATUS_META[s.status].label}
                      </span>
                    </div>
                    <pre className="mt-2 overflow-x-auto whitespace-pre-wrap rounded-xl bg-slate-900 p-2.5 font-mono text-[11px] text-slate-100">
                      {s.sql}
                    </pre>
                  </div>
                  <div className="flex shrink-0 items-center gap-2">
                    {s.status !== "certified" ? (
                      <button
                        type="button"
                        onClick={() => void handleCertifyFewShot(s)}
                        className="inline-flex items-center gap-1 whitespace-nowrap rounded-lg border border-teal-200 bg-[var(--accent-soft)] px-2 py-1 text-[11px] font-medium text-[var(--accent-primary)]"
                      >
                        <CheckCircle2 className="h-3.5 w-3.5" />
                        <span>{s.status === "incompatible" ? "重新认证" : "认证"}</span>
                      </button>
                    ) : null}
                    <button
                      type="button"
                      onClick={() => setEditingShot(structuredClone(s))}
                      className="whitespace-nowrap text-[var(--accent-primary)] hover:underline"
                    >
                      编辑
                    </button>
                    {s.id ? (
                      <button
                        type="button"
                        onClick={async () => {
                          await api.deleteSemanticFewShot(s.id!);
                          onToast("样例已删除。");
                          await load();
                        }}
                        className="text-[var(--danger)]"
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </button>
                    ) : null}
                  </div>
                </div>
              </div>
            ))}
          </div>
        </div>
      ) : null}

      {/* Tab 6: Value Anchors */}
      {!loading && subTab === "anchors" ? (
        <div className="space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-teal-200/70 bg-[var(--accent-soft)]/50 px-3.5 py-2.5 text-xs text-teal-950">
            <span>
              <strong>值锚点说明：</strong>把业务大白话映射成库里的真实编码（例如提问「美国」↔ 库中{" "}
              <code className="rounded bg-white/80 px-1 font-mono">country_code = &apos;US&apos;</code>
              ，或「视频素材」↔{" "}
              <code className="rounded bg-white/80 px-1 font-mono">asset_type = 2</code>
              ），防止 AI 拼错条件查出空结果。
            </span>
            <button
              type="button"
              onClick={() =>
                setEditingAnchor({
                  table_fqn: allTables[0]?.table_fqn ?? "",
                  column_name: "",
                  raw_value: "",
                  display_label: "",
                  frequency: 100,
                })
              }
              className="inline-flex shrink-0 items-center gap-1 rounded-xl bg-[var(--accent-primary)] px-3 py-1.5 text-xs font-medium text-white"
            >
              <Plus className="h-3.5 w-3.5" />
              <span>新增值锚点</span>
            </button>
          </div>
          <div className="flex flex-wrap items-center justify-between gap-2">
            {renderBatchToolbar(
              "value_anchors",
              "值锚点",
              anchors
                .slice(0, 100)
                .map((a) => a.id)
                .filter((id): id is string => Boolean(id)),
            )}
          </div>
          <div className="dp-card overflow-hidden rounded-2xl">
            <table className="w-full text-left text-xs">
              <thead className="border-b border-[var(--border-hairline)] bg-[var(--bg-canvas)] text-[11px] text-[var(--text-muted)]">
                <tr>
                  <th className="w-8 px-4 py-2">选</th>
                  <th className="px-4 py-2">表名</th>
                  <th className="px-4 py-2">列名</th>
                  <th className="px-4 py-2">库中值</th>
                  <th className="px-4 py-2">中文别名</th>
                  <th className="px-4 py-2">操作</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[var(--border-hairline)]">
                {anchors.slice(0, 100).map((a) => (
                  <tr key={a.id ?? `${a.table_fqn}.${a.column_name}.${a.raw_value}`}>
                    <td className="px-4 py-2">
                      {a.id ? (
                        <input
                          type="checkbox"
                          aria-label={`选择值锚点 ${a.raw_value}`}
                          checked={selectedIds.has(a.id)}
                          onChange={() => toggleSelect(a.id!)}
                        />
                      ) : null}
                    </td>
                    <td className="px-4 py-2 font-mono text-[11px]">{a.table_fqn}</td>
                    <td className="px-4 py-2 font-mono text-[11px]">{a.column_name}</td>
                    <td className="px-4 py-2 font-mono font-semibold">{a.raw_value}</td>
                    <td className="px-4 py-2">{a.display_label || "—"}</td>
                    <td className="px-4 py-2">
                      {a.id ? (
                        <button
                          type="button"
                          onClick={async () => {
                            await api.deleteValueAnchor(a.id!);
                            onToast("值锚点已删除。");
                            await load();
                          }}
                          className="text-[var(--danger)] hover:underline"
                        >
                          删除
                        </button>
                      ) : null}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      ) : null}

      {/* YAML / JSON Import Modal */}
      {importOpen ? (
        <div
          role="dialog"
          aria-modal="true"
          aria-label="导入 YAML / JSON 语义包"
          className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/35 p-4"
          onClick={() => setImportOpen(false)}
        >
          <div
            onClick={(e) => e.stopPropagation()}
            className="dp-popover max-h-[88vh] w-full max-w-2xl space-y-3 overflow-y-auto rounded-2xl p-5 text-xs"
          >
            <div className="flex items-center justify-between border-b border-[var(--border-hairline)] pb-2">
              <h3 className="text-sm font-semibold">导入语义资产包（YAML / JSON）</h3>
              <button type="button" onClick={() => setImportOpen(false)}>
                <X className="h-4 w-4" />
              </button>
            </div>
            <div className="flex flex-wrap items-center justify-between gap-2">
              <label className="inline-flex cursor-pointer items-center gap-1.5 rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-canvas)] px-3 py-1.5 font-medium hover:bg-[var(--bg-subtle)]">
                <Upload className="h-3.5 w-3.5 text-[var(--accent-primary)]" />
                <span>选择本地 .yaml / .json 文件</span>
                <input
                  type="file"
                  accept=".yaml,.yml,.json"
                  onChange={(e) => void handleFileUpload(e)}
                  className="hidden"
                />
              </label>
              <label className="flex items-center gap-1.5">
                <input
                  type="checkbox"
                  checked={importAutoEmbed}
                  onChange={(e) => setImportAutoEmbed(e.target.checked)}
                />
                <span>导入成功后自动触发向量重建</span>
              </label>
            </div>

            <textarea
              rows={12}
              value={importText}
              onChange={(e) => {
                setImportText(e.target.value);
                setImportPreview(null);
                setImportError(null);
              }}
              placeholder="在此粘贴 YAML / JSON 语义资产包，或点击上方按钮上传文件..."
              className="w-full rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-canvas)] p-3 font-mono text-[11px]"
            />

            {importError ? (
              <div
                role="alert"
                className="flex items-start gap-2 rounded-xl border border-red-200 bg-[var(--danger-bg)] px-3 py-2.5 text-red-800"
              >
                <AlertCircle className="mt-0.5 h-4 w-4 shrink-0 text-[var(--danger)]" />
                <span>{importError}</span>
              </div>
            ) : null}

            {importPreview ? (
              <div
                className={`rounded-xl border p-3 ${
                  importPreview.warnings.length > 0
                    ? "border-amber-200 bg-amber-50 text-amber-950"
                    : "border-teal-200 bg-[var(--accent-soft)] text-teal-950"
                }`}
              >
                <div className="font-semibold">
                  {importPreview.dry_run
                    ? "预检通过（尚未落库）"
                    : importPreview.warnings.length > 0
                      ? "导入已完成（有告警）"
                      : "导入已完成"}
                </div>
                <div className="mt-1 tabular-nums">
                  表：{importPreview.counts.tables ?? 0} · 列：{importPreview.counts.columns ?? 0} ·
                  指标：{importPreview.counts.metrics ?? 0} · 术语：
                  {importPreview.counts.terms ?? 0} · 规则：{importPreview.counts.rules ?? 0} ·
                  样例：{importPreview.counts.fewshots ?? 0} · 值锚点：
                  {importPreview.counts.value_anchors ?? 0}
                </div>
                {importPreview.warnings.length > 0 ? (
                  <ul className="mt-1.5 list-disc pl-4 text-amber-800">
                    {importPreview.warnings.map((w, i) => (
                      <li key={i}>{w}</li>
                    ))}
                  </ul>
                ) : null}
              </div>
            ) : null}

            <div className="flex justify-end gap-2 pt-2">
              <button
                type="button"
                onClick={() => setImportOpen(false)}
                className="rounded-xl border border-[var(--border-hairline)] px-3 py-1.5"
              >
                关闭
              </button>
              <button
                type="button"
                disabled={busy}
                onClick={() => void handleRunImport(true)}
                className="inline-flex items-center gap-1 rounded-xl border border-[var(--border-strong)] bg-white px-3.5 py-1.5 font-medium disabled:opacity-60"
              >
                {busy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : null}
                <span>预检 (Dry-Run)</span>
              </button>
              <button
                type="button"
                disabled={busy}
                onClick={() => void handleRunImport(false)}
                className="inline-flex items-center gap-1 rounded-xl bg-[var(--accent-primary)] px-4 py-1.5 font-medium text-white disabled:opacity-60"
              >
                {busy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : null}
                <span>{busy ? "导入中..." : "确认幂等导入"}</span>
              </button>
            </div>
          </div>
        </div>
      ) : null}

      {/* Table & Columns Modal */}
      {editingTable ? (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/35 p-4"
          onClick={() => setEditingTable(null)}
        >
          <form
            onSubmit={handleSaveTable}
            onClick={(e) => e.stopPropagation()}
            className="dp-popover max-h-[90vh] w-full max-w-4xl space-y-3 overflow-y-auto rounded-2xl p-5 text-xs"
          >
            <div className="flex items-center justify-between border-b border-[var(--border-hairline)] pb-2">
              <h3 className="text-sm font-semibold">
                编辑语义表与列：{editingTable.table_fqn || "新建表"}
              </h3>
              <button type="button" onClick={() => setEditingTable(null)}>
                <X className="h-4 w-4" />
              </button>
            </div>
            <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-3">
              <input
                required
                value={editingTable.table_fqn}
                onChange={(e) => setEditingTable({ ...editingTable, table_fqn: e.target.value })}
                placeholder="表全名 (db.table)"
                className="rounded-xl border border-[var(--border-hairline)] px-2.5 py-1.5 font-mono"
              />
              <input
                value={editingTable.display_name}
                onChange={(e) => setEditingTable({ ...editingTable, display_name: e.target.value })}
                placeholder="中文显示名"
                className="rounded-xl border border-[var(--border-hairline)] px-2.5 py-1.5"
              />
              <input
                value={String(editingTable.metadata_json?.domain ?? "")}
                onChange={(e) =>
                  setEditingTable({
                    ...editingTable,
                    metadata_json: {
                      ...editingTable.metadata_json,
                      domain: e.target.value.trim(),
                    },
                  })
                }
                placeholder="主题标签（可选，如 realtime）"
                className="rounded-xl border border-[var(--border-hairline)] px-2.5 py-1.5"
              />
            </div>
            <textarea
              rows={2}
              value={editingTable.description}
              onChange={(e) => setEditingTable({ ...editingTable, description: e.target.value })}
              placeholder="大白话业务说明与口径提示"
              className="w-full rounded-xl border border-[var(--border-hairline)] p-2.5"
            />
            <div className="space-y-3 rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-canvas)] p-3">
              <div>
                <FieldHint
                  label="表角色分类"
                  hint="事实表：按天/事件持续增长的流水与指标表（如消耗、订单）；维表：相对稳定的字典/属性表（如国家、项目）。护栏会禁止两张事实表直接关联以防数据翻倍。"
                />
                <select
                  value={editingTable.table_role}
                  onChange={(e) => {
                    const role = e.target.value as "fact" | "dimension";
                    if (role === "dimension" && !editingTable.partition_column) {
                      setTablePartitionEnabled(false);
                    }
                    setEditingTable({
                      ...editingTable,
                      table_role: role,
                      ...(role === "dimension" && !editingTable.partition_column
                        ? { partition_column: null, max_partition_span_days: null }
                        : {}),
                    });
                  }}
                  className="mt-1 w-full rounded-xl border border-[var(--border-hairline)] bg-white px-2.5 py-1.5 sm:w-56"
                >
                  <option value="fact">事实表 (fact)</option>
                  <option value="dimension">维表 (dimension)</option>
                </select>
              </div>

              <div className="border-t border-[var(--border-hairline)] pt-2.5">
                <label className="flex cursor-pointer items-center gap-2 text-xs font-medium text-[var(--text-primary)]">
                  <input
                    type="checkbox"
                    checked={tablePartitionEnabled}
                    onChange={(e) => {
                      const on = e.target.checked;
                      setTablePartitionEnabled(on);
                      if (!on) {
                        setEditingTable({
                          ...editingTable,
                          partition_column: null,
                          max_partition_span_days: null,
                        });
                      }
                    }}
                  />
                  <span>开启大表时间/分区范围保护（可选）</span>
                </label>
                <p className="mt-0.5 pl-5 text-[10px] text-[var(--text-muted)]">
                  维表和小表无需开启。开启后，护栏会要求 SQL 带上该日期列的过滤条件（兼容 Doris 分区大表与 MySQL 带日期索引的大表）。
                </p>

                {tablePartitionEnabled ? (
                  <div className="mt-2.5 grid grid-cols-1 gap-2.5 pl-5 sm:grid-cols-3">
                    <div>
                      <FieldHint label="时间/分区列" hint="从当前表字段选择" />
                      <ColumnSingleSelect
                        columns={editingTable.columns}
                        value={editingTable.partition_column ?? ""}
                        onChange={(col) =>
                          setEditingTable({
                            ...editingTable,
                            partition_column: col || null,
                          })
                        }
                        className="mt-1"
                      />
                    </div>
                    <div>
                      <FieldHint label="日期格式" />
                      <select
                        value={editingTable.partition_format}
                        onChange={(e) =>
                          setEditingTable({
                            ...editingTable,
                            partition_format: e.target.value as "date" | "int_yyyymmdd",
                          })
                        }
                        className="mt-1 w-full rounded-xl border border-[var(--border-hairline)] bg-white px-2 py-1.5"
                      >
                        <option value="date">日期 (YYYY-MM-DD)</option>
                        <option value="int_yyyymmdd">整数 (YYYYMMDD)</option>
                      </select>
                    </div>
                    <div>
                      <FieldHint label="最大查询跨度（天）" optional hint="留空则不限制天数" />
                      <input
                        type="number"
                        min={1}
                        value={editingTable.max_partition_span_days ?? ""}
                        onChange={(e) =>
                          setEditingTable({
                            ...editingTable,
                            max_partition_span_days: e.target.value
                              ? Number(e.target.value)
                              : null,
                          })
                        }
                        placeholder="留空不限（建议大表填 90）"
                        className="mt-1 w-full rounded-xl border border-[var(--border-hairline)] bg-white px-2.5 py-1.5 font-mono"
                      />
                    </div>
                  </div>
                ) : null}
              </div>
            </div>

            <div className="space-y-1.5">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div>
                  <span className="font-semibold">字段列表 ({editingTable.columns.length})</span>
                  <p className="text-[10px] text-[var(--text-muted)]">
                    可加性说明：<strong>维度</strong>（分组标签不求和） · <strong>可加</strong>（跨天跨国家直接 SUM） ·{" "}
                    <strong>半可加</strong>（同日可加、跨天禁 SUM，如活跃人数/余额） · <strong>不可加</strong>（CTR/ROAS 等比率禁 SUM/AVG）。
                  </p>
                </div>
                <button
                  type="button"
                  onClick={() =>
                    setEditingTable({
                      ...editingTable,
                      columns: [
                        ...editingTable.columns,
                        {
                          column_name: "",
                          data_type: "varchar(255)",
                          logical_type: "dimension",
                          description: "",
                          synonyms: [],
                          additivity: "none",
                          is_nullable: true,
                          is_primary_key: false,
                          is_partition_key: false,
                          is_time_column: false,
                          is_pii: false,
                          is_forbidden: false,
                          status: "draft",
                        },
                      ],
                    })
                  }
                  className="text-[var(--accent-primary)] hover:underline"
                >
                  + 新增字段
                </button>
              </div>
              <div className="max-h-72 space-y-1.5 overflow-y-auto pr-1">
                {editingTable.columns.map((c, idx) => (
                  <div
                    key={idx}
                    className="grid grid-cols-12 items-center gap-1.5 rounded-lg border border-[var(--border-hairline)] p-2"
                  >
                    <input
                      value={c.column_name}
                      onChange={(e) =>
                        setEditingTable({
                          ...editingTable,
                          columns: editingTable.columns.map((row, i) =>
                            i === idx ? { ...row, column_name: e.target.value } : row,
                          ),
                        })
                      }
                      placeholder="列名"
                      className="col-span-2 rounded border border-[var(--border-hairline)] px-1.5 py-1 font-mono"
                    />
                    <input
                      value={c.description}
                      onChange={(e) =>
                        setEditingTable({
                          ...editingTable,
                          columns: editingTable.columns.map((row, i) =>
                            i === idx ? { ...row, description: e.target.value } : row,
                          ),
                        })
                      }
                      placeholder="中文说明"
                      className="col-span-4 rounded border border-[var(--border-hairline)] px-1.5 py-1"
                    />
                    <select
                      value={c.additivity}
                      onChange={(e) =>
                        setEditingTable({
                          ...editingTable,
                          columns: editingTable.columns.map((row, i) =>
                            i === idx
                              ? { ...row, additivity: e.target.value as Additivity }
                              : row,
                          ),
                        })
                      }
                      className="col-span-2 rounded border border-[var(--border-hairline)] px-1 py-1"
                    >
                      <option value="none">维度(none)</option>
                      <option value="additive">可加</option>
                      <option value="semi_additive">半可加</option>
                      <option value="non_additive">不可加</option>
                    </select>
                    <label className="col-span-1 flex items-center gap-1 text-[10px]">
                      <input
                        type="checkbox"
                        checked={c.is_pii}
                        onChange={(e) =>
                          setEditingTable({
                            ...editingTable,
                            columns: editingTable.columns.map((row, i) =>
                              i === idx ? { ...row, is_pii: e.target.checked } : row,
                            ),
                          })
                        }
                      />
                      <span>PII</span>
                    </label>
                    <label className="col-span-2 flex items-center gap-1 text-[10px] text-[var(--danger)]">
                      <input
                        type="checkbox"
                        checked={c.is_forbidden}
                        onChange={(e) =>
                          setEditingTable({
                            ...editingTable,
                            columns: editingTable.columns.map((row, i) =>
                              i === idx ? { ...row, is_forbidden: e.target.checked } : row,
                            ),
                          })
                        }
                      />
                      <span>禁查列</span>
                    </label>
                    <button
                      type="button"
                      onClick={() =>
                        setEditingTable({
                          ...editingTable,
                          columns: editingTable.columns.filter((_, i) => i !== idx),
                        })
                      }
                      className="col-span-1 text-[var(--danger)]"
                    >
                      <X className="h-3.5 w-3.5" />
                    </button>
                  </div>
                ))}
              </div>
            </div>

            <div className="flex justify-end gap-2 pt-2">
              <button
                type="button"
                onClick={() => setEditingTable(null)}
                className="rounded-xl border border-[var(--border-hairline)] px-3 py-1.5"
              >
                取消
              </button>
              <button
                type="submit"
                disabled={busy}
                className="rounded-xl bg-[var(--accent-primary)] px-4 py-1.5 font-medium text-white"
              >
                保存表与列
              </button>
            </div>
          </form>
        </div>
      ) : null}

      {/* Metric Modal */}
      {editingMetric ? (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/35 p-4"
          onClick={() => setEditingMetric(null)}
        >
          <form
            onSubmit={handleSaveMetric}
            onClick={(e) => e.stopPropagation()}
            className="dp-popover max-h-[88vh] w-full max-w-xl space-y-2.5 overflow-y-auto rounded-2xl p-5 text-xs"
          >
            <h3 className="text-sm font-semibold">维护认证指标</h3>
            <div className="grid grid-cols-2 gap-2">
              <input
                required
                value={editingMetric.name}
                onChange={(e) => setEditingMetric({ ...editingMetric, name: e.target.value })}
                placeholder="指标英文名（唯一）"
                className="rounded-xl border border-[var(--border-hairline)] px-2.5 py-1.5 font-mono"
              />
              <input
                value={editingMetric.display_name}
                onChange={(e) =>
                  setEditingMetric({ ...editingMetric, display_name: e.target.value })
                }
                placeholder="中文名"
                className="rounded-xl border border-[var(--border-hairline)] px-2.5 py-1.5"
              />
            </div>
            <input
              value={editingMetric.expression}
              onChange={(e) => setEditingMetric({ ...editingMetric, expression: e.target.value })}
              placeholder="计算公式，如 SUM(cost_micros)/1000000.0"
              className="w-full rounded-xl border border-[var(--border-hairline)] px-2.5 py-1.5 font-mono"
            />
            <div className="grid grid-cols-1 gap-2 sm:grid-cols-2 lg:grid-cols-4">
              <div>
                <FieldHint label="可加性类型" hint="比率选不可加，人数快照选半可加" />
                <select
                  value={editingMetric.additivity}
                  onChange={(e) =>
                    setEditingMetric({
                      ...editingMetric,
                      additivity: e.target.value as Additivity,
                    })
                  }
                  className="mt-1 w-full rounded-xl border border-[var(--border-hairline)] px-2 py-1.5"
                >
                  <option value="additive">可加 (additive)</option>
                  <option value="semi_additive">半可加 (semi_additive)</option>
                  <option value="non_additive">不可加 (non_additive)</option>
                </select>
              </div>
              <div>
                <FieldHint label="展示单位" optional hint="如 元 / USD / % / 人，可留空" />
                <input
                  value={editingMetric.unit ?? ""}
                  onChange={(e) =>
                    setEditingMetric({ ...editingMetric, unit: e.target.value || null })
                  }
                  placeholder="留空无单位，或填 元 / USD / %"
                  className="mt-1 w-full rounded-xl border border-[var(--border-hairline)] px-2.5 py-1.5"
                />
              </div>
              <div>
                <FieldHint label="主题标签" optional hint="便于按模块筛选导出" />
                <input
                  value={editingMetric.domain ?? ""}
                  onChange={(e) =>
                    setEditingMetric({ ...editingMetric, domain: e.target.value || null })
                  }
                  placeholder="如 realtime / iaa"
                  className="mt-1 w-full rounded-xl border border-[var(--border-hairline)] px-2.5 py-1.5"
                />
              </div>
              <div>
                <FieldHint label="认证状态" hint="冲突待复核不会参与 AI 检索，核对公式后切回已认证" />
                <select
                  aria-label="指标认证状态"
                  value={editingMetric.status}
                  onChange={(e) =>
                    setEditingMetric({
                      ...editingMetric,
                      status: e.target.value as SemanticStatus,
                    })
                  }
                  className="mt-1 w-full rounded-xl border border-[var(--border-hairline)] px-2 py-1.5"
                >
                  <option value="certified">已认证 (certified)</option>
                  <option value="draft">草稿 (draft)</option>
                  <option value="incompatible">冲突待复核 (incompatible)</option>
                  <option value="deprecated">已废弃 (deprecated)</option>
                </select>
              </div>
            </div>
            <textarea
              rows={2}
              value={editingMetric.description}
              onChange={(e) => setEditingMetric({ ...editingMetric, description: e.target.value })}
              placeholder="口径说明"
              className="w-full rounded-xl border border-[var(--border-hairline)] p-2"
            />
            <div className="space-y-1.5">
              <div className="flex items-center justify-between">
                <FieldHint
                  label="适用数据表路由 routes[]"
                  hint="告诉 AI 该指标可以从哪几张已录入表查询，以及适用场景与优先级"
                />
                <button
                  type="button"
                  onClick={() =>
                    setEditingMetric({
                      ...editingMetric,
                      routes: [
                        ...editingMetric.routes,
                        { table_fqn: "", priority: editingMetric.routes.length + 1, expression: "", notes: "" },
                      ],
                    })
                  }
                  className="shrink-0 text-[var(--accent-primary)] hover:underline"
                >
                  + 添加路由
                </button>
              </div>
              {editingMetric.routes.map((rt, i) => (
                <div key={i} className="grid grid-cols-12 items-center gap-1.5">
                  <div className="col-span-6">
                    <SearchableTableSelect
                      tables={allTables}
                      value={rt.table_fqn}
                      onChange={(fqn) =>
                        setEditingMetric({
                          ...editingMetric,
                          routes: editingMetric.routes.map((r, idx) =>
                            idx === i ? { ...r, table_fqn: fqn } : r,
                          ),
                        })
                      }
                      placeholder="选择数据表..."
                    />
                  </div>
                  <input
                    value={rt.notes}
                    onChange={(e) =>
                      setEditingMetric({
                        ...editingMetric,
                        routes: editingMetric.routes.map((r, idx) =>
                          idx === i ? { ...r, notes: e.target.value } : r,
                        ),
                      })
                    }
                    placeholder="适用场景说明（如近7日实时）"
                    className="col-span-5 rounded-xl border border-[var(--border-hairline)] px-2.5 py-1.5"
                  />
                  <button
                    type="button"
                    onClick={() =>
                      setEditingMetric({
                        ...editingMetric,
                        routes: editingMetric.routes.filter((_, idx) => idx !== i),
                      })
                    }
                    className="col-span-1 text-[var(--danger)]"
                  >
                    <X className="h-3.5 w-3.5" />
                  </button>
                </div>
              ))}
            </div>
            <div className="flex justify-end gap-2 pt-2">
              <button
                type="button"
                onClick={() => setEditingMetric(null)}
                className="rounded-xl border border-[var(--border-hairline)] px-3 py-1.5"
              >
                取消
              </button>
              <button
                type="submit"
                disabled={busy}
                className="rounded-xl bg-[var(--accent-primary)] px-4 py-1.5 font-medium text-white"
              >
                保存指标
              </button>
            </div>
          </form>
        </div>
      ) : null}

      {/* Term Modal */}
      {editingTerm ? (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/35 p-4"
          onClick={() => setEditingTerm(null)}
        >
          <form
            onSubmit={handleSaveTerm}
            onClick={(e) => e.stopPropagation()}
            className="dp-popover w-full max-w-lg space-y-2.5 rounded-2xl p-5 text-xs"
          >
            <h3 className="text-sm font-semibold">维护业务术语</h3>
            <div className="grid grid-cols-2 gap-2">
              <input
                required
                value={editingTerm.name}
                onChange={(e) => setEditingTerm({ ...editingTerm, name: e.target.value })}
                placeholder="术语标识"
                className="rounded-xl border border-[var(--border-hairline)] px-2.5 py-1.5 font-mono"
              />
              <input
                value={editingTerm.display_name}
                onChange={(e) => setEditingTerm({ ...editingTerm, display_name: e.target.value })}
                placeholder="中文名"
                className="rounded-xl border border-[var(--border-hairline)] px-2.5 py-1.5"
              />
            </div>
            <input
              value={editingTerm.synonyms.join(", ")}
              onChange={(e) =>
                setEditingTerm({ ...editingTerm, synonyms: splitCsv(e.target.value) })
              }
              placeholder="同义词（逗号分隔）"
              className="w-full rounded-xl border border-[var(--border-hairline)] px-2.5 py-1.5"
            />
            <div>
              <FieldHint label="认证状态" />
              <select
                aria-label="术语认证状态"
                value={editingTerm.status}
                onChange={(e) =>
                  setEditingTerm({ ...editingTerm, status: e.target.value as SemanticStatus })
                }
                className="mt-1 w-full rounded-xl border border-[var(--border-hairline)] px-2.5 py-1.5 sm:w-56"
              >
                <option value="certified">已认证 (certified)</option>
                <option value="draft">草稿 (draft)</option>
                <option value="incompatible">冲突待复核 (incompatible)</option>
                <option value="deprecated">已废弃 (deprecated)</option>
              </select>
            </div>
            <textarea
              rows={3}
              value={editingTerm.description}
              onChange={(e) => setEditingTerm({ ...editingTerm, description: e.target.value })}
              placeholder="大白话术语解释"
              className="w-full rounded-xl border border-[var(--border-hairline)] p-2"
            />
            <div className="flex justify-end gap-2">
              <button
                type="button"
                onClick={() => setEditingTerm(null)}
                className="rounded-xl border border-[var(--border-hairline)] px-3 py-1.5"
              >
                取消
              </button>
              <button
                type="submit"
                disabled={busy}
                className="rounded-xl bg-[var(--accent-primary)] px-4 py-1.5 font-medium text-white"
              >
                保存术语
              </button>
            </div>
          </form>
        </div>
      ) : null}

      {/* Rule Modal */}
      {editingRule ? (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/35 p-4"
          onClick={() => setEditingRule(null)}
        >
          <form
            onSubmit={handleSaveRule}
            onClick={(e) => e.stopPropagation()}
            className="dp-popover w-full max-w-lg space-y-2.5 rounded-2xl p-5 text-xs"
          >
            <h3 className="text-sm font-semibold">维护业务规则</h3>
            <div className="grid grid-cols-2 gap-2">
              <input
                required
                value={editingRule.rule_key}
                onChange={(e) => setEditingRule({ ...editingRule, rule_key: e.target.value })}
                placeholder="规则编码（唯一）"
                className="rounded-xl border border-[var(--border-hairline)] px-2.5 py-1.5 font-mono"
              />
              <input
                required
                value={editingRule.name}
                onChange={(e) => setEditingRule({ ...editingRule, name: e.target.value })}
                placeholder="规则标题"
                className="rounded-xl border border-[var(--border-hairline)] px-2.5 py-1.5"
              />
            </div>
            <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
              <div>
                <FieldHint
                  label="严重级别"
                  hint="提示词与 Deep 模式 Self-Judge 复核的权重标签（非底层 SQL 语法硬拦截）：严重禁令(error)=红线口径违背即算错；注意事项(warning)=需在结论注明风险；背景说明(info)=业务背景参考。"
                />
                <select
                  value={editingRule.severity}
                  onChange={(e) =>
                    setEditingRule({
                      ...editingRule,
                      severity: e.target.value as "info" | "warning" | "error",
                    })
                  }
                  className="mt-1 w-full rounded-xl border border-[var(--border-hairline)] px-2.5 py-1.5"
                >
                  <option value="error">严重禁令 (error)</option>
                  <option value="warning">注意事项 (warning)</option>
                  <option value="info">背景说明 (info)</option>
                </select>
              </div>
              <div>
                <FieldHint label="启用状态" hint="停用后不再注入提示词与 Self-Judge 复核" />
                <select
                  aria-label="规则启用状态"
                  value={editingRule.status}
                  onChange={(e) =>
                    setEditingRule({
                      ...editingRule,
                      status: e.target.value as "active" | "inactive" | "deprecated",
                    })
                  }
                  className="mt-1 w-full rounded-xl border border-[var(--border-hairline)] px-2.5 py-1.5"
                >
                  <option value="active">生效中 (active)</option>
                  <option value="inactive">已停用 (inactive)</option>
                  <option value="deprecated">已废弃 (deprecated)</option>
                </select>
              </div>
            </div>
            <div className="space-y-2.5">
              <div>
                <FieldHint label="适用数据表" optional hint="留空表示对所有业务查询生效" />
                <div className="mt-1">
                  <SearchableTableMultiSelect
                    tables={allTables}
                    values={editingRule.applies_to_tables}
                    onChange={(next) =>
                      setEditingRule({ ...editingRule, applies_to_tables: next })
                    }
                  />
                </div>
              </div>
            </div>
            <textarea
              required
              rows={4}
              value={editingRule.rule_body}
              onChange={(e) => setEditingRule({ ...editingRule, rule_body: e.target.value })}
              placeholder="规则正文（如防混表、微单位换算、先去重防扇出等）"
              className="w-full rounded-xl border border-[var(--border-hairline)] p-2"
            />
            <div className="flex justify-end gap-2">
              <button
                type="button"
                onClick={() => setEditingRule(null)}
                className="rounded-xl border border-[var(--border-hairline)] px-3 py-1.5"
              >
                取消
              </button>
              <button
                type="submit"
                disabled={busy}
                className="rounded-xl bg-[var(--accent-primary)] px-4 py-1.5 font-medium text-white"
              >
                保存规则
              </button>
            </div>
          </form>
        </div>
      ) : null}

      {/* FewShot Modal */}
      {editingShot ? (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/35 p-4"
          onClick={() => setEditingShot(null)}
        >
          <form
            onSubmit={handleSaveShot}
            onClick={(e) => e.stopPropagation()}
            className="dp-popover w-full max-w-xl space-y-2.5 rounded-2xl p-5 text-xs"
          >
            <h3 className="text-sm font-semibold">维护认证问答 SQL 样例</h3>
            <input
              required
              value={editingShot.question}
              onChange={(e) => setEditingShot({ ...editingShot, question: e.target.value })}
              placeholder="业务提问示例"
              className="w-full rounded-xl border border-[var(--border-hairline)] px-2.5 py-1.5"
            />
            <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
              <div>
                <FieldHint label="SQL 方言" />
                <select
                  value={editingShot.dialect}
                  onChange={(e) => setEditingShot({ ...editingShot, dialect: e.target.value })}
                  className="mt-1 w-full rounded-xl border border-[var(--border-hairline)] px-2 py-1.5"
                >
                  <option value="doris">doris</option>
                  <option value="mysql">mysql</option>
                </select>
              </div>
              <div>
                <FieldHint label="认证状态" />
                <select
                  aria-label="样例认证状态"
                  value={editingShot.status}
                  onChange={(e) =>
                    setEditingShot({ ...editingShot, status: e.target.value as SemanticStatus })
                  }
                  className="mt-1 w-full rounded-xl border border-[var(--border-hairline)] px-2 py-1.5"
                >
                  <option value="certified">已认证 (certified)</option>
                  <option value="draft">草稿 (draft)</option>
                  <option value="incompatible">冲突待复核 (incompatible)</option>
                  <option value="deprecated">已废弃 (deprecated)</option>
                </select>
              </div>
            </div>
            <div className="space-y-2.5">
              <div>
                <FieldHint label="涉及数据表" hint="从已录入语义表多选，用于检索精准召回" />
                <div className="mt-1">
                  <SearchableTableMultiSelect
                    tables={allTables}
                    values={editingShot.referenced_tables}
                    onChange={(next) =>
                      setEditingShot({ ...editingShot, referenced_tables: next })
                    }
                    placeholder="选择此示例用到的表..."
                  />
                </div>
              </div>
            </div>
            <textarea
              required
              rows={5}
              value={editingShot.sql}
              onChange={(e) => setEditingShot({ ...editingShot, sql: e.target.value })}
              placeholder="标准参考 SELECT SQL"
              className="w-full rounded-xl border border-[var(--border-hairline)] p-2 font-mono"
            />
            <input
              value={editingShot.notes}
              onChange={(e) => setEditingShot({ ...editingShot, notes: e.target.value })}
              placeholder="踩坑备注（可选）"
              className="w-full rounded-xl border border-[var(--border-hairline)] px-2.5 py-1.5"
            />
            <div className="flex justify-end gap-2">
              <button
                type="button"
                onClick={() => setEditingShot(null)}
                className="rounded-xl border border-[var(--border-hairline)] px-3 py-1.5"
              >
                取消
              </button>
              <button
                type="submit"
                disabled={busy}
                className="rounded-xl bg-[var(--accent-primary)] px-4 py-1.5 font-medium text-white"
              >
                保存样例
              </button>
            </div>
          </form>
        </div>
      ) : null}

      {/* Value Anchor Modal */}
      {editingAnchor ? (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/35 p-4"
          onClick={() => setEditingAnchor(null)}
        >
          <form
            onSubmit={handleSaveAnchor}
            onClick={(e) => e.stopPropagation()}
            className="dp-popover w-full max-w-md space-y-2.5 rounded-2xl p-5 text-xs"
          >
            <h3 className="text-sm font-semibold">新增值锚点别名映射</h3>
            <p className="rounded-lg bg-[var(--accent-soft)]/50 px-2.5 py-1.5 text-[11px] text-teal-950">
              把业务口语（如「美国」）映射到库中实际存储编码（如 <code className="font-mono">US</code>），帮助 AI 写准 WHERE 条件。
            </p>
            <div>
              <FieldHint label="所属数据表" />
              <SearchableTableSelect
                tables={allTables}
                value={editingAnchor.table_fqn}
                onChange={(fqn) =>
                  setEditingAnchor({ ...editingAnchor, table_fqn: fqn, column_name: "" })
                }
                className="mt-1"
              />
            </div>
            <div>
              <FieldHint label="所属列名" hint="选表后自动带出该表字段" />
              <ColumnSingleSelect
                columns={anchorSelectedTable?.columns ?? []}
                value={editingAnchor.column_name}
                onChange={(col) => setEditingAnchor({ ...editingAnchor, column_name: col })}
                placeholder="选择枚举列名（如 country_code）"
                className="mt-1"
              />
            </div>
            <div>
              <FieldHint label="库中原始值" />
              <input
                required
                value={editingAnchor.raw_value}
                onChange={(e) => setEditingAnchor({ ...editingAnchor, raw_value: e.target.value })}
                placeholder="例如：US 或 2"
                className="mt-1 w-full rounded-xl border border-[var(--border-hairline)] px-2.5 py-1.5 font-mono"
              />
            </div>
            <div>
              <FieldHint label="中文业务别名" optional />
              <input
                value={editingAnchor.display_label ?? ""}
                onChange={(e) =>
                  setEditingAnchor({ ...editingAnchor, display_label: e.target.value || null })
                }
                placeholder="例如：美国 或 视频素材"
                className="mt-1 w-full rounded-xl border border-[var(--border-hairline)] px-2.5 py-1.5"
              />
            </div>
            <div className="flex justify-end gap-2">
              <button
                type="button"
                onClick={() => setEditingAnchor(null)}
                className="rounded-xl border border-[var(--border-hairline)] px-3 py-1.5"
              >
                取消
              </button>
              <button
                type="submit"
                disabled={busy}
                className="rounded-xl bg-[var(--accent-primary)] px-4 py-1.5 font-medium text-white"
              >
                保存
              </button>
            </div>
          </form>
        </div>
      ) : null}
    </div>
  );
}
