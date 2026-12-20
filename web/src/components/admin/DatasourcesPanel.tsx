"use client";

import { useCallback, useEffect, useState } from "react";
import {
  AlertCircle,
  CheckCircle2,
  Database,
  Edit3,
  Loader2,
  Play,
  Plus,
  RefreshCw,
  ScanSearch,
  Trash2,
  X,
} from "lucide-react";
import { DraftReviewModal } from "@/components/admin/DraftReviewModal";
import { FieldHint } from "@/components/admin/pickers";
import { api, ApiError } from "@/lib/api";
import type {
  DatasourceDialect,
  DatasourceItem,
  DatasourceProbeResponse,
  DraftPreviewResponse,
} from "@/lib/types";

interface DatasourcesPanelProps {
  onToast: (msg: string) => void;
  onJumpToSemantic?: (filter: { datasourceId: string; status: string }) => void;
}

interface DsFormState {
  id: string | null;
  name: string;
  dialect: DatasourceDialect;
  host: string;
  port: string;
  username: string;
  password: string;
  database: string;
  connect_timeout_sec: string;
  query_timeout_sec: string;
  max_partitions: string;
  max_full_scan_rows: string;
  workload_group: string;
  is_active: boolean;
}

const EMPTY_FORM: DsFormState = {
  id: null,
  name: "",
  dialect: "doris",
  host: "127.0.0.1",
  port: "19030",
  username: "root",
  password: "",
  database: "tianji_bi",
  connect_timeout_sec: "10",
  query_timeout_sec: "30",
  max_partitions: "90",
  max_full_scan_rows: "500000",
  workload_group: "",
  is_active: true,
};

