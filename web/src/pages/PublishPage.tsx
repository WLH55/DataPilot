import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  CheckCircle2,
  Download,
  Flame,
  Inbox,
  Play,
  Rocket,
  RotateCcw,
  Search,
  ShieldCheck,
  Sparkles,
  Upload,
} from "lucide-react";
import { useGovernance } from "@/components/Layout";
import {
  AlertBanner,
  Badge,
  Button,
  Card,
  FieldLabel,
  Input,
  Modal,
  Select,
  TabsBar,
  Textarea,
} from "@/components/ui/primitives";
import { api } from "@/lib/api";
import type {
  GuardedQueryResult,
  GuardrailDecision,
  LintReport,
  ProposalItem,
  ProposalType,
  RetrievalResult,
  SmokePreviewReport,
  YamlImportResponse,
} from "@/lib/types";
import { formatDateTime } from "@/lib/utils";

type TabId = "publish" | "yaml" | "proposals" | "playground";

function parseRlsText(raw: string): Record<string, string[]> {
  const out: Record<string, string[]> = {};
  for (const line of raw.split(/[\n;]/)) {
    const trimmed = line.trim();
    const eqIdx = trimmed.indexOf("=");
    if (!trimmed || eqIdx <= 0) continue;
    const key = trimmed.slice(0, eqIdx).trim();
    const vals = trimmed.slice(eqIdx + 1);
    const list = vals
      .split(",")
      .map((v) => v.trim())
      .filter(Boolean);
    if (key && list.length > 0) {
      out[key] = Array.from(new Set([...(out[key] ?? []), ...list]));
    }
  }
  return out;
}

