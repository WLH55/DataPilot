import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Plus } from "lucide-react";
import { useGovernance } from "@/components/Layout";
import {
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
import type { StoredAsset } from "@/lib/types";
import { splitListInput } from "@/lib/utils";

type SubTab = "rules" | "anchors" | "queries";

export function RulesPage() {
  const queryClient = useQueryClient();
  const { selectedDomain, selectedDomainCode, notify, notifyError } = useGovernance();
  const [tab, setTab] = useState<SubTab>("rules");

  // Rule modal
  const [ruleOpen, setRuleOpen] = useState(false);
  const [ruleEditing, setRuleEditing] = useState(false);
  const [rCode, setRCode] = useState("");
  const [rName, setRName] = useState("");
  const [rSynonyms, setRSynonyms] = useState("");
  const [rDesc, setRDesc] = useState("");
  const [rSql, setRSql] = useState("");
  const [rBoundTables, setRBoundTables] = useState("");
  const [rBoundMetrics, setRBoundMetrics] = useState("");

  // Value Anchor modal
  const [vaOpen, setVaOpen] = useState(false);
  const [vaTable, setVaTable] = useState("");
  const [vaCol, setVaCol] = useState("");
  const [vaRaw, setVaRaw] = useState("");
  const [vaLabel, setVaLabel] = useState("");
  const [vaSynonyms, setVaSynonyms] = useState("");

  // Verified Query modal
  const [vqOpen, setVqOpen] = useState(false);
  const [vqEditing, setVqEditing] = useState(false);
  const [vqCode, setVqCode] = useState("");
  const [vqQuestion, setVqQuestion] = useState("");
  const [vqSql, setVqSql] = useState("");
  const [vqNote, setVqNote] = useState("");

  const rulesQuery = useQuery({
    queryKey: ["assets", "rule", selectedDomainCode, { includeDisabled: true }],
    queryFn: () =>
      api.listAssets({ asset_type: "rule", domain_code: selectedDomainCode, include_disabled: true }),
    enabled: Boolean(selectedDomainCode),
  });

  const anchorsQuery = useQuery({
    queryKey: ["assets", "value_anchor", { includeDisabled: true }],
    queryFn: () => api.listAssets({ asset_type: "value_anchor", include_disabled: true }),
  });

  const vqQuery = useQuery({
    queryKey: ["assets", "verified_query", selectedDomainCode, { includeDisabled: true }],
    queryFn: () =>
      api.listAssets({
        asset_type: "verified_query",
        domain_code: selectedDomainCode,
        include_disabled: true,
      }),
    enabled: Boolean(selectedDomainCode),
  });

  const tablesQuery = useQuery({
    queryKey: ["assets", "table", { includeDisabled: false }],
    queryFn: () => api.listAssets({ asset_type: "table", include_disabled: false }),
  });

  const vaColsQuery = useQuery({
    queryKey: ["assets", "column", vaTable, { includeDisabled: false }],
    queryFn: () => api.listAssets({ asset_type: "column", table_ref: vaTable, include_disabled: false }),
    enabled: Boolean(vaTable),
  });

  const saveRuleMut = useMutation({
    mutationFn: () =>
      api.upsertAsset("rule", {
        domain_code: selectedDomainCode,
        code: rCode.trim() || undefined,
        name: rName.trim(),
        synonyms: splitListInput(rSynonyms),
        description: rDesc.trim(),
        sql_condition: rSql.trim() || null,
        bound_table_refs: splitListInput(rBoundTables),
        bound_metric_codes: splitListInput(rBoundMetrics),
      }),
    onSuccess: (saved) => {
      void queryClient.invalidateQueries({ queryKey: ["assets", "rule"] });
      void queryClient.invalidateQueries({ queryKey: ["domains"] });
      setRuleOpen(false);
      notify("emerald", `业务规则 '${String(saved.content.name)}' (${String(saved.content.code)}) 已保存`);
    },
    onError: (err) => notifyError(err),
  });

  const saveVaMut = useMutation({
    mutationFn: () =>
      api.upsertAsset("value_anchor", {
        table_ref: vaTable,
        column_name: vaCol,
        raw_value: vaRaw,
        label: vaLabel.trim(),
        synonyms: splitListInput(vaSynonyms),
      }),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["assets", "value_anchor"] });
      void queryClient.invalidateQueries({ queryKey: ["domains"] });
      setVaOpen(false);
      notify("emerald", "编码翻译映射已保存");
    },
    onError: (err) => notifyError(err),
  });

  const saveVqMut = useMutation({
    mutationFn: () =>
      api.upsertAsset("verified_query", {
        domain_code: selectedDomainCode,
        code: vqCode.trim() || undefined,
        question: vqQuestion.trim(),
        sql: vqSql.trim(),
        note: vqNote.trim(),
      }),
    onSuccess: (saved) => {
      void queryClient.invalidateQueries({ queryKey: ["assets", "verified_query"] });
      void queryClient.invalidateQueries({ queryKey: ["domains"] });
      setVqOpen(false);
      notify("emerald", `黄金 SQL 案例 (${String(saved.content.code)}) 已保存`);
    },
    onError: (err) => notifyError(err),
  });

  const toggleMut = useMutation({
    mutationFn: (item: StoredAsset) =>
      item.status === "active"
        ? api.disableAsset(item.asset_type, item.asset_key)
        : api.enableAsset(item.asset_type, item.asset_key),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["assets"] });
      notify("indigo", "资产状态已更新");
    },
    onError: (err) => notifyError(err),
  });

  const domainTableSet = new Set(selectedDomain?.table_refs ?? []);
  const anchors = (anchorsQuery.data ?? []).filter(
    (a) => domainTableSet.size === 0 || (a.table_ref && domainTableSet.has(a.table_ref)),
  );
  const rules = rulesQuery.data ?? [];
  const vqs = vqQuery.data ?? [];
  const availableTables = selectedDomain?.table_refs.length
    ? selectedDomain.table_refs
    : (tablesQuery.data ?? []).map((t) => t.asset_key);

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-xl font-semibold text-slate-900">5. 业务规则、极简编码字典与黄金案例</h1>
          <p className="mt-0.5 text-sm text-slate-500">
            业务/分析师免写英文代号直接维护筛选黑话、数字编码中文翻译与认证 SQL 范例。
          </p>
        </div>
        <div className="flex gap-2">
          {tab === "rules" && (
            <Button
              disabled={!selectedDomainCode}
              onClick={() => {
                setRuleEditing(false);
                setRCode("");
                setRName("");
                setRSynonyms("");
                setRDesc("");
                setRSql("");
                setRBoundTables("");
                setRBoundMetrics("");
                setRuleOpen(true);
              }}
            >
              <Plus className="h-4 w-4" />
              <span>新增业务规则</span>
            </Button>
          )}
          {tab === "anchors" && (
            <Button
              onClick={() => {
                setVaTable(availableTables[0] ?? "");
                setVaCol("");
                setVaRaw("");
                setVaLabel("");
                setVaSynonyms("");
                setVaOpen(true);
              }}
            >
              <Plus className="h-4 w-4" />
              <span>新增编码映射</span>
            </Button>
          )}
          {tab === "queries" && (
            <Button
              disabled={!selectedDomainCode}
              onClick={() => {
                setVqEditing(false);
                setVqCode("");
                setVqQuestion("");
                setVqSql("");
                setVqNote("");
                setVqOpen(true);
              }}
            >
              <Plus className="h-4 w-4" />
              <span>新增黄金 SQL 案例</span>
            </Button>
          )}
        </div>
      </div>

      <TabsBar
        active={tab}
        onChange={setTab}
        tabs={[
          { id: "rules", label: `业务规则与黑话便签 (${rules.length})` },
          { id: "anchors", label: `极简编码字典 (${anchors.length})` },
          { id: "queries", label: `认证黄金 SQL 案例 (${vqs.length})` },
        ]}
      />

      {tab === "rules" && (
        <div className="space-y-3">
          {rules.length === 0 ? (
            <Card className="p-8 text-center text-sm text-slate-500">暂无业务规则。</Card>
          ) : (
            rules.map((item) => {
              const c = item.content;
              return (
                <Card key={item.asset_key} className="p-4">
                  <div className="flex items-start justify-between gap-3">
                    <div className="space-y-1">
                      <div className="flex items-center gap-2">
                        <span className="text-sm font-semibold text-slate-900">{String(c.name)}</span>
                        <span className="font-mono text-xs text-slate-400">{String(c.code)}</span>
                        {item.status === "disabled" && <Badge tone="rose">已停用</Badge>}
                      </div>
                      <p className="text-xs text-slate-700">{String(c.description)}</p>
                      {Boolean(c.sql_condition) && (
                        <div className="rounded bg-slate-50 px-2 py-1 font-mono text-[11px] text-indigo-800">
                          SQL 条件：{String(c.sql_condition)}
                        </div>
                      )}
                    </div>
                    <div className="flex gap-1.5">
                      <Button
                        size="sm"
                        variant="ghost"
                        onClick={() => {
                          setRuleEditing(true);
                          setRCode(String(c.code ?? ""));
                          setRName(String(c.name ?? ""));
                          setRSynonyms(Array.isArray(c.synonyms) ? c.synonyms.join(", ") : "");
                          setRDesc(String(c.description ?? ""));
                          setRSql(String(c.sql_condition ?? ""));
                          setRBoundTables(
                            Array.isArray(c.bound_table_refs) ? c.bound_table_refs.join(", ") : "",
                          );
                          setRBoundMetrics(
                            Array.isArray(c.bound_metric_codes) ? c.bound_metric_codes.join(", ") : "",
                          );
                          setRuleOpen(true);
                        }}
                      >
                        编辑
                      </Button>
                      <Button size="sm" variant="ghost" onClick={() => toggleMut.mutate(item)}>
                        {item.status === "active" ? "停用" : "启用"}
                      </Button>
                    </div>
                  </div>
                </Card>
              );
            })
          )}
        </div>
      )}

      {tab === "anchors" && (
        <Card className="p-4">
          {anchors.length === 0 ? (
            <div className="py-8 text-center text-sm text-slate-500">
              暂无编码翻译字典（仅维护数字/缩写编码与高频俗称，如 2→视频、US→美国/美区）。
            </div>
          ) : (
            <table className="w-full text-left text-xs">
              <thead>
                <tr className="border-b border-slate-200 text-slate-500">
                  <th className="py-2 pr-3">表 · 字段</th>
                  <th className="py-2 pr-3">原始值 raw_value</th>
                  <th className="py-2 pr-3">中文展示 label</th>
                  <th className="py-2 pr-3">口语同义词</th>
                  <th className="py-2 text-right">操作</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {anchors.map((item) => {
                  const c = item.content;
                  return (
                    <tr key={item.asset_key}>
                      <td className="py-2 pr-3 font-mono text-[11px] text-slate-700">
                        {String(c.table_ref)}.{String(c.column_name)}
                      </td>
                      <td className="py-2 pr-3 font-mono font-semibold text-indigo-700">
                        {String(c.raw_value)}
                      </td>
                      <td className="py-2 pr-3 font-medium text-slate-900">{String(c.label)}</td>
                      <td className="py-2 pr-3 text-slate-600">
                        {Array.isArray(c.synonyms) ? c.synonyms.join(", ") : "-"}
                      </td>
                      <td className="py-2 text-right">
                        <Button size="sm" variant="ghost" onClick={() => toggleMut.mutate(item)}>
                          {item.status === "active" ? "停用" : "启用"}
                        </Button>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          )}
        </Card>
      )}

      {tab === "queries" && (
        <div className="space-y-3">
          {vqs.length === 0 ? (
            <Card className="p-8 text-center text-sm text-slate-500">暂无认证黄金 SQL 案例。</Card>
          ) : (
            vqs.map((item) => {
              const c = item.content;
              return (
                <Card key={item.asset_key} className="p-4">
                  <div className="flex items-start justify-between gap-3">
                    <div className="w-full space-y-2">
                      <div className="flex items-center gap-2">
                        <span className="text-sm font-semibold text-slate-900">{String(c.question)}</span>
                        <span className="font-mono text-xs text-slate-400">{String(c.code)}</span>
                        {item.status === "disabled" && <Badge tone="rose">已停用</Badge>}
                      </div>
                      <pre className="overflow-x-auto rounded-lg bg-slate-50 p-2.5 font-mono text-[11px] text-slate-800">
                        {String(c.sql)}
                      </pre>
                      {Boolean(c.note) && <div className="text-xs text-slate-600">备注：{String(c.note)}</div>}
                    </div>
                    <div className="flex shrink-0 gap-1.5">
                      <Button
                        size="sm"
                        variant="ghost"
                        onClick={() => {
                          setVqEditing(true);
                          setVqCode(String(c.code ?? ""));
                          setVqQuestion(String(c.question ?? ""));
                          setVqSql(String(c.sql ?? ""));
                          setVqNote(String(c.note ?? ""));
                          setVqOpen(true);
                        }}
                      >
                        编辑
                      </Button>
                      <Button size="sm" variant="ghost" onClick={() => toggleMut.mutate(item)}>
                        {item.status === "active" ? "停用" : "启用"}
                      </Button>
                    </div>
                  </div>
                </Card>
              );
            })
          )}
        </div>
      )}

      {/* Rule Modal */}
      <Modal open={ruleOpen} title={ruleEditing ? `编辑规则：${rCode}` : "新增业务规则 / 黑话"} onClose={() => setRuleOpen(false)}>
        <div className="space-y-3">
          <div className="grid gap-3 sm:grid-cols-2">
            <FieldLabel label="规则名称 *">
              <Input value={rName} onChange={(e) => setRName(e.target.value)} placeholder="如：自然量口径" />
            </FieldLabel>
            <FieldLabel label="英文代号 code" hint={ruleEditing ? "不可变更" : "可留空自动生成"}>
              <Input value={rCode} onChange={(e) => setRCode(e.target.value)} disabled={ruleEditing} placeholder="留空自动生成" />
            </FieldLabel>
          </div>
          <FieldLabel label="触发同义词（逗号分隔）">
            <Input value={rSynonyms} onChange={(e) => setRSynonyms(e.target.value)} placeholder="自然量, organic, 非买量" />
          </FieldLabel>
          <FieldLabel label="业务说明 / 排坑提醒 *">
            <Textarea rows={2} value={rDesc} onChange={(e) => setRDesc(e.target.value)} />
          </FieldLabel>
          <FieldLabel label="对应 SQL 过滤片段（可选）">
            <Input value={rSql} onChange={(e) => setRSql(e.target.value)} placeholder="campaign_id = 0 AND ad_group_id = 0" className="font-mono text-xs" />
          </FieldLabel>
          <div className="grid gap-3 sm:grid-cols-2">
            <FieldLabel label="强制绑表（逗号分隔 table_ref）">
              <Input value={rBoundTables} onChange={(e) => setRBoundTables(e.target.value)} />
            </FieldLabel>
            <FieldLabel label="强制绑指标（逗号分隔 code）">
              <Input value={rBoundMetrics} onChange={(e) => setRBoundMetrics(e.target.value)} />
            </FieldLabel>
          </div>
          <div className="flex justify-end gap-2 pt-2">
            <Button variant="outline" onClick={() => setRuleOpen(false)}>取消</Button>
            <Button onClick={() => saveRuleMut.mutate()} disabled={!rName.trim() || !rDesc.trim() || saveRuleMut.isPending}>
              保存规则
            </Button>
          </div>
        </div>
      </Modal>

      {/* Value Anchor Modal */}
      <Modal open={vaOpen} title="新增编码翻译映射" onClose={() => setVaOpen(false)}>
        <div className="space-y-3">
          <div className="grid gap-3 sm:grid-cols-2">
            <FieldLabel label="所属表 *">
              <Select value={vaTable} onChange={(e) => setVaTable(e.target.value)}>
                <option value="">选择表</option>
                {availableTables.map((ref) => (
                  <option key={ref} value={ref}>{ref}</option>
                ))}
              </Select>
            </FieldLabel>
            <FieldLabel label="所属列 *">
              <Select value={vaCol} onChange={(e) => setVaCol(e.target.value)}>
                <option value="">选择字段</option>
                {(vaColsQuery.data ?? []).map((col) => (
                  <option key={col.asset_key} value={String(col.content.column_name)}>
                    {String(col.content.column_name)} ({String(col.content.name)})
                  </option>
                ))}
              </Select>
            </FieldLabel>
            <FieldLabel label="原始值 raw_value *">
              <Input value={vaRaw} onChange={(e) => setVaRaw(e.target.value)} placeholder="如：2 或 US" />
            </FieldLabel>
            <FieldLabel label="中文展示 label *">
              <Input value={vaLabel} onChange={(e) => setVaLabel(e.target.value)} placeholder="如：视频 或 美国" />
            </FieldLabel>
          </div>
          <FieldLabel label="口语同义词（逗号分隔）">
            <Input value={vaSynonyms} onChange={(e) => setVaSynonyms(e.target.value)} placeholder="如：美区, America" />
          </FieldLabel>
          <div className="flex justify-end gap-2 pt-2">
            <Button variant="outline" onClick={() => setVaOpen(false)}>取消</Button>
            <Button onClick={() => saveVaMut.mutate()} disabled={!vaTable || !vaCol || !vaRaw || !vaLabel.trim() || saveVaMut.isPending}>
              保存映射
            </Button>
          </div>
        </div>
      </Modal>

      {/* Verified Query Modal */}
      <Modal open={vqOpen} title={vqEditing ? `编辑案例：${vqCode}` : "新增认证黄金 SQL 案例"} onClose={() => setVqOpen(false)}>
        <div className="space-y-3">
          <div className="grid gap-3 sm:grid-cols-3">
            <div className="sm:col-span-2">
              <FieldLabel label="业务标准问题 *">
                <Input value={vqQuestion} onChange={(e) => setVqQuestion(e.target.value)} placeholder="如：昨日美区各素材类型广告消耗" />
              </FieldLabel>
            </div>
            <FieldLabel label="英文代号 code" hint={vqEditing ? "不可变更" : "可留空自动生成"}>
              <Input value={vqCode} onChange={(e) => setVqCode(e.target.value)} disabled={vqEditing} placeholder="留空自动生成" />
            </FieldLabel>
          </div>
          <FieldLabel label="标准 SQL *">
            <Textarea rows={5} value={vqSql} onChange={(e) => setVqSql(e.target.value)} className="font-mono text-xs" />
          </FieldLabel>
          <FieldLabel label="适用备注">
            <Input value={vqNote} onChange={(e) => setVqNote(e.target.value)} />
          </FieldLabel>
          <div className="flex justify-end gap-2 pt-2">
            <Button variant="outline" onClick={() => setVqOpen(false)}>取消</Button>
            <Button onClick={() => saveVqMut.mutate()} disabled={!vqQuestion.trim() || !vqSql.trim() || saveVqMut.isPending}>
              保存案例
            </Button>
          </div>
        </div>
      </Modal>
    </div>
  );
}
