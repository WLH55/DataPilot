"use client";

import { useCallback, useEffect, useMemo, useState } from "react";
import {
  AlertCircle,
  AlertTriangle,
  CheckCircle2,
  Cpu,
  Edit3,
  Loader2,
  Play,
  Plus,
  RefreshCw,
  Save,
  Sparkles,
  Trash2,
  X,
} from "lucide-react";
import { FieldHint } from "@/components/admin/pickers";
import { api, ApiError } from "@/lib/api";
import type {
  LlmRoleSlot,
  ModelProbeResponse,
  ModelProfileSummary,
  ModelProfileType,
  ModelsConfigResponse,
  ModelSlotInputPayload,
} from "@/lib/types";

interface ModelsPanelProps {
  onToast: (msg: string) => void;
}

interface ProfileFormState {
  id: string | null;
  name: string;
  model_type: ModelProfileType;
  base_url: string;
  model: string;
  api_key: string;
  clear_api_key: boolean;
  timeout_sec: string;
  max_retries: string;
  description: string;
}

interface RoleBindingState {
  role_key: LlmRoleSlot;
  enabled: boolean;
  profile_id: string;
}

const EMPTY_PROFILE_FORM: ProfileFormState = {
  id: null,
  name: "",
  model_type: "chat",
  base_url: "https://openrouter.ai/api/v1",
  model: "",
  api_key: "",
  clear_api_key: false,
  timeout_sec: "",
  max_retries: "",
  description: "",
};

const ROLE_META: Record<LlmRoleSlot, { title: string; subtitle: string; badge: string }> = {
  default: {
    title: "通用默认兜底 (Default)",
    subtitle: "未单独指定的对话角色（Reasoning / Fast / Judge）自动继承此处选定的模型",
    badge: "对话模型",
  },
  reasoning: {
    title: "主脑推理 (Reasoning)",
    subtitle: "负责复杂 SQL 规划、归因拆解与深度报告撰写",
    badge: "对话模型",
  },
  fast: {
    title: "快路由与摘要 (Fast)",
    subtitle: "负责意图分级、对话摘要与轻量辅助任务",
    badge: "对话模型",
  },
  judge: {
    title: "深度报告质检 (Judge)",
    subtitle: "负责深度分析报告的独立事实与口径复核",
    badge: "对话模型",
  },
  embed: {
    title: "语义向量检索 (Embed · 显式开关)",
    subtitle: "仅可选独立向量模型（如 Jina Embeddings），严禁混用对话模型",
    badge: "向量模型",
  },
};

const ROLE_LABELS: Record<LlmRoleSlot, string> = {
  default: "默认兜底",
  reasoning: "主脑推理",
  fast: "快路由",
  judge: "质检",
  embed: "向量",
};