export function PublishPage() {
  const queryClient = useQueryClient();
  const { selectedDomain, selectedDomainCode, notify, notifyError } = useGovernance();
  const [tab, setTab] = useState<TabId>("publish");

  // Tab 1: Lint & Publish
  const [lintReport, setLintReport] = useState<LintReport | null>(null);
  const [smokeReport, setSmokeReport] = useState<SmokePreviewReport | null>(null);

  // Tab 2: YAML
  const [yamlText, setYamlText] = useState("");
  const [yamlPreview, setYamlPreview] = useState<YamlImportResponse | null>(null);

  // Tab 3: Proposal Inbox
  const [proposalScopeFilter, setProposalScopeFilter] = useState<"domain_and_global" | "all">(
    "domain_and_global",
  );
  const [reviewingProp, setReviewingProp] = useState<ProposalItem | null>(null);
  const [reviewPayloadJson, setReviewPayloadJson] = useState("");
  const [reviewNote, setReviewNote] = useState("");

  // Tab 4: Playground
  const [searchText, setSearchText] = useState("");
  const [retrieveRes, setRetrieveRes] = useState<RetrievalResult | null>(null);
  const [sqlText, setSqlText] = useState("");
  const [rlsInput, setRlsInput] = useState("");
  const [rlsBypass, setRlsBypass] = useState(false);
  const [checkRes, setCheckRes] = useState<{ dialect: string; decision: GuardrailDecision } | null>(null);
  const [runRes, setRunRes] = useState<GuardedQueryResult | null>(null);

  // Clear domain-scoped transient reports when switching active domain
  useEffect(() => {
    setLintReport(null);
    setSmokeReport(null);
    setCheckRes(null);
    setRunRes(null);
    setRetrieveRes(null);
  }, [selectedDomainCode]);

  // Propose from Yellow-Lane Modal
  const [proposeOpen, setProposeOpen] = useState(false);
  const [propType, setPropType] = useState<ProposalType>("verified_query");
  const [propTitle, setPropTitle] = useState("");
  const [propRationale, setPropRationale] = useState("");
  const [propPayloadJson, setPropPayloadJson] = useState("");

  const releasesQuery = useQuery({
    queryKey: ["releases", selectedDomainCode],
    queryFn: () => api.listReleases(selectedDomainCode),
    enabled: Boolean(selectedDomainCode),
  });

  const proposalsQuery = useQuery({
    queryKey: ["proposals"],
    queryFn: () => api.listProposals(),
  });

  const lintMut = useMutation({
    mutationFn: () => api.lintDomain(selectedDomainCode),
    onSuccess: (res) => {
      setLintReport(res);
      notify(
        res.ok ? "emerald" : "rose",
        res.ok
          ? `4 项静态体检通过（告警 ${res.warning_count} 条）`
          : `静态体检拦截：发现 ${res.error_count} 个阻断错误`,
      );
    },
    onError: (err) => notifyError(err),
  });

  const smokeMut = useMutation({
    mutationFn: () => api.smokePreview(selectedDomainCode),
    onSuccess: (res) => setSmokeReport(res),
    onError: (err) => notifyError(err),
  });

  const publishMut = useMutation({
    mutationFn: () => api.publishDomain(selectedDomainCode),
    onSuccess: (snap) => {
      void queryClient.invalidateQueries({ queryKey: ["domains"] });
      void queryClient.invalidateQueries({ queryKey: ["releases", selectedDomainCode] });
      const embStatus = snap.embedding_sync?.status ?? "skipped";
      notify("emerald", `模块 '${snap.domain_code}' 发布成功！当前生效版本 v${snap.version}（向量状态：${embStatus}）`);
    },
    onError: (err) => notifyError(err),
  });

  const rollbackMut = useMutation({
    mutationFn: (version: number) => api.rollbackDomain(selectedDomainCode, version),
    onSuccess: (snap) => {
      void queryClient.invalidateQueries({ queryKey: ["domains"] });
      void queryClient.invalidateQueries({ queryKey: ["releases", selectedDomainCode] });
      notify("emerald", `已 0 秒回滚至版本 v${snap.version}`);
    },
    onError: (err) => notifyError(err),
  });

  const syncEmbMut = useMutation({
    mutationFn: (force: boolean) => api.syncEmbeddings(selectedDomainCode || null, force),
    onSuccess: (res) => notify("emerald", `向量同步完成，共处理 ${res.results.length} 个模块`),
    onError: (err) => notifyError(err),
  });

  const exportYamlMut = useMutation({
    mutationFn: () => api.exportYaml(selectedDomainCode, false),
    onSuccess: (res) => {
      setYamlText(res.yaml_text);
      notify("indigo", `已导出模块 '${res.domain_code}' YAML，可复制或编辑后重新预览导入`);
    },
    onError: (err) => notifyError(err),
  });

  const importYamlMut = useMutation({
    mutationFn: (preview: boolean) => api.importYaml(yamlText, preview),
    onSuccess: (res) => {
      setYamlPreview(res);
      if (!res.preview) {
        void queryClient.invalidateQueries();
        notify("emerald", `YAML 导入落库完成：新增 ${res.created_count}，更新 ${res.updated_count}`);
      } else {
        notify("indigo", `YAML 差异预览完成：预计新增 ${res.created_count}，更新 ${res.updated_count}`);
      }
    },
    onError: (err) => notifyError(err),
  });

  const approvePropMut = useMutation({
    mutationFn: () => {
      if (!reviewingProp) throw new Error("未选择提议");
      const parsed = JSON.parse(reviewPayloadJson) as Record<string, unknown>;
      return api.approveProposal(reviewingProp.id, {
        override_payload: parsed,
        review_note: reviewNote.trim() || null,
      });
    },
    onSuccess: (res) => {
      void queryClient.invalidateQueries({ queryKey: ["proposals"] });
      void queryClient.invalidateQueries({ queryKey: ["assets"] });
      void queryClient.invalidateQueries({ queryKey: ["domains"] });
      setReviewingProp(null);
      notify(
        "emerald",
        `提议 #${res.proposal.id} 已采纳并写入编辑区 (${res.asset.asset_key})，请体检发布上线`,
      );
    },
    onError: (err) => notifyError(err),
  });

  const rejectPropMut = useMutation({
    mutationFn: (id: number) => api.rejectProposal(id, reviewNote.trim() || null),
    onSuccess: (res) => {
      void queryClient.invalidateQueries({ queryKey: ["proposals"] });
      void queryClient.invalidateQueries({ queryKey: ["domains"] });
      setReviewingProp(null);
      notify("amber", `提议 #${res.id} 已驳回`);
    },
    onError: (err) => notifyError(err),
  });

  const retrieveMut = useMutation({
    mutationFn: () => api.playgroundRetrieve(searchText, selectedDomainCode || null),
    onSuccess: (res) => setRetrieveRes(res),
    onError: (err) => notifyError(err),
  });

  const checkSqlMut = useMutation({
    mutationFn: () =>
      api.playgroundCheckSql({
        domain_code: selectedDomainCode,
        sql: sqlText,
        rls_filters: parseRlsText(rlsInput),
        rls_bypass: rlsBypass,
      }),
    onSuccess: (res) => {
      setCheckRes(res);
      setRunRes(null);
    },
    onError: (err) => notifyError(err),
  });

  const runSqlMut = useMutation({
    mutationFn: () =>
      api.playgroundRunSql({
        domain_code: selectedDomainCode,
        sql: sqlText,
        rls_filters: parseRlsText(rlsInput),
        rls_bypass: rlsBypass,
        max_rows: 100,
      }),
    onSuccess: (res) => {
      setRunRes(res);
      setCheckRes(null);
    },
    onError: (err) => notifyError(err),
  });

  const submitPropMut = useMutation({
    mutationFn: () => {
      const parsed = JSON.parse(propPayloadJson) as Record<string, unknown>;
      return api.createProposal({
        domain_code: selectedDomainCode || null,
        proposal_type: propType,
        title: propTitle.trim(),
        payload: parsed,
        source_sql: sqlText.trim() || null,
        rationale: propRationale.trim() || null,
      });
    },
    onSuccess: (created) => {
      void queryClient.invalidateQueries({ queryKey: ["proposals"] });
      void queryClient.invalidateQueries({ queryKey: ["domains"] });
      setProposeOpen(false);
      setTab("proposals");
      notify("emerald", `黄标探索计算已提交至「待审提议箱」(#${created.id})，等待人工审核`);
    },
    onError: (err) => notifyError(err),
  });

  const openProposeFromYellow = () => {
    setPropType("verified_query");
    setPropTitle("探索 SQL 沉淀候选");
    setPropRationale(runRes?.yellow_reasons.join("；") || "黄标探索结果经业务核对准确，申请转正");
    setPropPayloadJson(
      JSON.stringify(
        {
          domain_code: selectedDomainCode,
          question: searchText.trim() || "请补充对应中文业务问题",
          sql: sqlText.trim(),
          note: "由演练台黄标探索计算提议沉淀",
        },
        null,
        2,
      ),
    );
    setProposeOpen(true);
  };

  const visibleProposals = (proposalsQuery.data ?? []).filter((p) => {
    if (proposalScopeFilter === "all" || !selectedDomainCode) return true;
    return p.domain_code === null || p.domain_code === selectedDomainCode;
  });
  const pendingCount = visibleProposals.filter((p) => p.status === "pending").length;

  return (
    <div className="space-y-5">
      <div>
        <h1 className="text-xl font-semibold text-slate-900">6. 体检发布、YAML、提议箱与护栏演练台</h1>
        <p className="mt-0.5 text-sm text-slate-500">
          发布前 4 项静态体检与冒烟预览、0 秒回滚、YAML 增量同步、黄标提议审核，以及在线验证检索与 SQL 护栏。
        </p>
      </div>

      <TabsBar
        active={tab}
        onChange={setTab}
        tabs={[
          { id: "publish", label: "体检与认证发布" },
          { id: "yaml", label: "YAML 导入导出" },
          { id: "proposals", label: "待审提议箱", badge: pendingCount },
          { id: "playground", label: "检索 & SQL 护栏演练台" },
        ]}
      />

      {/* TAB 1: LINT & PUBLISH */}
      {tab === "publish" && (
        <div className="space-y-4">
          <Card className="p-5">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div>
                <div className="text-sm font-semibold text-slate-900">
                  当前模块：{selectedDomain ? `${selectedDomain.name} (${selectedDomain.code})` : "未选择"}
                </div>
                <div className="mt-0.5 text-xs text-slate-500">
                  整模块原样打包成不可变快照，线上零断服，支持随时 0 秒一键回滚。
                </div>
              </div>
              <div className="flex flex-wrap gap-2">
                <Button variant="outline" onClick={() => lintMut.mutate()} disabled={!selectedDomainCode || lintMut.isPending}>
                  <CheckCircle2 className="h-4 w-4" />
                  <span>4 项静态体检</span>
                </Button>
                <Button variant="outline" onClick={() => smokeMut.mutate()} disabled={!selectedDomainCode || smokeMut.isPending}>
                  <Flame className="h-4 w-4" />
                  <span>改动指标冒烟</span>
                </Button>
                <Button variant="outline" onClick={() => syncEmbMut.mutate(false)} disabled={!selectedDomainCode || syncEmbMut.isPending}>
                  <Sparkles className="h-4 w-4" />
                  <span>增量刷向量</span>
                </Button>
                <Button onClick={() => publishMut.mutate()} disabled={!selectedDomainCode || publishMut.isPending}>
                  <Rocket className="h-4 w-4" />
                  <span>{publishMut.isPending ? "发布中..." : "认证发布新版本"}</span>
                </Button>
              </div>
            </div>

            {lintReport && (
              <div className="mt-4 space-y-2 border-t border-slate-100 pt-4">
                <div className="flex items-center gap-2 text-xs font-semibold">
                  <span>体检结果：</span>
                  <Badge tone={lintReport.ok ? "emerald" : "rose"}>
                    {lintReport.ok ? "通过" : `阻断 (${lintReport.error_count} 错误)`}
                  </Badge>
                  <Badge tone="amber">警告 {lintReport.warning_count}</Badge>
                </div>
                {lintReport.issues.map((iss, idx) => (
                  <div
                    key={idx}
                    className={`rounded-lg border px-3 py-2 text-xs ${
                      iss.severity === "error"
                        ? "border-rose-200 bg-rose-50 text-rose-800"
                        : "border-amber-200 bg-amber-50 text-amber-900"
                    }`}
                  >
                    <span className="font-mono font-semibold">
                      [{iss.category}] {iss.asset_type}|{iss.asset_key}
                    </span>
                    ：{iss.message}
                  </div>
                ))}
              </div>
            )}

            {smokeReport && (
              <div className="mt-4 grid gap-2.5 border-t border-slate-100 pt-4 sm:grid-cols-3">
                {smokeReport.items.map((item, idx) => (
                  <div
                    key={`${item.metric_code}:${item.table_ref ?? idx}`}
                    className="rounded-lg border border-slate-200 bg-slate-50 p-3 text-xs"
                  >
                    <div className="font-semibold text-slate-900">{item.metric_name}</div>
                    <div className="mt-1 text-base font-bold text-indigo-700">
                      {item.value !== null && item.value !== undefined ? String(item.value) : "-"} {item.unit ?? ""}
                    </div>
                    <div className="text-[11px] text-slate-500">
                      {item.partition_date ?? "-"} · 状态 {item.status}
                    </div>
                  </div>
                ))}
              </div>
            )}
          </Card>

          <Card className="p-5">
            <h2 className="mb-3 text-sm font-semibold text-slate-900">发布版本历史与 0 秒回滚</h2>
            {(releasesQuery.data ?? []).length === 0 ? (
              <div className="text-xs text-slate-500">该模块尚未发布版本。</div>
            ) : (
              <div className="divide-y divide-slate-100 rounded-lg border border-slate-200">
                {(releasesQuery.data ?? []).map((rel) => (
                  <div key={rel.release_id} className="flex items-center justify-between px-4 py-3 text-xs">
                    <div>
                      <span className="font-semibold text-slate-900">版本 v{rel.version}</span>
                      {rel.is_active && <Badge tone="emerald" className="ml-2">当前生效</Badge>}
                      <div className="mt-0.5 text-slate-500">
                        发布人 {rel.published_by} · {formatDateTime(rel.published_at)}
                      </div>
                    </div>
                    {!rel.is_active && (
                      <Button
                        size="sm"
                        variant="outline"
                        onClick={() => rollbackMut.mutate(rel.version)}
                        disabled={rollbackMut.isPending}
                      >
                        <RotateCcw className="h-3.5 w-3.5" />
                        <span>0 秒回滚</span>
                      </Button>
                    )}
                  </div>
                ))}
              </div>
            )}
          </Card>
        </div>
      )}

      {/* TAB 2: YAML */}
      {tab === "yaml" && (
        <Card className="space-y-4 p-5">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="text-sm font-semibold text-slate-900">YAML 整包增量导入 / 导出</div>
            <div className="flex flex-wrap gap-2">
              <Button
                variant="outline"
                onClick={() => exportYamlMut.mutate()}
                disabled={!selectedDomainCode || exportYamlMut.isPending}
              >
                <Download className="h-4 w-4" />
                <span>导出当前模块 YAML</span>
              </Button>
              <Button
                variant="outline"
                onClick={() => importYamlMut.mutate(true)}
                disabled={!yamlText.trim() || importYamlMut.isPending}
              >
                <Upload className="h-4 w-4" />
                <span>第 1 步：预览导入差异</span>
              </Button>
              <Button
                onClick={() => importYamlMut.mutate(false)}
                disabled={!yamlPreview?.preview || importYamlMut.isPending}
              >
                <span>第 2 步：确认导入落库</span>
              </Button>
            </div>
          </div>

          <Textarea
            rows={12}
            value={yamlText}
            onChange={(e) => {
              setYamlText(e.target.value);
              setYamlPreview(null);
            }}
            placeholder="在此粘贴语义资产 YAML，或先点击「导出当前模块 YAML」..."
            className="font-mono text-xs"
          />

          {yamlPreview && (
            <div className="rounded-xl border border-indigo-200 bg-indigo-50/40 p-3.5 text-xs">
              <div className="font-semibold text-indigo-950">
                {yamlPreview.preview ? "差异预览（未写库）" : "已落库"}：新增 {yamlPreview.created_count} · 更新{" "}
                {yamlPreview.updated_count} · 状态变化 {yamlPreview.status_change_count} · 无变化{" "}
                {yamlPreview.unchanged_count}
              </div>
              {yamlPreview.created.length > 0 && (
                <div className="mt-1.5 text-emerald-800">
                  新增：{yamlPreview.created.map((c) => `${c.asset_type}|${c.asset_key}`).join("、")}
                </div>
              )}
              {yamlPreview.updated.length > 0 && (
                <div className="mt-1 text-indigo-800">
                  更新：{yamlPreview.updated.map((u) => `${u.asset_key}(${u.changed_fields.join(",")})`).join("、")}
                </div>
              )}
            </div>
          )}
        </Card>
      )}

      {/* TAB 3: PROPOSAL INBOX */}
      {tab === "proposals" && (
        <Card className="space-y-3 p-5">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <Inbox className="h-4 w-4 text-indigo-600" />
              <h2 className="text-sm font-semibold text-slate-900">
                黄标探索计算待审提议箱（单次纠偏绝不直接改线上语义层）
              </h2>
            </div>
            <div className="flex gap-1.5">
              <Button
                size="sm"
                variant={proposalScopeFilter === "domain_and_global" ? "primary" : "outline"}
                onClick={() => setProposalScopeFilter("domain_and_global")}
              >
                当前模块 + 全局
              </Button>
              <Button
                size="sm"
                variant={proposalScopeFilter === "all" ? "primary" : "outline"}
                onClick={() => setProposalScopeFilter("all")}
              >
                全部模块
              </Button>
            </div>
          </div>

          {visibleProposals.length === 0 ? (
            <div className="py-8 text-center text-xs text-slate-500">
              暂无提议记录。你可以在「检索 & SQL 护栏演练台」跑出黄标探索结果后一键提议沉淀。
            </div>
          ) : (
            <div className="space-y-3">
              {visibleProposals.map((prop) => (
                <div key={prop.id} className="rounded-xl border border-slate-200 p-4 text-xs">
                  <div className="flex flex-wrap items-start justify-between gap-2">
                    <div>
                      <div className="flex items-center gap-2">
                        <span className="text-sm font-semibold text-slate-900">
                          #{prop.id} {prop.title}
                        </span>
                        <Badge tone="indigo">{prop.proposal_type}</Badge>
                        <Badge
                          tone={
                            prop.status === "pending"
                              ? "amber"
                              : prop.status === "approved"
                                ? "emerald"
                                : "rose"
                          }
                        >
                          {prop.status}
                        </Badge>
                      </div>
                      <div className="mt-1 text-slate-500">
                        提议人 {prop.proposed_by} · {formatDateTime(prop.created_at)}
                        {prop.applied_asset_key && ` · 已写入 ${prop.applied_asset_key}`}
                      </div>
                    </div>
                    {prop.status === "pending" && (
                      <Button
                        size="sm"
                        onClick={() => {
                          setReviewingProp(prop);
                          setReviewPayloadJson(JSON.stringify(prop.payload, null, 2));
                          setReviewNote("");
                        }}
                      >
                        审核处理
                      </Button>
                    )}
                  </div>
                  {prop.rationale && <div className="mt-2 text-slate-700">理由：{prop.rationale}</div>}
                  {prop.source_sql && (
                    <pre className="mt-2 overflow-x-auto rounded-lg bg-slate-50 p-2 font-mono text-[11px] text-slate-700">
                      {prop.source_sql}
                    </pre>
                  )}
                </div>
              ))}
            </div>
          )}
        </Card>
      )}

      {/* TAB 4: RETRIEVAL & SQL GUARDRAIL PLAYGROUND */}
      {tab === "playground" && (
        <div className="space-y-5">
          {/* Retrieval */}
          <Card className="space-y-3 p-5">
            <div className="flex items-center gap-2 text-sm font-semibold text-slate-900">
              <Search className="h-4 w-4 text-indigo-600" />
              <span>混合检索试查（BM25 + pgvector + 编码字典 + 局部路网）</span>
            </div>
            <div className="flex gap-2">
              <Input
                value={searchText}
                onChange={(e) => setSearchText(e.target.value)}
                placeholder="输入中文业务问题，如：昨天美区视频广告消耗多少？"
              />
              <Button
                onClick={() => retrieveMut.mutate()}
                disabled={!searchText.trim() || retrieveMut.isPending}
              >
                {retrieveMut.isPending ? "检索中..." : "执行检索"}
              </Button>
            </div>

            {retrieveRes && (
              <div className="space-y-3 rounded-xl border border-slate-200 bg-slate-50/70 p-3.5 text-xs">
                <div className="flex flex-wrap items-center gap-2">
                  <Badge tone={retrieveRes.status === "ok" ? "emerald" : "amber"}>
                    状态：{retrieveRes.status}
                  </Badge>
                  <Badge tone="indigo">模式：{retrieveRes.retrieval_mode}</Badge>
                  {retrieveRes.domain && (
                    <Badge tone="slate">
                      命中模块：{retrieveRes.domain.name} ({retrieveRes.domain.code}) v
                      {retrieveRes.release_version ?? "-"}
                    </Badge>
                  )}
                </div>

                {retrieveRes.warnings.length > 0 && (
                  <AlertBanner tone="amber" title="检索提示" issues={retrieveRes.warnings} />
                )}

                {retrieveRes.blocked_assets.length > 0 && (
                  <AlertBanner
                    tone="rose"
                    title="已隔离漂移资产"
                    issues={retrieveRes.blocked_assets.map(
                      (b) =>
                        `[${String(b.asset_type)}] ${String(b.asset_key)}：${String(b.detail ?? b.drift_kind ?? "")}`,
                    )}
                  />
                )}

                {retrieveRes.clarification_candidates.length > 0 && (
                  <div className="rounded-lg border border-amber-200 bg-amber-50/70 p-2.5">
                    <div className="font-semibold text-amber-900">候选模块（请先明确归属模块）</div>
                    <ul className="mt-1 space-y-0.5 text-amber-800">
                      {retrieveRes.clarification_candidates.map((c) => (
                        <li key={c.domain_code}>
                          · {c.name} ({c.domain_code}) · 相关度 {c.score.toFixed(3)}
                        </li>
                      ))}
                    </ul>
                  </div>
                )}

                <div className="grid gap-3 pt-1 sm:grid-cols-2 lg:grid-cols-3">
                  <div>
                    <div className="font-semibold text-slate-700">命中指标 ({retrieveRes.metrics.length})</div>
                    <ul className="mt-1 space-y-0.5 text-slate-600">
                      {retrieveRes.metrics.map((m, i) => (
                        <li key={i}>· {String(m.name)} ({String(m.code)})</li>
                      ))}
                    </ul>
                  </div>
                  <div>
                    <div className="font-semibold text-slate-700">命中数据表 ({retrieveRes.tables.length})</div>
                    <ul className="mt-1 space-y-0.5 text-slate-600">
                      {retrieveRes.tables.map((t, i) => (
                        <li key={i}>
                          · {String(t.table.name)}
                          {t.table.table_fqn ? ` (${String(t.table.table_fqn)})` : ""}
                        </li>
                      ))}
                    </ul>
                  </div>
                  <div>
                    <div className="font-semibold text-slate-700">命中规则 ({retrieveRes.rules.length})</div>
                    <ul className="mt-1 space-y-1 text-slate-600">
                      {retrieveRes.rules.map((r, i) => (
                        <li key={i}>
                          <div>· {String(r.name)} ({String(r.code)})</div>
                          {r.description ? (
                            <div className="line-clamp-2 pl-2 text-[11px] text-slate-500">
                              {String(r.description)}
                            </div>
                          ) : null}
                        </li>
                      ))}
                    </ul>
                  </div>
                  <div>
                    <div className="font-semibold text-slate-700">局部关联边 ({retrieveRes.joins.length})</div>
                    <ul className="mt-1 space-y-1 text-slate-600">
                      {retrieveRes.joins.map((j, i) => (
                        <li key={i}>
                          <div className="break-all">
                            · {String(j.left_table_ref)} → {String(j.right_table_ref)} (
                            {String(j.cardinality)})
                          </div>
                          {j.note ? (
                            <div className="pl-2 text-[11px] text-slate-500">{String(j.note)}</div>
                          ) : null}
                        </li>
                      ))}
                    </ul>
                  </div>
                  <div>
                    <div className="font-semibold text-slate-700">
                      命中编码字典 ({retrieveRes.value_anchors.length})
                    </div>
                    <ul className="mt-1 space-y-0.5 text-slate-600">
                      {retrieveRes.value_anchors.map((a, i) => (
                        <li key={i}>
                          · {String(a.label)} → {String(a.column_name)}={String(a.raw_value)}
                        </li>
                      ))}
                    </ul>
                  </div>
                  <div>
                    <div className="font-semibold text-slate-700">
                      命中黄金案例 ({retrieveRes.verified_queries.length})
                    </div>
                    <ul className="mt-1 space-y-0.5 text-slate-600">
                      {retrieveRes.verified_queries.map((q, i) => (
                        <li key={i}>· {String(q.question)} ({String(q.code)})</li>
                      ))}
                    </ul>
                  </div>
                </div>
              </div>
            )}
          </Card>

          {/* Guarded SQL */}
          <Card className="space-y-3 p-5">
            <div className="flex items-center gap-2 text-sm font-semibold text-slate-900">
              <ShieldCheck className="h-4 w-4 text-indigo-600" />
              <span>SQL 护栏检查 & 实库试跑（强制经 SafeQueryExecutor，最多 100 行）</span>
            </div>

            <Textarea
              rows={5}
              value={sqlText}
              onChange={(e) => setSqlText(e.target.value)}
              placeholder="SELECT stat_date, SUM(cost_micros)/1000000.0 AS ad_spend FROM tianji_bi.ads_google_ads_realtime_daily WHERE stat_date = '2026-12-26' GROUP BY stat_date"
              className="font-mono text-xs"
            />

            <div className="grid gap-3 sm:grid-cols-2">
              <FieldLabel label="模拟行权限 RLS（每行或分号分隔：维度=值1,值2）" hint="如 country=US,JP">
                <Textarea
                  rows={2}
                  value={rlsInput}
                  onChange={(e) => setRlsInput(e.target.value)}
                  placeholder={"country=US,CA\nproject_id=5"}
                  className="font-mono text-xs"
                />
              </FieldLabel>
              <div className="flex items-end gap-4 pb-1.5">
                <label className="inline-flex cursor-pointer items-center gap-2 text-xs text-slate-700">
                  <input
                    type="checkbox"
                    checked={rlsBypass}
                    onChange={(e) => setRlsBypass(e.target.checked)}
                  />
                  <span>管理员调试跳过 RLS（rls_bypass）</span>
                </label>
              </div>
            </div>

            <div className="flex flex-wrap gap-2">
              <Button
                variant="outline"
                onClick={() => checkSqlMut.mutate()}
                disabled={!selectedDomainCode || !sqlText.trim() || checkSqlMut.isPending}
              >
                <ShieldCheck className="h-4 w-4" />
                <span>仅检查 AST 护栏</span>
              </Button>
              <Button
                onClick={() => runSqlMut.mutate()}
                disabled={!selectedDomainCode || !sqlText.trim() || runSqlMut.isPending}
              >
                <Play className="h-4 w-4" />
                <span>{runSqlMut.isPending ? "执行中..." : "过护栏并实库试跑"}</span>
              </Button>
            </div>

            {checkRes && (
              <div className="space-y-2 rounded-xl border border-slate-200 bg-slate-50 p-3.5 text-xs">
                <div className="flex items-center gap-2">
                  <Badge tone={checkRes.decision.passed ? "emerald" : "rose"}>
                    {checkRes.decision.passed ? "AST 护栏放行" : "AST 护栏拦截"}
                  </Badge>
                  <Badge tone={checkRes.decision.lane === "green" ? "emerald" : "amber"}>
                    {checkRes.decision.lane === "green" ? "绿标 · 官方认证口径" : "黄标 · 探索计算"}
                  </Badge>
                  <span className="text-slate-500">方言：{checkRes.dialect}</span>
                </div>
                {checkRes.decision.violations.map((v, i) => (
                  <AlertBanner key={i} tone="rose" title={`[${v.gate}/${v.code}] ${v.message}`} />
                ))}
                {checkRes.decision.rewritten_sql && (
                  <pre className="overflow-x-auto rounded-lg bg-white p-2.5 font-mono text-[11px] text-slate-800">
                    {checkRes.decision.rewritten_sql}
                  </pre>
                )}
              </div>
            )}

            {runRes && (
              <div className="space-y-3 rounded-xl border border-slate-200 bg-slate-50/70 p-4 text-xs">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex flex-wrap items-center gap-2">
                    <Badge tone={runRes.status === "ok" ? "emerald" : "rose"}>
                      状态：{runRes.status}
                    </Badge>
                    <Badge tone={runRes.lane === "green" ? "emerald" : "amber"}>
                      {runRes.lane === "green" ? "绿标 · 官方认证口径" : "黄标 · 探索计算（未认证）"}
                    </Badge>
                    {runRes.cost_check && (
                      <Badge tone={runRes.cost_check.passed ? "indigo" : "rose"}>
                        EXPLAIN 分区命中：{runRes.cost_check.max_hit_partitions ?? "-"}
                      </Badge>
                    )}
                    <span className="text-slate-500">返回 {runRes.row_count} 行</span>
                  </div>

                  {runRes.status === "ok" && runRes.lane === "yellow" && (
                    <Button size="sm" onClick={openProposeFromYellow}>
                      <Sparkles className="h-3.5 w-3.5" />
                      <span>一键提议沉淀进语义层</span>
                    </Button>
                  )}
                </div>

                {runRes.yellow_reasons.length > 0 && (
                  <AlertBanner tone="amber" title="黄标探索计算提示" issues={runRes.yellow_reasons} />
                )}

                {runRes.violations.map((v, i) => (
                  <AlertBanner key={i} tone="rose" title={`[${v.gate}/${v.code}] ${v.message}`} />
                ))}
                {runRes.cost_check && !runRes.cost_check.passed && runRes.cost_check.reason && (
                  <AlertBanner tone="rose" title={runRes.cost_check.reason} />
                )}
                {runRes.error_message && <AlertBanner tone="rose" title={runRes.error_message} />}

                {runRes.freshness_notices.length > 0 && (
                  <AlertBanner
                    tone="indigo"
                    title="数据新鲜度与回溯期提醒"
                    issues={runRes.freshness_notices.map((n) => n.message)}
                  />
                )}

                {runRes.columns.length > 0 && (
                  <div className="overflow-x-auto rounded-lg border border-slate-200 bg-white">
                    <table className="w-full text-left text-xs">
                      <thead>
                        <tr className="border-b border-slate-200 bg-slate-50 text-slate-600">
                          {runRes.columns.map((col) => (
                            <th key={col.key} className="px-3 py-2 font-medium">
                              <div>{col.display_name}</div>
                              <div className="mt-0.5 flex items-center gap-1 text-[10px] font-normal text-slate-400">
                                <span className="font-mono">{col.key}</span>
                                <span
                                  className={
                                    col.lane === "green" ? "text-emerald-600" : "text-amber-600"
                                  }
                                >
                                  {col.lane === "green" ? "●认证" : "●探索"}
                                </span>
                              </div>
                            </th>
                          ))}
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-slate-100">
                        {runRes.display_rows.map((row, rIdx) => (
                          <tr key={rIdx}>
                            {runRes.columns.map((col) => (
                              <td key={col.key} className="px-3 py-2 text-slate-800">
                                {row[col.key] ?? "-"}
                              </td>
                            ))}
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
              </div>
            )}
          </Card>
        </div>
      )}

      {/* Review Proposal Modal */}
      <Modal
        open={Boolean(reviewingProp)}
        title={`审核提议 #${reviewingProp?.id ?? ""}：${reviewingProp?.title ?? ""}`}
        onClose={() => setReviewingProp(null)}
      >
        <div className="space-y-3">
          <FieldLabel label="资产草稿 JSON（采纳前可微调）">
            <Textarea
              rows={10}
              value={reviewPayloadJson}
              onChange={(e) => setReviewPayloadJson(e.target.value)}
              className="font-mono text-xs"
            />
          </FieldLabel>
          <FieldLabel label="审核备注">
            <Input value={reviewNote} onChange={(e) => setReviewNote(e.target.value)} placeholder="如：口径核对一致，同意采纳" />
          </FieldLabel>
          <div className="flex justify-end gap-2 pt-2">
            <Button
              variant="danger"
              onClick={() => reviewingProp && rejectPropMut.mutate(reviewingProp.id)}
              disabled={rejectPropMut.isPending}
            >
              驳回
            </Button>
            <Button onClick={() => approvePropMut.mutate()} disabled={approvePropMut.isPending}>
              {approvePropMut.isPending ? "写入编辑区..." : "采纳写入编辑区"}
            </Button>
          </div>
        </div>
      </Modal>

      {/* Propose from Yellow-Lane Modal */}
      <Modal
        open={proposeOpen}
        title="黄标探索计算 · 一键提议沉淀"
        onClose={() => setProposeOpen(false)}
      >
        <div className="space-y-3">
          <div className="grid gap-3 sm:grid-cols-2">
            <FieldLabel label="提议资产类型">
              <Select
                value={propType}
                onChange={(e) => setPropType(e.target.value as ProposalType)}
              >
                <option value="verified_query">认证黄金 SQL 案例</option>
                <option value="metric">业务指标</option>
                <option value="rule">业务规则</option>
                <option value="join">表间关联边</option>
              </Select>
            </FieldLabel>
            <FieldLabel label="提议标题 *">
              <Input value={propTitle} onChange={(e) => setPropTitle(e.target.value)} />
            </FieldLabel>
          </div>
          <FieldLabel label="业务理由">
            <Input value={propRationale} onChange={(e) => setPropRationale(e.target.value)} />
          </FieldLabel>
          <FieldLabel label="建议资产草稿 JSON *">
            <Textarea
              rows={8}
              value={propPayloadJson}
              onChange={(e) => setPropPayloadJson(e.target.value)}
              className="font-mono text-xs"
            />
          </FieldLabel>
          <div className="flex justify-end gap-2 pt-2">
            <Button variant="outline" onClick={() => setProposeOpen(false)}>取消</Button>
            <Button onClick={() => submitPropMut.mutate()} disabled={!propTitle.trim() || submitPropMut.isPending}>
              提交至待审提议箱
            </Button>
          </div>
        </div>
      </Modal>
    </div>
  );
}