export function DatasourcesPanel({ onToast, onJumpToSemantic }: DatasourcesPanelProps) {
  const [items, setItems] = useState<DatasourceItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [modalOpen, setModalOpen] = useState(false);
  const [form, setForm] = useState<DsFormState>(EMPTY_FORM);
  const [busy, setBusy] = useState(false);
  const [probeResult, setProbeResult] = useState<DatasourceProbeResponse | null>(null);
  const [probingId, setProbingId] = useState<string | null>(null);
  const [draftingId, setDraftingId] = useState<string | null>(null);
  const [draftPreview, setDraftPreview] = useState<DraftPreviewResponse | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const list = await api.listDatasources();
      setItems(list);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "加载数据源列表失败。");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  function openCreate() {
    setForm(EMPTY_FORM);
    setProbeResult(null);
    setError(null);
    setModalOpen(true);
  }

  function openEdit(ds: DatasourceItem) {
    setForm({
      id: ds.id,
      name: ds.name,
      dialect: ds.dialect,
      host: ds.host,
      port: String(ds.port),
      username: ds.username,
      password: "",
      database: ds.database,
      connect_timeout_sec: String(ds.connect_timeout_sec),
      query_timeout_sec: String(ds.query_timeout_sec),
      max_partitions: String(ds.max_partitions),
      max_full_scan_rows: String(ds.max_full_scan_rows),
      workload_group: ds.workload_group ?? "",
      is_active: ds.is_active,
    });
    setProbeResult(null);
    setError(null);
    setModalOpen(true);
  }

  function buildPayload() {
    return {
      name: form.name.trim(),
      dialect: form.dialect,
      host: form.host.trim(),
      port: Number(form.port) || (form.dialect === "doris" ? 9030 : 3306),
      username: form.username.trim(),
      password: form.id && form.password === "" ? null : form.password,
      database: form.database.trim(),
      connect_timeout_sec: Number(form.connect_timeout_sec) || 10,
      query_timeout_sec: Number(form.query_timeout_sec) || 30,
      max_partitions: Number(form.max_partitions) || 90,
      max_full_scan_rows: Number(form.max_full_scan_rows) || 500000,
      workload_group: form.workload_group.trim() || null,
      is_active: form.is_active,
    };
  }

  async function handleSave(e: React.FormEvent<HTMLFormElement>) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const payload = buildPayload();
      if (form.id) {
        await api.updateDatasource(form.id, payload);
        onToast(`数据源「${payload.name}」已更新并热重载生效。`);
      } else {
        await api.createDatasource(payload);
        onToast(`数据源「${payload.name}」已加密保存并热重载生效。`);
      }
      setModalOpen(false);
      await load();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "保存数据源失败。");
    } finally {
      setBusy(false);
    }
  }

  async function handleTestForm() {
    setBusy(true);
    setProbeResult(null);
    setError(null);
    try {
      const payload = buildPayload();
      const res =
        form.id && payload.password === null
          ? await api.testSavedDatasource(form.id)
          : await api.testUnsavedDatasource(payload);
      setProbeResult(res);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "连通性测试失败。");
    } finally {
      setBusy(false);
    }
  }

  async function handleProbeSaved(ds: DatasourceItem) {
    setProbingId(ds.id);
    setError(null);
    try {
      const res = await api.testSavedDatasource(ds.id);
      onToast(
        res.ok
          ? `「${ds.name}」连通成功：${res.table_count ?? 0} 张表（${res.latency_ms}ms）`
          : `「${ds.name}」${res.message}`,
      );
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "探测失败。");
    } finally {
      setProbingId(null);
    }
  }

  async function handleDraft(ds: DatasourceItem) {
    setDraftingId(ds.id);
    setError(null);
    try {
      const res = await api.draftPreviewDatasource(ds.id);
      setDraftPreview(res);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "扫描数仓预览失败。");
    } finally {
      setDraftingId(null);
    }
  }

  async function handleDelete(ds: DatasourceItem) {
    if (!window.confirm(`确认删除数据源「${ds.name}」？删除后将立即从运行时连接池摘除。`)) {
      return;
    }
    try {
      await api.deleteDatasource(ds.id);
      onToast(`数据源「${ds.name}」已删除并摘除连接。`);
      await load();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "删除失败。");
    }
  }

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 className="text-base font-semibold text-[var(--text-primary)]">只读数仓数据源管理</h2>
          <p className="mt-0.5 text-xs text-[var(--text-muted)]">
            支持 Apache Doris 与 MySQL，凭据经 Fernet 加密存库、页面不回显明文；保存后自动热生效无需重启。
          </p>
        </div>
        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={() => void load()}
            className="inline-flex items-center gap-1.5 rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3 py-1.5 text-xs font-medium text-[var(--text-secondary)] hover:bg-[var(--bg-subtle)]"
          >
            <RefreshCw className="h-3.5 w-3.5" />
            <span>刷新</span>
          </button>
          <button
            type="button"
            onClick={openCreate}
            className="inline-flex items-center gap-1.5 rounded-xl bg-[var(--accent-primary)] px-3.5 py-1.5 text-xs font-medium text-white hover:bg-[var(--accent-hover)]"
          >
            <Plus className="h-3.5 w-3.5" />
            <span>新增数据源</span>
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

      {draftPreview ? (
        <DraftReviewModal
          preview={draftPreview}
          onClose={() => setDraftPreview(null)}
          onCommitted={(res) => {
            onToast(
              `审核入库完成：${res.tables_committed} 张表、${res.columns_committed} 列、${res.value_anchors_upserted} 条值锚点。`,
            );
          }}
          onJumpToSemantic={(filter) => {
            setDraftPreview(null);
            onJumpToSemantic?.(filter);
          }}
        />
      ) : null}

      {loading ? (
        <div className="flex items-center justify-center py-12 text-xs text-[var(--text-muted)]">
          <Loader2 className="mr-2 h-4 w-4 animate-spin text-[var(--accent-primary)]" />
          <span>正在加载数据源...</span>
        </div>
      ) : items.length === 0 ? (
        <div className="dp-card rounded-2xl border-dashed p-10 text-center">
          <Database className="mx-auto h-8 w-8 text-[var(--text-muted)]" />
          <p className="mt-2 text-sm font-medium text-[var(--text-primary)]">暂未配置数仓数据源</p>
          <p className="mt-1 text-xs text-[var(--text-muted)]">
            先点击右上角「新增数据源」接入本地测试 Doris（19030）与 MySQL（13306）或生产只读库。
          </p>
        </div>
      ) : (
        <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
          {items.map((ds) => (
            <div key={ds.id} className="dp-card rounded-2xl p-4">
              <div className="flex items-start justify-between gap-2">
                <div>
                  <div className="flex items-center gap-2">
                    <span className="text-sm font-semibold text-[var(--text-primary)]">
                      {ds.name}
                    </span>
                    <span className="rounded-md bg-slate-100 px-2 py-0.5 font-mono text-[11px] font-medium uppercase text-slate-700">
                      {ds.dialect}
                    </span>
                    <span
                      className={`rounded-md px-2 py-0.5 text-[11px] font-medium ${
                        ds.is_active
                          ? "bg-[var(--accent-soft)] text-[var(--accent-primary)]"
                          : "bg-slate-100 text-slate-500"
                      }`}
                    >
                      {ds.is_active ? "已启用" : "已停用"}
                    </span>
                  </div>
                  <div className="mt-1.5 font-mono text-xs text-[var(--text-secondary)]">
                    {ds.username}@{ds.host}:{ds.port}/{ds.database}
                  </div>
                  <div className="mt-1 text-[11px] text-[var(--text-muted)] tabular-nums">
                    超时 {ds.query_timeout_sec}s · 最大分区 {ds.max_partitions} 天 · 全表上限{" "}
                    {ds.max_full_scan_rows.toLocaleString()} 行
                  </div>
                </div>
              </div>

              <div className="mt-4 flex flex-wrap items-center gap-2 border-t border-[var(--border-hairline)] pt-3">
                <button
                  type="button"
                  disabled={probingId === ds.id}
                  onClick={() => void handleProbeSaved(ds)}
                  className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs font-medium text-[var(--text-secondary)] hover:bg-[var(--bg-subtle)]"
                >
                  {probingId === ds.id ? (
                    <Loader2 className="h-3.5 w-3.5 animate-spin" />
                  ) : (
                    <Play className="h-3.5 w-3.5 text-[var(--accent-primary)]" />
                  )}
                  <span>测试连通</span>
                </button>

                <button
                  type="button"
                  disabled={draftingId === ds.id || !ds.is_active}
                  onClick={() => void handleDraft(ds)}
                  className="inline-flex items-center gap-1 rounded-lg border border-teal-200 bg-[var(--accent-soft)] px-2.5 py-1.5 text-xs font-medium text-[var(--accent-primary)] hover:bg-teal-100 disabled:opacity-50"
                >
                  {draftingId === ds.id ? (
                    <Loader2 className="h-3.5 w-3.5 animate-spin" />
                  ) : (
                    <ScanSearch className="h-3.5 w-3.5" />
                  )}
                  <span>扫描表结构</span>
                </button>

                <button
                  type="button"
                  onClick={() => openEdit(ds)}
                  className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs font-medium text-[var(--text-secondary)] hover:bg-[var(--bg-subtle)]"
                >
                  <Edit3 className="h-3.5 w-3.5" />
                  <span>编辑</span>
                </button>

                <button
                  type="button"
                  onClick={() => void handleDelete(ds)}
                  className="ml-auto inline-flex items-center gap-1 rounded-lg border border-red-200 bg-white px-2.5 py-1.5 text-xs font-medium text-[var(--danger)] hover:bg-red-50"
                >
                  <Trash2 className="h-3.5 w-3.5" />
                  <span>删除</span>
                </button>
              </div>
            </div>
          ))}
        </div>
      )}

      {modalOpen ? (
        <div
          role="dialog"
          aria-modal="true"
          aria-label={form.id ? "编辑数据源" : "新增数据源"}
          className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/35 p-4 backdrop-blur-[1px]"
          onClick={() => setModalOpen(false)}
        >
          <div
            className="dp-popover max-h-[90vh] w-full max-w-xl overflow-y-auto rounded-2xl p-5"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="mb-4 flex items-center justify-between border-b border-[var(--border-hairline)] pb-3">
              <h3 className="text-base font-semibold text-[var(--text-primary)]">
                {form.id ? "编辑数据源" : "新增只读数据源"}
              </h3>
              <button
                type="button"
                onClick={() => setModalOpen(false)}
                className="rounded-lg p-1 text-[var(--text-muted)] hover:bg-[var(--bg-subtle)]"
              >
                <X className="h-4 w-4" />
              </button>
            </div>

            <form onSubmit={handleSave} className="space-y-3">
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <div>
                  <label className="mb-1 block text-xs font-medium text-[var(--text-secondary)]">
                    数据源名称（唯一）
                  </label>
                  <input
                    type="text"
                    required
                    value={form.name}
                    onChange={(e) => setForm((f) => ({ ...f, name: e.target.value }))}
                    placeholder="例如：doris_tianji_bi"
                    className="w-full rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3 py-2 text-sm outline-none focus:border-[var(--accent-primary)]"
                  />
                </div>
                <div>
                  <label className="mb-1 block text-xs font-medium text-[var(--text-secondary)]">
                    引擎类型
                  </label>
                  <select
                    value={form.dialect}
                    onChange={(e) => {
                      const d = e.target.value as DatasourceDialect;
                      setForm((f) => ({
                        ...f,
                        dialect: d,
                        port: f.id ? f.port : d === "doris" ? "19030" : "13306",
                      }));
                    }}
                    className="w-full rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3 py-2 text-sm outline-none focus:border-[var(--accent-primary)]"
                  >
                    <option value="doris">Apache Doris</option>
                    <option value="mysql">MySQL</option>
                  </select>
                </div>
              </div>

              <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
                <div className="sm:col-span-2">
                  <label className="mb-1 block text-xs font-medium text-[var(--text-secondary)]">
                    主机地址
                  </label>
                  <input
                    type="text"
                    required
                    value={form.host}
                    onChange={(e) => setForm((f) => ({ ...f, host: e.target.value }))}
                    className="w-full rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3 py-2 font-mono text-xs outline-none focus:border-[var(--accent-primary)]"
                  />
                </div>
                <div>
                  <label className="mb-1 block text-xs font-medium text-[var(--text-secondary)]">
                    端口
                  </label>
                  <input
                    type="number"
                    required
                    min={1}
                    max={65535}
                    value={form.port}
                    onChange={(e) => setForm((f) => ({ ...f, port: e.target.value }))}
                    className="w-full rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3 py-2 font-mono text-xs outline-none focus:border-[var(--accent-primary)]"
                  />
                </div>
              </div>

              <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
                <div>
                  <label className="mb-1 block text-xs font-medium text-[var(--text-secondary)]">
                    数据库名
                  </label>
                  <input
                    type="text"
                    required
                    value={form.database}
                    onChange={(e) => setForm((f) => ({ ...f, database: e.target.value }))}
                    className="w-full rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3 py-2 font-mono text-xs outline-none focus:border-[var(--accent-primary)]"
                  />
                </div>
                <div>
                  <label className="mb-1 block text-xs font-medium text-[var(--text-secondary)]">
                    只读用户名
                  </label>
                  <input
                    type="text"
                    required
                    value={form.username}
                    onChange={(e) => setForm((f) => ({ ...f, username: e.target.value }))}
                    className="w-full rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3 py-2 font-mono text-xs outline-none focus:border-[var(--accent-primary)]"
                  />
                </div>
                <div>
                  <label className="mb-1 block text-xs font-medium text-[var(--text-secondary)]">
                    密码{form.id ? "（留空保持不变）" : ""}
                  </label>
                  <input
                    type="password"
                    value={form.password}
                    onChange={(e) => setForm((f) => ({ ...f, password: e.target.value }))}
                    placeholder={form.id ? "已加密保存" : "无密码可留空"}
                    className="w-full rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3 py-2 text-xs outline-none focus:border-[var(--accent-primary)]"
                  />
                </div>
              </div>

              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <div>
                  <FieldHint
                    label="连接超时（秒）"
                    hint="建连握手最长等待时间"
                    htmlFor="ds-conn-timeout"
                  />
                  <input
                    id="ds-conn-timeout"
                    type="number"
                    min={1}
                    value={form.connect_timeout_sec}
                    onChange={(e) => setForm((f) => ({ ...f, connect_timeout_sec: e.target.value }))}
                    className="mt-1 w-full rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2.5 py-1.5 font-mono text-xs"
                  />
                </div>
                <div>
                  <FieldHint
                    label="查询超时（秒）"
                    hint="单条 SQL 最长执行时间，超时自动熔断"
                    htmlFor="ds-query-timeout"
                  />
                  <input
                    id="ds-query-timeout"
                    type="number"
                    min={1}
                    value={form.query_timeout_sec}
                    onChange={(e) => setForm((f) => ({ ...f, query_timeout_sec: e.target.value }))}
                    className="mt-1 w-full rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2.5 py-1.5 font-mono text-xs"
                  />
                </div>
                <div>
                  <FieldHint
                    label="最大分区（天）"
                    hint="主要保护 Doris/大表：单次最多扫描多少天分区，防止误查数年历史"
                    htmlFor="ds-max-part"
                  />
                  <input
                    id="ds-max-part"
                    type="number"
                    min={1}
                    value={form.max_partitions}
                    onChange={(e) => setForm((f) => ({ ...f, max_partitions: e.target.value }))}
                    className="mt-1 w-full rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2.5 py-1.5 font-mono text-xs"
                  />
                </div>
                <div>
                  <FieldHint
                    label="全表上限行"
                    hint="主要保护 MySQL：执行前 EXPLAIN 预估全表扫描超过此行数即直接拦截"
                    htmlFor="ds-max-rows"
                  />
                  <input
                    id="ds-max-rows"
                    type="number"
                    min={1}
                    value={form.max_full_scan_rows}
                    onChange={(e) => setForm((f) => ({ ...f, max_full_scan_rows: e.target.value }))}
                    className="mt-1 w-full rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2.5 py-1.5 font-mono text-xs"
                  />
                </div>
              </div>

              <label className="flex items-center gap-2 text-xs text-[var(--text-secondary)]">
                <input
                  type="checkbox"
                  checked={form.is_active}
                  onChange={(e) => setForm((f) => ({ ...f, is_active: e.target.checked }))}
                  className="rounded border-[var(--border-strong)]"
                />
                <span>启用该数据源（停用后立即从查询池摘除）</span>
              </label>

              {probeResult ? (
                <div
                  className={`flex items-start gap-2 rounded-xl border px-3 py-2 text-xs ${
                    probeResult.ok
                      ? "border-teal-200 bg-[var(--accent-soft)] text-teal-950"
                      : "border-red-200 bg-[var(--danger-bg)] text-red-800"
                  }`}
                >
                  {probeResult.ok ? (
                    <CheckCircle2 className="mt-0.5 h-4 w-4 shrink-0 text-[var(--accent-primary)]" />
                  ) : (
                    <AlertCircle className="mt-0.5 h-4 w-4 shrink-0 text-[var(--danger)]" />
                  )}
                  <span>
                    {probeResult.message}（耗时 {probeResult.latency_ms}ms）
                  </span>
                </div>
              ) : null}

              <div className="flex items-center justify-between gap-2 border-t border-[var(--border-hairline)] pt-3">
                <button
                  type="button"
                  disabled={busy}
                  onClick={() => void handleTestForm()}
                  className="inline-flex items-center gap-1.5 rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3.5 py-2 text-xs font-medium text-[var(--text-secondary)] hover:bg-[var(--bg-subtle)]"
                >
                  <Play className="h-3.5 w-3.5 text-[var(--accent-primary)]" />
                  <span>测试连通性</span>
                </button>
                <div className="flex items-center gap-2">
                  <button
                    type="button"
                    onClick={() => setModalOpen(false)}
                    className="rounded-xl border border-[var(--border-hairline)] px-3.5 py-2 text-xs text-[var(--text-secondary)] hover:bg-[var(--bg-subtle)]"
                  >
                    取消
                  </button>
                  <button
                    type="submit"
                    disabled={busy}
                    className="inline-flex items-center gap-1.5 rounded-xl bg-[var(--accent-primary)] px-4 py-2 text-xs font-medium text-white hover:bg-[var(--accent-hover)] disabled:opacity-60"
                  >
                    {busy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : null}
                    <span>保存并热生效</span>
                  </button>
                </div>
              </div>
            </form>
          </div>
        </div>
      ) : null}
    </div>
  );
}
