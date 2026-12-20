"use client";

import { useCallback, useEffect, useState } from "react";
import {
  AlertCircle,
  AlertTriangle,
  CheckCircle2,
  Cpu,
  Loader2,
  Play,
  RefreshCw,
  Save,
  Sparkles,
} from "lucide-react";
import { api, ApiError } from "@/lib/api";
import type {
  LlmRoleSlot,
  ModelProbeResponse,
  ModelsConfigResponse,
  ModelSlotInputPayload,
} from "@/lib/types";

interface ModelsPanelProps {
  onToast: (msg: string) => void;
}

interface EditableSlot {
  role_key: LlmRoleSlot;
  enabled: boolean;
  base_url: string;
  api_key: string;
  clear_api_key: boolean;
  model: string;
  timeout_sec: string;
  max_retries: string;
}

const ROLE_META: Record<LlmRoleSlot, { title: string; subtitle: string }> = {
  default: {
    title: "通用默认兜底配置 (Default)",
    subtitle: "未单独覆写的 Reasoning / Fast / Judge 角色均继承此处接口与密钥（PG 优先、.env 兜底）",
  },
  reasoning: {
    title: "主脑推理 (Reasoning)",
    subtitle: "负责复杂 SQL 规划、归因拆解与深度报告撰写",
  },
  fast: {
    title: "快路由与摘要 (Fast)",
    subtitle: "负责意图分级、对话摘要与轻量级辅助任务",
  },
  judge: {
    title: "深度报告质检 (Judge)",
    subtitle: "负责深度分析报告的独立事实与逻辑复核",
  },
  embed: {
    title: "语义向量检索 (Embed · 显式开关)",
    subtitle: "需显式开启并填写独立向量模型（如 Jina Embeddings），严禁混用对话模型",
  },
};