export function ModelsPanel({ onToast }: ModelsPanelProps) {
  const [data, setData] = useState<ModelsConfigResponse | null>(null);
  const [bindings, setBindings] = useState<Record<LlmRoleSlot, RoleBindingState> | null>(null);
  const [loading, setLoading] = useState(true);
  const [savingBindings, setSavingBindings] = useState(false);
  const [savingProfile, setSavingProfile] = useState(false);
  const [rebuilding, setRebuilding] = useState(false);
  const [probingKey, setProbingKey] = useState<string | null>(null);
  const [probeResults, setProbeResults] = useState<Record<string, ModelProbeResponse>>({});
  const [error, setError] = useState<string | null>(null);

  const [profileModalOpen, setProfileModalOpen] = useState(false);
  const [profileForm, setProfileForm] = useState<ProfileFormState>(EMPTY_PROFILE_FORM);
  const [keyInputUnlocked, setKeyInputUnlocked] = useState(false);

  const hydrate = useCallback((res: ModelsConfigResponse) => {
    setData(res);
    const next = {} as Record<LlmRoleSlot, RoleBindingState>;
    for (const s of res.slots) {
      next[s.role_key] = {
        role_key: s.role_key,
        enabled: s.enabled,
        profile_id: s.profile_id ?? "",
      };
    }
    setBindings(next);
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

  const chatProfiles = useMemo(
    () => (data?.profiles ?? []).filter((p) => p.model_type === "chat"),
    [data],
  );
  const embedProfiles = useMemo(
    () => (data?.profiles ?? []).filter((p) => p.model_type === "embedding"),
    [data],
  );

  function openCreateProfile(defaultType: ModelProfileType = "chat") {
    setProfileForm({
      ...EMPTY_PROFILE_FORM,
      model_type: defaultType,
      base_url:
        defaultType === "embedding" ? "https://api.jina.ai/v1" : "https://openrouter.ai/api/v1",
    });
    setKeyInputUnlocked(false);
    setError(null);
    setProfileModalOpen(true);
  }

  function openEditProfile(prof: ModelProfileSummary) {
    setProfileForm({
      id: prof.id,
      name: prof.name,
      model_type: prof.model_type,
      base_url: prof.base_url,
      model: prof.model,
      api_key: "",
      clear_api_key: false,
      timeout_sec: prof.timeout_sec !== null ? String(prof.timeout_sec) : "",
      max_retries: prof.max_retries !== null ? String(prof.max_retries) : "",
      description: prof.description,
    });
    setKeyInputUnlocked(false);
    setError(null);
    setProfileModalOpen(true);
  }

  async function handleSaveProfile(e: React.FormEvent<HTMLFormElement>) {
    e.preventDefault();
    setSavingProfile(true);
    setError(null);
    try {
      const payload = {
        name: profileForm.name.trim(),
        model_type: profileForm.model_type,
        base_url: profileForm.base_url.trim(),
        model: profileForm.model.trim(),
        api_key: profileForm.api_key.trim() || null,
        clear_api_key: profileForm.clear_api_key,
        timeout_sec: profileForm.timeout_sec.trim() ? Number(profileForm.timeout_sec) : null,
        max_retries: profileForm.max_retries.trim() ? Number(profileForm.max_retries) : null,
        description: profileForm.description.trim(),
      };
      if (profileForm.id) {
        const updated = await api.updateModelProfile(profileForm.id, payload);
        onToast(
          updated.bound_roles.length > 0
            ? `模型「${updated.name}」已更新并实时热重载生效。`
            : `模型「${updated.name}」已更新。`,
        );
      } else {
        const created = await api.createModelProfile(payload);
        onToast(`模型「${created.name}」已加密加入模型库。`);
      }
      setProfileModalOpen(false);
      await load();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "保存模型档案失败。");
    } finally {
      setSavingProfile(false);
    }
  }

  async function handleDeleteProfile(prof: ModelProfileSummary) {
    if (!window.confirm(`确认删除模型档案「${prof.name}」？`)) return;
    setError(null);
    try {
      await api.deleteModelProfile(prof.id);
      onToast(`模型「${prof.name}」已删除。`);
      await load();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "删除模型失败。");
    }
  }

  async function handleProbeProfile(prof: ModelProfileSummary) {
    const key = `profile:${prof.id}`;
    setProbingKey(key);
    setError(null);
    try {
      const res = await api.testModelProfile(prof.id);
      setProbeResults((prev) => ({ ...prev, [key]: res }));
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "模型连通测试失败。");
    } finally {
      setProbingKey(null);
    }
  }

  async function handleProbeRole(role: "reasoning" | "fast" | "judge" | "embed") {
    if (!bindings) return;
    const key = `role:${role}`;
    setProbingKey(key);
    setError(null);
    try {
      const b = bindings[role];
      const res = await api.testModelRole({
        role,
        profile_id: b.profile_id || null,
      });
      setProbeResults((prev) => ({ ...prev, [key]: res }));
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "角色探活失败。");
    } finally {
      setProbingKey(null);
    }
  }

  async function handleSaveBindings(e: React.FormEvent<HTMLFormElement>) {
    e.preventDefault();
    if (!bindings || !data) return;
    setSavingBindings(true);
    setError(null);
    try {
      const slotMap = Object.fromEntries(data.slots.map((s) => [s.role_key, s]));
      const payload: ModelSlotInputPayload[] = (
        ["default", "reasoning", "fast", "judge", "embed"] as LlmRoleSlot[]
      ).map((roleKey) => {
        const b = bindings[roleKey];
        const orig = slotMap[roleKey];
        // Preserve legacy inline values when no profile is bound so existing overrides stay intact.
        return {
          role_key: roleKey,
          enabled: b.enabled,
          profile_id: b.profile_id || null,
          base_url: b.profile_id ? null : (orig?.base_url ?? null),
          model: b.profile_id ? null : (orig?.model ?? null),
          timeout_sec: b.profile_id ? null : (orig?.timeout_sec ?? null),
          max_retries: b.profile_id ? null : (orig?.max_retries ?? null),
        };
      });
      const updated = await api.saveModelsConfig(payload);
      hydrate(updated);
      onToast("角色模型绑定已保存并实时热生效，无需重启后端。");
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "保存角色模型绑定失败。");
    } finally {
      setSavingBindings(false);
    }
  }

  async function handleRebuildEmbeddings() {
    setRebuilding(true);
    setError(null);
    try {
      const res = await api.rebuildSemanticEmbeddings();
      onToast(
        `向量索引重建完成（${res.model_name}, ${res.dimensions}维）：新写入 ${res.indexed} 条，跳过 ${res.skipped} 条。`,
      );
      await load();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "重建向量索引失败。");
    } finally {
      setRebuilding(false);
    }
  }

  if (loading || !data || !bindings) {
    return (
      <div className="flex items-center justify-center py-12 text-xs text-[var(--text-muted)]">
        <Loader2 className="mr-2 h-4 w-4 animate-spin text-[var(--accent-primary)]" />
        <span>正在加载模型库与角色绑定...</span>
      </div>
    );
  }

  const slotMap = Object.fromEntries(data.slots.map((s) => [s.role_key, s]));
  const profiles = data.profiles ?? [];

  return (
    <div className="space-y-6">
      {/* Header */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 className="text-base font-semibold text-[var(--text-primary)]">模型库与角色绑定</h2>
          <p className="mt-0.5 text-xs text-[var(--text-muted)]">
            先在上方「已配置模型库」集中维护对话/向量模型（API Key 经 Fernet 加密存库），再在下方按角色下拉指定生效模型并一键热切换。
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
            onClick={() => openCreateProfile("chat")}
            className="inline-flex items-center gap-1.5 rounded-xl bg-[var(--accent-primary)] px-3.5 py-1.5 text-xs font-medium text-white hover:bg-[var(--accent-hover)]"
          >
            <Plus className="h-3.5 w-3.5" />
            <span>新增模型</span>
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

      {/* Tier 1: Reusable Model Profile Pool */}
      <section className="space-y-3">
        <div className="flex items-center justify-between">
          <h3 className="text-sm font-semibold text-[var(--text-primary)]">
            1. 已配置模型库 ({profiles.length})
          </h3>
          <span className="text-[11px] text-[var(--text-muted)]">
            对话模型：{chatProfiles.length} · 向量模型：{embedProfiles.length}
          </span>
        </div>

        {profiles.length === 0 ? (
          <div className="dp-card rounded-2xl border-dashed p-8 text-center">
            <Cpu className="mx-auto h-7 w-7 text-[var(--text-muted)]" />
            <p className="mt-2 text-sm font-medium text-[var(--text-primary)]">
              模型库暂无自定义档案
            </p>
            <p className="mt-1 text-xs text-[var(--text-muted)]">
              当前系统使用 <code className="rounded bg-slate-100 px-1">.env</code>{" "}
              或旧槽位配置兜底（默认对话模型：
              <span className="font-mono">{slotMap.default?.effective_model || "未配置"}</span>
              ，向量模型：
              <span className="font-mono">{slotMap.embed?.effective_model || "未启用"}</span>
              ）。点击右上角「新增模型」即可添加 DeepSeek / OpenRouter / Jina / 本地模型并随时切换。
            </p>
          </div>
        ) : (
          <div className="grid grid-cols-1 gap-3 lg:grid-cols-2">
            {profiles.map((prof) => {
              const probeKey = `profile:${prof.id}`;
              const probe = probeResults[probeKey];
              const isChat = prof.model_type === "chat";
              return (
                <div key={prof.id} className="dp-card min-w-0 rounded-2xl p-4 text-xs">
                  <div className="flex items-start justify-between gap-2">
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="truncate text-sm font-semibold text-[var(--text-primary)]">
                          {prof.name}
                        </span>
                        <span
                          className={`rounded px-1.5 py-0.5 text-[10px] font-medium ${
                            isChat
                              ? "bg-[var(--accent-soft)] text-[var(--accent-primary)]"
                              : "bg-indigo-50 text-indigo-700"
                          }`}
                        >
                          {isChat ? "对话模型" : "向量模型"}
                        </span>
                        {prof.bound_roles.map((rk) => (
                          <span
                            key={rk}
                            className="rounded bg-teal-600/10 px-1.5 py-0.5 text-[10px] font-medium text-teal-800"
                          >
                            已绑定：{ROLE_LABELS[rk]}
                          </span>
                        ))}
                      </div>
                      <div className="mt-1 truncate font-mono text-[11px] text-[var(--text-secondary)]">
                        {prof.model} · {prof.base_url}
                      </div>
                      <div className="mt-0.5 text-[11px] text-[var(--text-muted)]">
                        Key：{prof.has_api_key ? prof.api_key_preview || "已加密保存" : "未填写"}
                        {prof.description ? ` · ${prof.description}` : ""}
                      </div>
                    </div>
                  </div>

                  {probe ? (
                    <div
                      className={`mt-2.5 flex items-start gap-1.5 rounded-xl border px-2.5 py-1.5 text-[11px] ${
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
                      <span className="break-all">
                        {probe.message}（{probe.latency_ms}ms）
                      </span>
                    </div>
                  ) : null}

                  <div className="mt-3 flex flex-wrap items-center gap-2 border-t border-[var(--border-hairline)] pt-2.5">
                    <button
                      type="button"
                      disabled={probingKey === probeKey}
                      onClick={() => void handleProbeProfile(prof)}
                      className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2.5 py-1 text-[11px] font-medium text-[var(--text-secondary)] hover:bg-[var(--bg-subtle)]"
                    >
                      {probingKey === probeKey ? (
                        <Loader2 className="h-3 w-3 animate-spin" />
                      ) : (
                        <Play className="h-3 w-3 text-[var(--accent-primary)]" />
                      )}
                      <span>测试连通</span>
                    </button>
                    <button
                      type="button"
                      onClick={() => openEditProfile(prof)}
                      className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-2.5 py-1 text-[11px] font-medium text-[var(--text-secondary)] hover:bg-[var(--bg-subtle)]"
                    >
                      <Edit3 className="h-3 w-3" />
                      <span>编辑</span>
                    </button>
                    <button
                      type="button"
                      onClick={() => void handleDeleteProfile(prof)}
                      className="ml-auto inline-flex items-center gap-1 rounded-lg border border-red-200 bg-white px-2.5 py-1 text-[11px] font-medium text-[var(--danger)] hover:bg-red-50"
                    >
                      <Trash2 className="h-3 w-3" />
                      <span>删除</span>
                    </button>
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </section>

      {/* Tier 2: 5-Role Binding Form */}
      <form onSubmit={handleSaveBindings} autoComplete="off" className="space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h3 className="text-sm font-semibold text-[var(--text-primary)]">
            2. 指定各角色当前生效的模型
          </h3>
          <button
            type="submit"
            disabled={savingBindings}
            className="inline-flex items-center gap-1.5 rounded-xl bg-[var(--accent-primary)] px-4 py-1.5 text-xs font-medium text-white hover:bg-[var(--accent-hover)] disabled:opacity-60"
          >
            {savingBindings ? (
              <Loader2 className="h-3.5 w-3.5 animate-spin" />
            ) : (
              <Save className="h-3.5 w-3.5" />
            )}
            <span>保存生效配置并热切换</span>
          </button>
        </div>

        <div className="grid grid-cols-1 gap-3 lg:grid-cols-2">
          {(["default", "reasoning", "fast", "judge", "embed"] as LlmRoleSlot[]).map((roleKey) => {
            const s = slotMap[roleKey];
            const b = bindings[roleKey];
            const options = roleKey === "embed" ? embedProfiles : chatProfiles;
            const probeKey = `role:${roleKey}`;
            const probe = probeResults[probeKey];

            return (
              <div
                key={roleKey}
                className={`dp-card min-w-0 rounded-2xl p-4 text-xs ${
                  roleKey === "default" ? "lg:col-span-2" : ""
                }`}
              >
                <div className="mb-2.5 flex flex-wrap items-start justify-between gap-2">
                  <div>
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="text-sm font-semibold text-[var(--text-primary)]">
                        {ROLE_META[roleKey].title}
                      </span>
                      <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[10px] text-slate-600">
                        仅限{ROLE_META[roleKey].badge}
                      </span>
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
                      {ROLE_META[roleKey].subtitle}
                    </p>
                  </div>
                  {roleKey === "embed" ? (
                    <label className="flex shrink-0 items-center gap-1.5 text-xs font-medium text-[var(--text-secondary)]">
                      <input
                        type="checkbox"
                        checked={b.enabled}
                        onChange={(e) =>
                          setBindings((prev) =>
                            prev
                              ? { ...prev, embed: { ...prev.embed, enabled: e.target.checked } }
                              : prev,
                          )
                        }
                      />
                      <span>开启向量检索</span>
                    </label>
                  ) : null}
                </div>

                <div className="flex flex-wrap items-center gap-2">
                  <select
                    aria-label={`绑定 ${ROLE_META[roleKey].title}`}
                    value={b.profile_id}
                    onChange={(e) =>
                      setBindings((prev) =>
                        prev
                          ? {
                              ...prev,
                              [roleKey]: { ...prev[roleKey], profile_id: e.target.value },
                            }
                          : prev,
                      )
                    }
                    className="min-w-[220px] flex-1 rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3 py-2 text-xs outline-none focus:border-[var(--accent-primary)]"
                  >
                    <option value="">
                      {roleKey === "default"
                        ? "使用 .env 兜底配置"
                        : roleKey === "embed"
                          ? "使用 .env 向量兜底（或关闭）"
                          : "继承默认兜底 (Default)"}
                    </option>
                    {options.map((p) => (
                      <option key={p.id} value={p.id}>
                        {p.name} — {p.model}
                      </option>
                    ))}
                  </select>
                  {roleKey !== "default" ? (
                    <button
                      type="button"
                      disabled={probingKey === probeKey}
                      onClick={() => void handleProbeRole(roleKey)}
                      className="inline-flex shrink-0 items-center gap-1 rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-surface)] px-3 py-2 text-xs font-medium text-[var(--text-secondary)] hover:bg-[var(--bg-subtle)]"
                    >
                      {probingKey === probeKey ? (
                        <Loader2 className="h-3.5 w-3.5 animate-spin" />
                      ) : (
                        <Play className="h-3.5 w-3.5 text-[var(--accent-primary)]" />
                      )}
                      <span>测试</span>
                    </button>
                  ) : null}
                </div>

                <div className="mt-2 text-[11px] text-[var(--text-muted)]">
                  当前生效：<span className="font-mono text-[var(--text-primary)]">{s.effective_model || "未配置"}</span>
                  <span className="ml-2">
                    （来源：
                    {s.bound_profile_name
                      ? `模型库「${s.bound_profile_name}」`
                      : s.source === "db"
                        ? "数据库旧配置"
                        : s.source === "env"
                          ? ".env 兜底"
                          : "未配置"}
                    ）
                  </span>
                </div>

                {probe ? (
                  <div
                    className={`mt-2 flex items-start gap-1.5 rounded-xl border px-2.5 py-1.5 text-[11px] ${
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
                    <span className="break-all">
                      {probe.message}（{probe.latency_ms}ms）
                    </span>
                  </div>
                ) : null}
              </div>
            );
          })}
        </div>
      </form>

      {/* Create / Edit Model Profile Modal with strict browser anti-autofill */}
      {profileModalOpen ? (
        <div
          role="dialog"
          aria-modal="true"
          aria-label={profileForm.id ? "编辑模型档案" : "新增模型档案"}
          className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/35 p-4"
          onClick={() => setProfileModalOpen(false)}
        >
          <form
            onSubmit={handleSaveProfile}
            autoComplete="off"
            data-lpignore="true"
            onClick={(e) => e.stopPropagation()}
            className="dp-popover max-h-[90vh] w-full max-w-lg space-y-3 overflow-y-auto rounded-2xl p-5 text-xs"
          >
            <div className="flex items-center justify-between border-b border-[var(--border-hairline)] pb-2.5">
              <h3 className="text-sm font-semibold">
                {profileForm.id ? "编辑模型档案" : "新增模型到模型库"}
              </h3>
              <button type="button" onClick={() => setProfileModalOpen(false)}>
                <X className="h-4 w-4" />
              </button>
            </div>

            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <div>
                <FieldHint
                  label="配置名称（唯一）"
                  hint="便于在角色下拉中快速识别"
                  htmlFor="prof-name-input"
                />
                <input
                  id="prof-name-input"
                  name="dp_profile_display_name"
                  type="text"
                  required
                  autoComplete="off"
                  value={profileForm.name}
                  onChange={(e) => setProfileForm((f) => ({ ...f, name: e.target.value }))}
                  placeholder="例如：DeepSeek-V3 主力"
                  className="mt-1 w-full rounded-xl border border-[var(--border-hairline)] px-3 py-2 text-xs outline-none focus:border-[var(--accent-primary)]"
                />
              </div>
              <div>
                <FieldHint
                  label="模型类型"
                  hint="对话与向量模型严格隔离，防误绑"
                  htmlFor="prof-type-select"
                />
                <select
                  id="prof-type-select"
                  value={profileForm.model_type}
                  onChange={(e) => {
                    const nextType = e.target.value as ModelProfileType;
                    setProfileForm((f) => ({ ...f, model_type: nextType }));
                  }}
                  className="mt-1 w-full rounded-xl border border-[var(--border-hairline)] px-3 py-2 text-xs outline-none focus:border-[var(--accent-primary)]"
                >
                  <option value="chat">对话模型 (chat)</option>
                  <option value="embedding">向量模型 (embedding)</option>
                </select>
              </div>
            </div>

            <div>
              <FieldHint
                label="Base URL（兼容 OpenAI 接口地址）"
                htmlFor="prof-baseurl-input"
              />
              <input
                id="prof-baseurl-input"
                name="dp_llm_endpoint_url"
                type="text"
                required
                autoComplete="off"
                value={profileForm.base_url}
                onChange={(e) => setProfileForm((f) => ({ ...f, base_url: e.target.value }))}
                placeholder="https://api.deepseek.com/v1"
                className="mt-1 w-full rounded-xl border border-[var(--border-hairline)] px-3 py-2 font-mono text-xs outline-none focus:border-[var(--accent-primary)]"
              />
            </div>

            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <div>
                <FieldHint
                  label="模型标识 (Model ID)"
                  htmlFor="prof-model-input"
                />
                <input
                  id="prof-model-input"
                  name="dp_llm_model_identifier"
                  type="text"
                  required
                  autoComplete="off"
                  spellCheck={false}
                  value={profileForm.model}
                  onChange={(e) => setProfileForm((f) => ({ ...f, model: e.target.value }))}
                  placeholder={
                    profileForm.model_type === "embedding"
                      ? "jina-embeddings-v5-text-small"
                      : "deepseek-chat"
                  }
                  className="mt-1 w-full rounded-xl border border-[var(--border-hairline)] px-3 py-2 font-mono text-xs outline-none focus:border-[var(--accent-primary)]"
                />
              </div>
              <div>
                <FieldHint
                  label={profileForm.id ? "API Key（留空保持不变）" : "API Key"}
                  htmlFor="prof-apikey-input"
                />
                <input
                  id="prof-apikey-input"
                  name="dp_llm_secret_token"
                  type="password"
                  autoComplete="new-password"
                  data-1p-ignore="true"
                  data-lpignore="true"
                  readOnly={!keyInputUnlocked}
                  onFocus={() => setKeyInputUnlocked(true)}
                  value={profileForm.api_key}
                  onChange={(e) =>
                    setProfileForm((f) => ({
                      ...f,
                      api_key: e.target.value,
                      clear_api_key: false,
                    }))
                  }
                  placeholder={profileForm.id ? "留空保持现有密钥" : "点击输入 API Key"}
                  className="mt-1 w-full rounded-xl border border-[var(--border-hairline)] px-3 py-2 font-mono text-xs outline-none focus:border-[var(--accent-primary)]"
                />
              </div>
            </div>

            <div className="grid grid-cols-2 gap-3">
              <div>
                <FieldHint label="超时秒数" optional htmlFor="prof-timeout-input" />
                <input
                  id="prof-timeout-input"
                  type="number"
                  min={1}
                  max={600}
                  value={profileForm.timeout_sec}
                  onChange={(e) => setProfileForm((f) => ({ ...f, timeout_sec: e.target.value }))}
                  placeholder="默认继承全局"
                  className="mt-1 w-full rounded-xl border border-[var(--border-hairline)] px-3 py-1.5 font-mono text-xs"
                />
              </div>
              <div>
                <FieldHint label="重试次数" optional htmlFor="prof-retries-input" />
                <input
                  id="prof-retries-input"
                  type="number"
                  min={0}
                  max={10}
                  value={profileForm.max_retries}
                  onChange={(e) => setProfileForm((f) => ({ ...f, max_retries: e.target.value }))}
                  placeholder="默认继承全局"
                  className="mt-1 w-full rounded-xl border border-[var(--border-hairline)] px-3 py-1.5 font-mono text-xs"
                />
              </div>
            </div>

            <div>
              <FieldHint label="备注说明" optional htmlFor="prof-desc-input" />
              <input
                id="prof-desc-input"
                type="text"
                autoComplete="off"
                value={profileForm.description}
                onChange={(e) => setProfileForm((f) => ({ ...f, description: e.target.value }))}
                placeholder="例如：生产低延迟、免费限流慎用等"
                className="mt-1 w-full rounded-xl border border-[var(--border-hairline)] px-3 py-1.5 text-xs"
              />
            </div>

            <div className="flex justify-end gap-2 border-t border-[var(--border-hairline)] pt-3">
              <button
                type="button"
                onClick={() => setProfileModalOpen(false)}
                className="rounded-xl border border-[var(--border-hairline)] px-3.5 py-1.5"
              >
                取消
              </button>
              <button
                type="submit"
                disabled={savingProfile}
                className="inline-flex items-center gap-1.5 rounded-xl bg-[var(--accent-primary)] px-4 py-1.5 font-medium text-white disabled:opacity-60"
              >
                {savingProfile ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : null}
                <span>{profileForm.id ? "保存修改" : "添加至模型库"}</span>
              </button>
            </div>
          </form>
        </div>
      ) : null}
    </div>
  );
}
