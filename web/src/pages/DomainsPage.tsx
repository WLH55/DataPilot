import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import {
  AlertTriangle,
  Database,
  History,
  Plus,
  RefreshCw,
  RotateCcw,
  ShieldAlert,
  Wifi,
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
  Textarea,
} from "@/components/ui/primitives";
import { api } from "@/lib/api";
import type { DatasourceItem, DatasourceTestResult, DomainSummary, WarehouseEngine } from "@/lib/types";
import { formatDateTime, splitListInput } from "@/lib/utils";

export function DomainsPage() {
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const { domains, setSelectedDomainCode, notify, notifyError } = useGovernance();

  const [domainModalOpen, setDomainModalOpen] = useState(false);
  const [editingDomain, setEditingDomain] = useState<DomainSummary | null>(null);
  const [domCode, setDomCode] = useState("");
  const [domName, setDomName] = useState("");
  const [domDesc, setDomDesc] = useState("");
  const [domSynonyms, setDomSynonyms] = useState("");

  const [historyDomain, setHistoryDomain] = useState<DomainSummary | null>(null);

  const [dsModalOpen, setDsModalOpen] = useState(false);
  const [editingDs, setEditingDs] = useState<DatasourceItem | null>(null);
  const [dsCode, setDsCode] = useState("");
  const [dsName, setDsName] = useState("");
  const [dsEngine, setDsEngine] = useState<WarehouseEngine>("doris");
  const [dsHost, setDsHost] = useState("");
  const [dsPort, setDsPort] = useState("9030");
  const [dsDb, setDsDb] = useState("");
  const [dsUser, setDsUser] = useState("");
  const [dsPassword, setDsPassword] = useState("");
  const [dsTimeout, setDsTimeout] = useState("30");
  const [dsTestResults, setDsTestResults] = useState<Record<string, DatasourceTestResult>>({});

  const datasourcesQuery = useQuery({
    queryKey: ["datasources"],
    queryFn: api.listDatasources,
  });

  const driftQuery = useQuery({
    queryKey: ["drift-issues", "open"],
    queryFn: () => api.listDriftIssues(undefined, false),
  });

  const releasesQuery = useQuery({
    queryKey: ["releases", historyDomain?.code],
    queryFn: () => api.listReleases(historyDomain!.code),
    enabled: Boolean(historyDomain),
  });

  const saveDomainMut = useMutation({
    mutationFn: () =>
      api.upsertAsset("domain", {
        code: domCode.trim() || undefined,
        name: domName.trim(),
        description: domDesc.trim(),
        synonyms: splitListInput(domSynonyms),
        table_refs: editingDomain?.table_refs ?? [],
      }),
    onSuccess: (saved) => {
      void queryClient.invalidateQueries({ queryKey: ["domains"] });
      setSelectedDomainCode(saved.asset_key);
      setDomainModalOpen(false);
      notify("emerald", `报表模块 '${saved.asset_key}' 已保存`);
    },
    onError: (err) => notifyError(err),
  });

  const rollbackMut = useMutation({
    mutationFn: ({ code, version }: { code: string; version: number }) =>
      api.rollbackDomain(code, version),
    onSuccess: (snap) => {
      void queryClient.invalidateQueries({ queryKey: ["domains"] });
      void queryClient.invalidateQueries({ queryKey: ["releases", snap.domain_code] });
      notify("emerald", `模块 '${snap.domain_code}' 已 0 秒回滚至 v${snap.version}`);
    },
    onError: (err) => notifyError(err),
  });

  const saveDsMut = useMutation({
    mutationFn: () =>
      api.upsertDatasource({
        code: dsCode.trim(),
        name: dsName.trim(),
        engine: dsEngine,
        host: dsHost.trim(),
        port: Number(dsPort),
        database_name: dsDb.trim(),
        username: dsUser.trim(),
        password: editingDs && dsPassword === "" ? null : dsPassword,
        options: dsTimeout.trim() ? { query_timeout_sec: Number(dsTimeout) } : {},
      }),
    onSuccess: (saved) => {
      void queryClient.invalidateQueries({ queryKey: ["datasources"] });
      setDsModalOpen(false);
      notify("emerald", `数据源 '${saved.code}' 已保存（密码已加密落库）`);
    },
    onError: (err) => notifyError(err),
  });

  const testDsMut = useMutation({
    mutationFn: (code: string) => api.testDatasource(code),
    onSuccess: (res) => {
      setDsTestResults((prev) => ({ ...prev, [res.code]: res }));
      notify(res.ok ? "emerald" : "rose", res.message);
    },
    onError: (err) => notifyError(err),
  });

  const toggleDsMut = useMutation({
    mutationFn: ({ code, enable }: { code: string; enable: boolean }) =>
      api.toggleDatasource(code, enable),
    onSuccess: (saved) => {
      void queryClient.invalidateQueries({ queryKey: ["datasources"] });
      notify("indigo", `数据源 '${saved.code}' 已${saved.status === "active" ? "启用" : "停用"}`);
    },
    onError: (err) => notifyError(err),
  });

  const patrolMut = useMutation({
    mutationFn: () => api.patrolDrift({}),
    onSuccess: (report) => {
      void queryClient.invalidateQueries({ queryKey: ["drift-issues"] });
      void queryClient.invalidateQueries({ queryKey: ["domains"] });
      notify(
        report.opened_issues.length > 0 ? "amber" : "emerald",
        `漂移巡检完成：扫描 ${report.checked_tables} 张表，新发现红灯 ${report.opened_issues.length} 条，恢复绿灯 ${report.resolved_count} 条`,
      );
    },
    onError: (err) => notifyError(err),
  });

  const openCreateDomain = () => {
    setEditingDomain(null);
    setDomCode("");
    setDomName("");
    setDomDesc("");
    setDomSynonyms("");
    setDomainModalOpen(true);
  };

  const openEditDomain = (dom: DomainSummary) => {
    setEditingDomain(dom);
    setDomCode(dom.code);
    setDomName(dom.name);
    setDomDesc(dom.description);
    setDomSynonyms(dom.synonyms.join(", "));
    setDomainModalOpen(true);
  };

  const openCreateDs = () => {
    setEditingDs(null);
    setDsCode("");
    setDsName("");
    setDsEngine("doris");
    setDsHost("");
    setDsPort("9030");
    setDsDb("");
    setDsUser("");
    setDsPassword("");
    setDsTimeout("30");
    setDsModalOpen(true);
  };

  const openEditDs = (ds: DatasourceItem) => {
    setEditingDs(ds);
    setDsCode(ds.code);
    setDsName(ds.name);
    setDsEngine(ds.engine);
    setDsHost(ds.host);
    setDsPort(String(ds.port));
    setDsDb(ds.database_name);
    setDsUser(ds.username);
    setDsPassword("");
    setDsTimeout(String(ds.options.query_timeout_sec ?? (ds.engine === "doris" ? 30 : 15)));
    setDsModalOpen(true);
  };

  const openDrifts = driftQuery.data ?? [];
  const datasources = datasourcesQuery.data ?? [];

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-xl font-semibold text-slate-900">1. 报表模块大盘与数据源</h1>
          <p className="mt-0.5 text-sm text-slate-500">
            管理业务模块围栏、查看当前生效版本包与 0 秒回滚，并维护只读 Doris / MySQL 数据源。
          </p>
        </div>
        <div className="flex flex-wrap gap-2">
          <Button variant="outline" onClick={() => patrolMut.mutate()} disabled={patrolMut.isPending}>
            <RefreshCw className="h-4 w-4" />
            <span>{patrolMut.isPending ? "巡检中..." : "立即巡检改表漂移"}</span>
          </Button>
          <Button variant="outline" onClick={openCreateDs}>
            <Database className="h-4 w-4" />
            <span>新增数据源</span>
          </Button>
          <Button onClick={openCreateDomain}>
            <Plus className="h-4 w-4" />
            <span>新建报表模块</span>
          </Button>
        </div>
      </div>

      {/* Domain Cards */}
      {domains.length === 0 ? (
        <Card className="p-8 text-center">
          <p className="text-sm text-slate-600">还没有报表模块。先点击右上角「新建报表模块」或配置数据源并同步表。</p>
        </Card>
      ) : (
        <div className="grid gap-4 md:grid-cols-2 lg:grid-cols-3">
          {domains.map((dom) => (
            <Card key={dom.code} className="flex flex-col justify-between p-5">
              <div className="space-y-3">
                <div className="flex items-start justify-between gap-2">
                  <div>
                    <div className="text-base font-semibold text-slate-900">{dom.name}</div>
                    <div className="font-mono text-xs text-slate-500">{dom.code}</div>
                  </div>
                  <div className="flex items-center gap-1.5">
                    <Badge tone={dom.active_version ? "emerald" : "amber"}>
                      {dom.active_version ? `生效 v${dom.active_version}` : "未发布"}
                    </Badge>
                    {dom.open_drift_count > 0 && (
                      <Badge tone="rose">漂移 {dom.open_drift_count}</Badge>
                    )}
                  </div>
                </div>

                {dom.description && <p className="text-xs text-slate-600">{dom.description}</p>}

                <div className="flex flex-wrap gap-1.5 text-xs">
                  <Badge tone="slate">表 {dom.asset_counts.table}</Badge>
                  <Badge tone="slate">列 {dom.asset_counts.column}</Badge>
                  <Badge tone="slate">关联 {dom.asset_counts.join}</Badge>
                  <Badge tone="indigo">指标 {dom.asset_counts.metric}</Badge>
                  <Badge tone="slate">规则 {dom.asset_counts.rule}</Badge>
                  <Badge tone="slate">案例 {dom.asset_counts.verified_query}</Badge>
                  {dom.pending_proposal_count > 0 && (
                    <Badge tone="amber">待审提议 {dom.pending_proposal_count}</Badge>
                  )}
                </div>

                <div className="text-[11px] text-slate-400">
                  更新于 {formatDateTime(dom.updated_at)} · {dom.updated_by}
                </div>
              </div>

              <div className="mt-4 flex flex-wrap gap-2 border-t border-slate-100 pt-3">
                <Button
                  size="sm"
                  onClick={() => {
                    setSelectedDomainCode(dom.code);
                    navigate("/tables");
                  }}
                >
                  进入配置
                </Button>
                <Button size="sm" variant="outline" onClick={() => setHistoryDomain(dom)}>
                  <History className="h-3.5 w-3.5" />
                  <span>版本/回滚</span>
                </Button>
                <Button size="sm" variant="ghost" onClick={() => openEditDomain(dom)}>
                  编辑
                </Button>
              </div>
            </Card>
          ))}
        </div>
      )}

      {/* Datasources Panel */}
      <Card className="p-5">
        <div className="mb-3 flex items-center justify-between">
          <div>
            <h2 className="text-base font-semibold text-slate-900">只读数仓数据源（Doris / MySQL）</h2>
            <p className="text-xs text-slate-500">密码使用 MultiFernet 加密落库，界面与接口永不回显明文密码。</p>
          </div>
          <Button size="sm" variant="outline" onClick={openCreateDs}>
            <Plus className="h-3.5 w-3.5" />
            <span>新增数据源</span>
          </Button>
        </div>

        {datasources.length === 0 ? (
          <div className="rounded-lg border border-dashed border-slate-200 py-6 text-center text-xs text-slate-500">
            暂未配置数据源
          </div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-left text-xs">
              <thead>
                <tr className="border-b border-slate-200 text-slate-500">
                  <th className="py-2 pr-3 font-medium">代号 / 名称</th>
                  <th className="py-2 pr-3 font-medium">引擎</th>
                  <th className="py-2 pr-3 font-medium">连接地址</th>
                  <th className="py-2 pr-3 font-medium">状态</th>
                  <th className="py-2 pr-3 font-medium">连通测试</th>
                  <th className="py-2 text-right font-medium">操作</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {datasources.map((ds) => {
                  const testRes = dsTestResults[ds.code];
                  return (
                    <tr key={ds.code}>
                      <td className="py-2.5 pr-3">
                        <div className="font-medium text-slate-900">{ds.name}</div>
                        <div className="font-mono text-[11px] text-slate-500">{ds.code}</div>
                      </td>
                      <td className="py-2.5 pr-3">
                        <Badge tone="indigo">{ds.engine.toUpperCase()}</Badge>
                      </td>
                      <td className="py-2.5 pr-3 font-mono text-slate-700">
                        {ds.username}@{ds.host}:{ds.port}/{ds.database_name}
                      </td>
                      <td className="py-2.5 pr-3">
                        <Badge tone={ds.status === "active" ? "emerald" : "slate"}>
                          {ds.status === "active" ? "启用" : "停用"}
                        </Badge>
                      </td>
                      <td className="py-2.5 pr-3">
                        {testRes ? (
                          <Badge tone={testRes.ok ? "emerald" : "rose"}>
                            {testRes.ok ? `通 (${testRes.elapsed_ms}ms)` : "失败"}
                          </Badge>
                        ) : (
                          <span className="text-slate-400">未测试</span>
                        )}
                      </td>
                      <td className="py-2.5 text-right">
                        <div className="inline-flex gap-1.5">
                          <Button
                            size="sm"
                            variant="outline"
                            onClick={() => testDsMut.mutate(ds.code)}
                            disabled={testDsMut.isPending}
                          >
                            <Wifi className="h-3.5 w-3.5" />
                            <span>测试连接</span>
                          </Button>
                          <Button size="sm" variant="ghost" onClick={() => openEditDs(ds)}>
                            编辑
                          </Button>
                          <Button
                            size="sm"
                            variant="ghost"
                            onClick={() =>
                              toggleDsMut.mutate({ code: ds.code, enable: ds.status !== "active" })
                            }
                          >
                            {ds.status === "active" ? "停用" : "启用"}
                          </Button>
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </Card>

      {/* Open Drift Issues */}
      <Card className="p-5">
        <div className="mb-3 flex items-center gap-2">
          <ShieldAlert className="h-4 w-4 text-rose-600" />
          <h2 className="text-base font-semibold text-slate-900">
            未解决改表漂移红灯（{openDrifts.length}）
          </h2>
        </div>
        {openDrifts.length === 0 ? (
          <div className="text-xs text-emerald-700">所有已发布表与列结构指纹一致，当前零红灯告警。</div>
        ) : (
          <div className="divide-y divide-slate-100 rounded-lg border border-rose-200 bg-rose-50/40">
            {openDrifts.map((issue) => (
              <div key={issue.id} className="flex items-start justify-between gap-3 px-3.5 py-2.5 text-xs">
                <div>
                  <div className="flex items-center gap-2 font-medium text-rose-900">
                    <AlertTriangle className="h-3.5 w-3.5 text-rose-600" />
                    <span>
                      {issue.asset_type} | {issue.asset_key}
                    </span>
                    <Badge tone="rose">{issue.drift_kind}</Badge>
                  </div>
                  <div className="mt-1 text-slate-700">{issue.detail}</div>
                </div>
                <div className="shrink-0 text-[11px] text-slate-500">
                  {formatDateTime(issue.detected_at)}
                </div>
              </div>
            ))}
          </div>
        )}
      </Card>

      {/* Create/Edit Domain Modal */}
      <Modal
        open={domainModalOpen}
        title={editingDomain ? `编辑模块：${editingDomain.code}` : "新建报表模块"}
        onClose={() => setDomainModalOpen(false)}
      >
        <div className="space-y-4">
          <div className="grid gap-3 sm:grid-cols-2">
            <FieldLabel label="模块中文名 *">
              <Input value={domName} onChange={(e) => setDomName(e.target.value)} placeholder="如：实时投放看板" />
            </FieldLabel>
            <FieldLabel label="英文代号 code" hint={editingDomain ? "不可变更" : "留空则自动生成"}>
              <Input
                value={domCode}
                onChange={(e) => setDomCode(e.target.value)}
                disabled={Boolean(editingDomain)}
                placeholder="如：realtime（可留空）"
              />
            </FieldLabel>
          </div>
          <FieldLabel label="同义词（逗号分隔）">
            <Input
              value={domSynonyms}
              onChange={(e) => setDomSynonyms(e.target.value)}
              placeholder="实时看板, 买量日报"
            />
          </FieldLabel>
          <FieldLabel label="模块说明">
            <Textarea rows={2} value={domDesc} onChange={(e) => setDomDesc(e.target.value)} />
          </FieldLabel>
          <div className="flex justify-end gap-2">
            <Button variant="outline" onClick={() => setDomainModalOpen(false)}>
              取消
            </Button>
            <Button onClick={() => saveDomainMut.mutate()} disabled={!domName.trim() || saveDomainMut.isPending}>
              {saveDomainMut.isPending ? "保存中..." : "保存模块"}
            </Button>
          </div>
        </div>
      </Modal>

      {/* Release History & 0-Second Rollback Modal */}
      <Modal
        open={Boolean(historyDomain)}
        title={`版本历史与 0 秒回滚：${historyDomain?.name ?? ""}`}
        onClose={() => setHistoryDomain(null)}
      >
        <div className="space-y-3">
          {releasesQuery.isLoading ? (
            <div className="py-4 text-center text-sm text-slate-500">加载发布历史...</div>
          ) : (releasesQuery.data ?? []).length === 0 ? (
            <AlertBanner tone="amber" title="该模块尚未发布过正式版本包，请先到第 6 步「体检发布与演练」执行首次发布。" />
          ) : (
            <div className="divide-y divide-slate-100 rounded-lg border border-slate-200">
              {(releasesQuery.data ?? []).map((rel) => (
                <div key={rel.release_id} className="flex items-center justify-between px-4 py-3 text-xs">
                  <div>
                    <div className="flex items-center gap-2 font-semibold text-slate-900">
                      <span>版本 v{rel.version}</span>
                      {rel.is_active && <Badge tone="emerald">当前生效</Badge>}
                    </div>
                    <div className="mt-0.5 text-slate-500">
                      发布人 {rel.published_by} · {formatDateTime(rel.published_at)}
                    </div>
                  </div>
                  {!rel.is_active && historyDomain && (
                    <Button
                      size="sm"
                      variant="outline"
                      onClick={() =>
                        rollbackMut.mutate({ code: historyDomain.code, version: rel.version })
                      }
                      disabled={rollbackMut.isPending}
                    >
                      <RotateCcw className="h-3.5 w-3.5" />
                      <span>0 秒回滚到此版</span>
                    </Button>
                  )}
                </div>
              ))}
            </div>
          )}
        </div>
      </Modal>

      {/* Create/Edit Datasource Modal */}
      <Modal
        open={dsModalOpen}
        title={editingDs ? `编辑数据源：${editingDs.code}` : "新增只读数仓数据源"}
        onClose={() => setDsModalOpen(false)}
      >
        <div className="space-y-3">
          <div className="grid gap-3 sm:grid-cols-2">
            <FieldLabel label="数据源代号 code *">
              <Input
                value={dsCode}
                onChange={(e) => setDsCode(e.target.value)}
                disabled={Boolean(editingDs)}
                placeholder="如：doris_main"
              />
            </FieldLabel>
            <FieldLabel label="显示名称 *">
              <Input value={dsName} onChange={(e) => setDsName(e.target.value)} placeholder="如：生产 Doris 只读" />
            </FieldLabel>
            <FieldLabel label="引擎类型">
              <Select
                value={dsEngine}
                onChange={(e) => {
                  const nextEngine = e.target.value as WarehouseEngine;
                  setDsEngine(nextEngine);
                  if (!editingDs && (dsPort === "9030" || dsPort === "3306" || dsPort === "")) {
                    setDsPort(nextEngine === "doris" ? "9030" : "3306");
                  }
                }}
              >
                <option value="doris">Apache Doris</option>
                <option value="mysql">MySQL</option>
              </Select>
            </FieldLabel>
            <FieldLabel label="默认库名 *">
              <Input
                value={dsDb}
                onChange={(e) => setDsDb(e.target.value)}
                placeholder="如：analytics_dw"
              />
            </FieldLabel>
            <FieldLabel label="Host *">
              <Input
                value={dsHost}
                onChange={(e) => setDsHost(e.target.value)}
                placeholder="如：127.0.0.1"
              />
            </FieldLabel>
            <FieldLabel label="Port *">
              <Input
                type="number"
                value={dsPort}
                onChange={(e) => setDsPort(e.target.value)}
                placeholder={dsEngine === "doris" ? "9030" : "3306"}
              />
            </FieldLabel>
            <FieldLabel label="只读账号 *">
              <Input
                value={dsUser}
                onChange={(e) => setDsUser(e.target.value)}
                placeholder="如：readonly_user"
              />
            </FieldLabel>
            <FieldLabel
              label="只读密码"
              hint={editingDs ? "留空则保留原加密密码" : "Doris root 无密可留空"}
            >
              <Input
                type="password"
                value={dsPassword}
                onChange={(e) => setDsPassword(e.target.value)}
                placeholder={editingDs ? "留空不修改密码" : "输入只读密码"}
              />
            </FieldLabel>
            <FieldLabel label="单次查询超时（秒）">
              <Input type="number" value={dsTimeout} onChange={(e) => setDsTimeout(e.target.value)} />
            </FieldLabel>
          </div>
          <div className="flex justify-end gap-2 pt-2">
            <Button variant="outline" onClick={() => setDsModalOpen(false)}>
              取消
            </Button>
            <Button
              onClick={() => saveDsMut.mutate()}
              disabled={
                !dsCode.trim() ||
                !dsName.trim() ||
                !dsHost.trim() ||
                !dsDb.trim() ||
                !dsUser.trim() ||
                saveDsMut.isPending
              }
            >
              {saveDsMut.isPending ? "保存中..." : "加密并保存"}
            </Button>
          </div>
        </div>
      </Modal>
    </div>
  );
}