export function ModelsPanel({ onToast }: ModelsPanelProps) {
  const [data, setData] = useState<ModelsConfigResponse | null>(null);
  const [forms, setForms] = useState<Record<LlmRoleSlot, EditableSlot> | null>(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [rebuilding, setRebuilding] = useState(false);
  const [probingRole, setProbingRole] = useState<string | null>(null);
  const [probeResults, setProbeResults] = useState<Record<string, ModelProbeResponse>>({});
  const [error, setError] = useState<string | null>(null);

  const hydrate = useCallback((res: ModelsConfigResponse) => {
    setData(res);
    const next = {} as Record<LlmRoleSlot, EditableSlot>;
    for (const s of res.slots) {
      next[s.role_key] = {
        role_key: s.role_key,
        enabled: s.enabled,
        base_url: s.base_url ?? "",
        api_key: "",
        clear_api_key: false,
        model: s.model ?? "",
        timeout_sec: s.timeout_sec !== null ? String(s.timeout_sec) : "",
        max_retries: s.max_retries !== null ? String(s.max_retries) : "",
      };
    }
    setForms(next);
  }, []);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await api.getModelsConfig();
      hydrate(res);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "加载模型配置失败。");
    } finally {
      setLoading(false);
    }
  }, [hydrate]);

  useEffect(() => {
    void load();
  }, [load]);

  function updateField(roleKey: LlmRoleSlot, patch: Partial<EditableSlot>) {
    setForms((prev) => {
      if (!prev) return prev;
      return { ...prev, [roleKey]: { ...prev[roleKey], ...patch } };
    });
  }

  async function handleSaveAll(e: React.FormEvent<HTMLFormElement>) {
    e.preventDefault();
    if (!forms) return;
    setSaving(true);
    setError(null);
    try {
      const payload: ModelSlotInputPayload[] = (
        ["default", "reasoning", "fast", "judge", "embed"] as LlmRoleSlot[]
      ).map((key) => {
        const f = forms[key];
        return {
          role_key: key,
          enabled: f.enabled,
          base_url: f.base_url.trim() || null,
          api_key: f.api_key.trim() || null,
          clear_api_key: f.clear_api_key,
          model: f.model.trim() || null,
          timeout_sec: f.timeout_sec.trim() ? Number(f.timeout_sec) : null,
          max_retries: f.max_retries.trim() ? Number(f.max_retries) : null,
        };
      });
      const updated = await api.saveModelsConfig(payload);
      hydrate(updated);
      onToast("模型配置已加密保存并实时热生效，无需重启服务。");
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "保存模型配置失败。");
    } finally {
      setSaving(false);
    }
  }

  async function handleProbe(role: "reasoning" | "fast" | "judge" | "embed") {
    if (!forms) return;
    setProbingRole(role);
    setError(null);
    try {
      const f = forms[role];
      const def = forms.default;
      const res = await api.testModelRole({
        role,
        base_url: f.base_url.trim() || (role !== "embed" ? def.base_url.trim() || null : null),
        api_key: f.api_key.trim() || (role !== "embed" ? def.api_key.trim() || null : null),
        model: f.model.trim() || (role !== "embed" ? def.model.trim() || null : null),
        timeout_sec: f.timeout_sec.trim() ? Number(f.timeout_sec) : null,
      });
      setProbeResults((prev) => ({ ...prev, [role]: res }));
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "模型探活失败。");
    } finally {
      setProbingRole(null);
    }
  }

  async function handleRebuildEmbeddings() {
    setRebuilding(true);
    setError(null);
    try {
      const res = await api.rebuildSemanticEmbeddings();
      onToast(
        `向量索引重建完成（${res.model_name}, ${res.dimensions}维）：新写入 ${res.indexed} 条，跳过未变更 ${res.skipped} 条。`,
      );
      await load();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "重建向量索引失败。");
    } finally {
      setRebuilding(false);
    }
  }

  if (loading || !data || !forms) {
    return (
      <div className="flex items-center justify-center py-12 text-xs text-[var(--text-muted)]">
        <Loader2 className="mr-2 h-4 w-4 animate-spin text-[var(--accent-primary)]" />
        <span>正在加载四角色模型配置...</span>
      </div>
    );
  }

  const slotMap = Object.fromEntries(data.slots.map((s) => [s.role_key, s]));

  return (
    <form onSubmit={handleSaveAll} className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 className="text-base font-semibold text-[var(--text-primary)]">统一四角色模型配置</h2>
          <p className="mt-0.5 text-xs text-[var(--text-muted)]">
            所有 API Key 经 Fernet 加密存入 PG（页面仅显示掩码，留空即保留原密钥）；保存后实时热切换。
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
            type="submit"
            disabled={saving}
            className="inline-flex items-center gap-1.5 rounded-xl bg-[var(--accent-primary)] px-4 py-1.5 text-xs font-medium text-white hover:bg-[var(--accent-hover)] disabled:opacity-60"
          >
            {saving ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Save className="h-3.5 w-3.5" />}
            <span>保存全部并热生效</span>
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

      {data.embed_rebuild_recommended ? (
        <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-amber-200 bg-[var(--warn-bg)] px-4 py-3 text-xs text-amber-950">
          <div className="flex items-start gap-2">
            <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-amber-600" />
            <div>
              <div className="font-semibold">建议重建语义向量索引</div>
              <div className="mt-0.5">
                当前生效向量模型为{" "}
                <code className="rounded bg-white/70 px-1 py-0.5 font-mono">
                  {data.embed_index_status.active_embed_model}
                </code>
                ，已索引向量 {data.embed_index_status.total_vectors} 条（已索引模型：
                {data.embed_index_status.indexed_models.join(", ") || "无"}）。
              </div>
            </div>
          </div>
          <button
            type="button"
            disabled={rebuilding}
            onClick={() => void handleRebuildEmbeddings()}
            className="inline-flex items-center gap-1.5 rounded-xl bg-amber-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-amber-700 disabled:opacity-60"
          >
            {rebuilding ? (
              <Loader2 className="h-3.5 w-3.5 animate-spin" />
            ) : (
              <Sparkles className="h-3.5 w-3.5" />
            )}
            <span>一键重建向量索引</span>
          </button>
        </div>
      ) : null}

      {/* Default Fallback Card */}
      {(() => {
        const s = slotMap.default;
        const f = forms.default;
        return (
          <div className="dp-card rounded-2xl p-5">
            <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
              <div>
                <div className="flex items-center gap-2">
                  <Cpu className="h-4 w-4 text-[var(--accent-primary)]" />
                  <h3 className="text-sm font-semibold text-[var(--text-primary)]">
                    {ROLE_META.default.title}
                  </h3>
                  <span className="rounded bg-slate-100 px-2 py-0.5 text-[11px] text-slate-600">
                    来源：{s.source === "db" ? "数据库" : s.source === "env" ? ".env 兜底" : "未配置"}
                  </span>
                </div>
                <p className="mt-0.5 text-xs text-[var(--text-muted)]">
                  {ROLE_META.default.subtitle}
                </p>
              </div>
              <div className="text-[11px] text-[var(--text-muted)]">
                当前生效模型：
                <span className="font-mono font-medium text-[var(--text-primary)]">
                  {s.effective_model || "未配置"}
                </span>
              </div>
            </div>

            <div className="grid grid-cols-1 gap-3 md:grid-cols-3">
              <div>
                <label className="mb-1 block text-xs font-medium text-[var(--text-secondary)]">
                  默认 Base URL
                </label>
                <input
                  type="text"
                  value={f.base_url}
                  onChange={(e) => updateField("default", { base_url: e.target.value })}
                  placeholder={s.effective_base_url || "https://openrouter.ai/api/v1"}
                  className="w-full rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3 py-2 font-mono text-xs outline-none focus:border-[var(--accent-primary)]"
                />
              </div>
              <div>
                <label className="mb-1 block text-xs font-medium text-[var(--text-secondary)]">
                  默认模型名
                </label>
                <input
                  type="text"
                  value={f.model}
                  onChange={(e) => updateField("default", { model: e.target.value })}
                  placeholder={s.effective_model || "例如：deepseek-chat / gpt-4o"}
                  className="w-full rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3 py-2 font-mono text-xs outline-none focus:border-[var(--accent-primary)]"
                />
              </div>
              <div>
                <label className="mb-1 block text-xs font-medium text-[var(--text-secondary)]">
                  默认 API Key {s.api_key_preview ? `(${s.api_key_preview})` : ""}
                </label>
                <input
                  type="password"
                  value={f.api_key}
                  onChange={(e) =>
                    updateField("default", { api_key: e.target.value, clear_api_key: false })
                  }
                  placeholder={s.effective_has_api_key ? "留空保持现有密钥不变" : "粘贴 API Key"}
                  className="w-full rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3 py-2 font-mono text-xs outline-none focus:border-[var(--accent-primary)]"
                />
              </div>
            </div>
          </div>
        );
      })()}

      {/* 4 Role Override Cards */}
      <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
        {(["reasoning", "fast", "judge", "embed"] as const).map((role) => {
          const s = slotMap[role];
          const f = forms[role];
          const probe = probeResults[role];
          return (
            <div key={role} className="dp-card rounded-2xl p-4">
              <div className="mb-3 flex items-start justify-between gap-2">
                <div>
                  <div className="flex items-center gap-2">
                    <h3 className="text-sm font-semibold text-[var(--text-primary)]">
                      {ROLE_META[role].title}
                    </h3>
                    <span
                      className={`rounded px-1.5 py-0.5 text-[10px] font-medium ${
                        s.effective_enabled
                          ? "bg-[var(--accent-soft)] text-[var(--accent-primary)]"
                          : "bg-slate-100 text-slate-500"
                      }`}
                    >
                      {s.effective_enabled ? "已生效" : "未启用"}
                    </span>
                  </div>
                  <p className="mt-0.5 text-[11px] text-[var(--text-muted)]">
                    {ROLE_META[role].subtitle}
                  </p>
                </div>

                {role === "embed" ? (
                  <label className="flex shrink-0 items-center gap-1.5 text-xs font-medium text-[var(--text-secondary)]">
                    <input
                      type="checkbox"
                      checked={f.enabled}
                      onChange={(e) => updateField(role, { enabled: e.target.checked })}
                      className="rounded border-[var(--border-strong)]"
                    />
                    <span>开启</span>
                  </label>
                ) : null}
              </div>

              <div className="space-y-2.5">
                <div>
                  <label className="mb-1 block text-[11px] text-[var(--text-secondary)]">
                    Base URL（留空继承默认）
                  </label>
                  <input
                    type="text"
                    value={f.base_url}
                    onChange={(e) => updateField(role, { base_url: e.target.value })}
                    placeholder={s.effective_base_url || "继承上方默认 Base URL"}
                    className="w-full rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3 py-1.5 font-mono text-xs outline-none focus:border-[var(--accent-primary)]"
                  />
                </div>
                <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
                  <div>
                    <label className="mb-1 block text-[11px] text-[var(--text-secondary)]">
                      模型名
                    </label>
                    <input
                      type="text"
                      value={f.model}
                      onChange={(e) => updateField(role, { model: e.target.value })}
                      placeholder={
                        s.effective_model ||
                        (role === "embed" ? "例如：jina-embeddings-v5-text-small" : "继承默认模型")
                      }
                      className="w-full rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3 py-1.5 font-mono text-xs outline-none focus:border-[var(--accent-primary)]"
                    />
                  </div>
                  <div>
                    <label className="mb-1 block text-[11px] text-[var(--text-secondary)]">
                      API Key {s.api_key_preview ? `(${s.api_key_preview})` : ""}
                    </label>
                    <input
                      type="password"
                      value={f.api_key}
                      onChange={(e) =>
                        updateField(role, { api_key: e.target.value, clear_api_key: false })
                      }
                      placeholder={s.effective_has_api_key ? "留空保持现有/默认密钥" : "粘贴独立 Key"}
                      className="w-full rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3 py-1.5 font-mono text-xs outline-none focus:border-[var(--accent-primary)]"
                    />
                  </div>
                </div>
              </div>

              {probe ? (
                <div
                  className={`mt-3 flex items-start gap-2 rounded-xl border px-3 py-2 text-xs ${
                    probe.ok
                      ? "border-teal-200 bg-[var(--accent-soft)] text-teal-950"
                      : "border-red-200 bg-[var(--danger-bg)] text-red-800"
                  }`}
                >
                  {probe.ok ? (
                    <CheckCircle2 className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[var(--accent-primary)]" />
                  ) : (
                    <AlertCircle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[var(--danger)]" />
                  )}
                  <span>
                    {probe.message}（{probe.latency_ms}ms）
                  </span>
                </div>
              ) : null}

              <div className="mt-3 flex items-center justify-between border-t border-[var(--border-hairline)] pt-2.5 text-[11px] text-[var(--text-muted)]">
                <span className="truncate font-mono">
                  生效：{s.effective_model || "未配置"}
                </span>
                <button
                  type="button"
                  disabled={probingRole === role}
                  onClick={() => void handleProbe(role)}
                  className="inline-flex shrink-0 items-center gap-1 rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2.5 py-1 text-xs font-medium text-[var(--text-secondary)] hover:bg-[var(--bg-subtle)]"
                >
                  {probingRole === role ? (
                    <Loader2 className="h-3 w-3 animate-spin" />
                  ) : (
                    <Play className="h-3 w-3 text-[var(--accent-primary)]" />
                  )}
                  <span>测试连通</span>
                </button>
              </div>
            </div>
          );
        })}
      </div>
    </form>
  );
}
