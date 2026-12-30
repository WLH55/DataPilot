import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { AlertCircle, Flame, Plus, Trash2 } from "lucide-react";
import { ImpactModal } from "@/components/ImpactModal";
import { useGovernance } from "@/components/Layout";
import { UnitSelector } from "@/components/UnitSelector";
import {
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
import type { SmokePreviewReport, StoredAsset } from "@/lib/types";
import { splitListInput } from "@/lib/utils";

interface RouteDraft {
  table_ref: string;
  expression: string;
  filter: string;
  dimensions: string;
  note: string;
}

export function MetricsPage() {
  const queryClient = useQueryClient();
  const { selectedDomain, selectedDomainCode, notify, notifyError } = useGovernance();

  const [modalOpen, setModalOpen] = useState(false);
  const [editingKey, setEditingKey] = useState<string | null>(null);
  const [kind, setKind] = useState<"single" | "composite">("single");
  const [code, setCode] = useState("");
  const [name, setName] = useState("");
  const [desc, setDesc] = useState("");
  const [synonyms, setSynonyms] = useState("");
  const [unit, setUnit] = useState("");
  const [additivity, setAdditivity] = useState("additive");
  const [routes, setRoutes] = useState<RouteDraft[]>([
    { table_ref: "", expression: "", filter: "", dimensions: "", note: "" },
  ]);
  const [depTables, setDepTables] = useState("");
  const [depMetrics, setDepMetrics] = useState("");
  const [algorithm, setAlgorithm] = useState("");
  const [referenceSql, setReferenceSql] = useState("");

  const [smokeReport, setSmokeReport] = useState<SmokePreviewReport | null>(null);
  const [impactModal, setImpactModal] = useState<{ key: string; forDisable: boolean } | null>(null);

  const metricsQuery = useQuery({
    queryKey: ["assets", "metric", selectedDomainCode],
    queryFn: () =>
      api.listAssets({
        asset_type: "metric",
        domain_code: selectedDomainCode || undefined,
        include_disabled: true,
      }),
    enabled: Boolean(selectedDomainCode),
  });

  const tablesQuery = useQuery({
    queryKey: ["assets", "table"],
    queryFn: () => api.listAssets({ asset_type: "table", include_disabled: false }),
  });

  const saveMetricMut = useMutation({
    mutationFn: () => {
      if (!selectedDomainCode) throw new Error("请先在顶部选择报表模块");
      const base = {
        domain_code: selectedDomainCode,
        code: code.trim() || undefined,
        name: name.trim(),
        description: desc.trim(),
        synonyms: splitListInput(synonyms),
        unit: unit.trim() || null,
        additivity,
      };
      const payload =
        kind === "single"
          ? {
              ...base,
              kind: "single",
              routes: routes.map((r) => ({
                table_ref: r.table_ref,
                expression: r.expression.trim(),
                filter: r.filter.trim() || null,
                dimensions: splitListInput(r.dimensions),
                note: r.note.trim(),
              })),
            }
          : {
              ...base,
              kind: "composite",
              depends_on_tables: splitListInput(depTables),
              depends_on_metrics: splitListInput(depMetrics),
              algorithm: algorithm.trim(),
              reference_sql: referenceSql.trim(),
            };
      return api.upsertAsset("metric", payload);
    },
    onSuccess: (saved) => {
      void queryClient.invalidateQueries({ queryKey: ["assets", "metric"] });
      void queryClient.invalidateQueries({ queryKey: ["domains"] });
      setModalOpen(false);
      notify("emerald", `指标 '${String(saved.content.name)}' (${String(saved.content.code)}) 已保存`);
    },
    onError: (err) => notifyError(err),
  });

  const smokeMut = useMutation({
    mutationFn: () => api.smokePreview(selectedDomainCode),
    onSuccess: (report) => {
      setSmokeReport(report);
      notify("indigo", `冒烟预览完成：检查 ${report.items.length} 个改动指标`);
    },
    onError: (err) => notifyError(err),
  });

  const disableMut = useMutation({
    mutationFn: (key: string) => api.disableAsset("metric", key),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["assets", "metric"] });
      setImpactModal(null);
      notify("amber", "指标已停用");
    },
    onError: (err) => notifyError(err),
  });

  const enableMut = useMutation({
    mutationFn: (key: string) => api.enableAsset("metric", key),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["assets", "metric"] });
      notify("emerald", "指标已重新启用");
    },
    onError: (err) => notifyError(err),
  });

  const openCreate = () => {
    const defaultRef = selectedDomain?.table_refs[0] ?? tablesQuery.data?.[0]?.asset_key ?? "";
    setEditingKey(null);
    setKind("single");
    setCode("");
    setName("");
    setDesc("");
    setSynonyms("");
    setUnit("");
    setAdditivity("additive");
    setRoutes([{ table_ref: defaultRef, expression: "", filter: "", dimensions: "", note: "" }]);
    setDepTables(selectedDomain?.table_refs.join(", ") ?? "");
    setDepMetrics("");
    setAlgorithm("");
    setReferenceSql("");
    setModalOpen(true);
  };

  const openEdit = (item: StoredAsset) => {
    const c = item.content;
    setEditingKey(item.asset_key);
    setKind((c.kind as "single" | "composite") || "single");
    setCode(String(c.code ?? ""));
    setName(String(c.name ?? ""));
    setDesc(String(c.description ?? ""));
    setSynonyms(Array.isArray(c.synonyms) ? c.synonyms.join(", ") : "");
    setUnit(String(c.unit ?? ""));
    setAdditivity(String(c.additivity ?? "additive"));
    if (c.kind === "single" && Array.isArray(c.routes)) {
      setRoutes(
        (c.routes as Array<Record<string, unknown>>).map((r) => ({
          table_ref: String(r.table_ref ?? ""),
          expression: String(r.expression ?? ""),
          filter: String(r.filter ?? ""),
          dimensions: Array.isArray(r.dimensions) ? r.dimensions.join(", ") : "",
          note: String(r.note ?? ""),
        })),
      );
    } else {
      setDepTables(Array.isArray(c.depends_on_tables) ? c.depends_on_tables.join(", ") : "");
      setDepMetrics(Array.isArray(c.depends_on_metrics) ? c.depends_on_metrics.join(", ") : "");
      setAlgorithm(String(c.algorithm ?? ""));
      setReferenceSql(String(c.reference_sql ?? ""));
    }
    setModalOpen(true);
  };

  const metrics = metricsQuery.data ?? [];
  const availableTables = selectedDomain?.table_refs.length
    ? selectedDomain.table_refs
    : (tablesQuery.data ?? []).map((t) => t.asset_key);

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-xl font-semibold text-slate-900">4. 指标配置卡片与冒烟预览</h1>
          <p className="mt-0.5 text-sm text-slate-500">
            维护单表多路径指标（routes[]）与跨表复合指标；支持停用前影响面弹窗与最新 1 天分区实库冒烟预览。
          </p>
        </div>
        <div className="flex flex-wrap gap-2">
          <Button
            variant="outline"
            onClick={() => smokeMut.mutate()}
            disabled={!selectedDomainCode || smokeMut.isPending}
          >
            <Flame className="h-4 w-4" />
            <span>{smokeMut.isPending ? "冒烟试算中..." : "1 天分区冒烟预览"}</span>
          </Button>
          <Button onClick={openCreate} disabled={!selectedDomainCode}>
            <Plus className="h-4 w-4" />
            <span>新建业务指标</span>
          </Button>
        </div>
      </div>

      {/* Smoke Preview Cards */}
      {smokeReport && (
        <Card className="border-indigo-200 bg-indigo-50/30 p-4">
          <div className="mb-2.5 flex items-center justify-between">
            <div className="text-sm font-semibold text-indigo-950">
              最新 1 天分区冒烟预览（对比基准：
              {smokeReport.compared_against_version ? `v${smokeReport.compared_against_version}` : "首次发布"}
              ，跳过未改指标 {smokeReport.skipped_unchanged_count} 个）
            </div>
            <Button size="sm" variant="ghost" onClick={() => setSmokeReport(null)}>
              收起
            </Button>
          </div>
          {smokeReport.items.length === 0 ? (
            <div className="text-xs text-slate-600">相对线上生效版本没有新增或修改的指标。</div>
          ) : (
            <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
              {smokeReport.items.map((item, idx) => (
                <div
                  key={`${item.metric_code}:${item.table_ref ?? idx}`}
                  className="rounded-xl border border-slate-200 bg-white p-3 text-xs shadow-2xs"
                >
                  <div className="flex items-center justify-between">
                    <span className="font-semibold text-slate-900">{item.metric_name}</span>
                    <Badge
                      tone={
                        item.status === "ok"
                          ? "emerald"
                          : item.status === "error"
                            ? "rose"
                            : "amber"
                      }
                    >
                      {item.status}
                    </Badge>
                  </div>
                  <div className="mt-1.5 text-lg font-bold text-indigo-700">
                    {item.value !== null && item.value !== undefined ? String(item.value) : "-"}{" "}
                    <span className="text-xs font-normal text-slate-500">{item.unit ?? ""}</span>
                  </div>
                  <div className="mt-1 text-[11px] text-slate-500">
                    分区：{item.partition_date ?? "-"} · 命中行：{item.row_count ?? "-"}
                  </div>
                  {item.message && <div className="mt-1 text-[11px] text-slate-600">{item.message}</div>}
                </div>
              ))}
            </div>
          )}
        </Card>
      )}

      {/* Metrics Cards */}
      {!selectedDomainCode ? (
        <Card className="p-8 text-center text-sm text-slate-500">请先在顶部选择或创建一个报表模块。</Card>
      ) : metrics.length === 0 ? (
        <Card className="p-8 text-center text-sm text-slate-500">当前模块暂无业务指标。</Card>
      ) : (
        <div className="grid gap-4 md:grid-cols-2">
          {metrics.map((item) => {
            const c = item.content;
            const isSingle = c.kind === "single";
            const routeList = isSingle && Array.isArray(c.routes) ? (c.routes as Array<Record<string, unknown>>) : [];
            return (
              <Card key={item.asset_key} className="flex flex-col justify-between p-4">
                <div className="space-y-2">
                  <div className="flex items-start justify-between gap-2">
                    <div>
                      <div className="text-base font-semibold text-slate-900">{String(c.name)}</div>
                      <div className="font-mono text-xs text-slate-500">{String(c.code)}</div>
                    </div>
                    <div className="flex flex-wrap gap-1">
                      <Badge tone={isSingle ? "indigo" : "amber"}>
                        {isSingle ? "单表多路径" : "跨表复合"}
                      </Badge>
                      {Boolean(c.unit) && <Badge tone="slate">{String(c.unit)}</Badge>}
                      <Badge tone="slate">{String(c.additivity)}</Badge>
                      {item.status === "disabled" && <Badge tone="rose">已停用</Badge>}
                    </div>
                  </div>

                  {isSingle ? (
                    <div className="space-y-1.5">
                      {routeList.map((r, idx) => (
                        <div key={idx} className="rounded-lg bg-slate-50 p-2 font-mono text-[11px] text-slate-700">
                          <div className="text-slate-500">{String(r.table_ref)}</div>
                          <div className="font-semibold text-slate-900">{String(r.expression)}</div>
                        </div>
                      ))}
                    </div>
                  ) : (
                    <div className="space-y-1 text-xs text-slate-600">
                      <div>算法说明：{String(c.algorithm ?? "")}</div>
                      <pre className="overflow-x-auto rounded-lg bg-slate-50 p-2 font-mono text-[11px] text-slate-800">
                        {String(c.reference_sql ?? "")}
                      </pre>
                    </div>
                  )}
                </div>

                <div className="mt-3 flex flex-wrap gap-1.5 border-t border-slate-100 pt-2.5">
                  <Button size="sm" variant="outline" onClick={() => openEdit(item)}>
                    编辑
                  </Button>
                  <Button
                    size="sm"
                    variant="ghost"
                    onClick={() => setImpactModal({ key: item.asset_key, forDisable: false })}
                  >
                    <AlertCircle className="h-3.5 w-3.5" />
                    <span>影响面</span>
                  </Button>
                  {item.status === "active" ? (
                    <Button
                      size="sm"
                      variant="ghost"
                      onClick={() => setImpactModal({ key: item.asset_key, forDisable: true })}
                    >
                      停用
                    </Button>
                  ) : (
                    <Button size="sm" variant="ghost" onClick={() => enableMut.mutate(item.asset_key)}>
                      重新启用
                    </Button>
                  )}
                </div>
              </Card>
            );
          })}
        </div>
      )}

      {/* Create/Edit Metric Modal */}
      <Modal
        open={modalOpen}
        title={editingKey ? `编辑指标：${editingKey}` : "新建业务指标"}
        onClose={() => setModalOpen(false)}
        maxWidth="max-w-3xl"
      >
        <div className="space-y-3.5">
          <div className="grid gap-3 sm:grid-cols-2">
            <FieldLabel label="指标类型">
              <Select
                value={kind}
                onChange={(e) => setKind(e.target.value as "single" | "composite")}
                disabled={Boolean(editingKey)}
              >
                <option value="single">单表指标（多选一 routes[]）</option>
                <option value="composite">跨表复合指标（依赖清单 + 参考 SQL）</option>
              </Select>
            </FieldLabel>
            <FieldLabel label="中文名称 *">
              <Input value={name} onChange={(e) => setName(e.target.value)} placeholder="如：广告消耗" />
            </FieldLabel>
            <FieldLabel label="英文代号 code" hint={editingKey ? "不可变更" : "可留空，系统自动生成"}>
              <Input
                value={code}
                onChange={(e) => setCode(e.target.value)}
                disabled={Boolean(editingKey)}
                placeholder="如：ad_spend（留空自动生成）"
              />
            </FieldLabel>
            <FieldLabel label="汇总可加性 *">
              <Select value={additivity} onChange={(e) => setAdditivity(e.target.value)}>
                <option value="additive">完全可加 (additive)</option>
                <option value="semi_additive">不可跨天累加 (semi_additive)</option>
                <option value="non_additive">比率/均值/UV 不可直接累加 (non_additive)</option>
              </Select>
            </FieldLabel>
            <FieldLabel label="单位 unit" hint="界面选中文，底层存国际标准码">
              <UnitSelector value={unit} onChange={setUnit} />
            </FieldLabel>
            <FieldLabel label="同义词（逗号分隔）">
              <Input value={synonyms} onChange={(e) => setSynonyms(e.target.value)} placeholder="花费, 买量成本" />
            </FieldLabel>
          </div>

          {kind === "single" ? (
            <div className="space-y-2.5 rounded-xl border border-slate-200 bg-slate-50/70 p-3">
              <div className="flex items-center justify-between text-xs font-medium text-slate-700">
                <span>候选计算路线 routes[]（AI 按问题维度多选一）</span>
                <Button
                  size="sm"
                  variant="outline"
                  onClick={() =>
                    setRoutes((prev) => [
                      ...prev,
                      { table_ref: availableTables[0] ?? "", expression: "", filter: "", dimensions: "", note: "" },
                    ])
                  }
                >
                  + 添加备选路线
                </Button>
              </div>
              {routes.map((route, idx) => (
                <div key={idx} className="space-y-2 rounded-lg border border-slate-200 bg-white p-3">
                  <div className="flex items-center justify-between">
                    <span className="text-xs font-semibold text-slate-600">路线 #{idx + 1}</span>
                    {routes.length > 1 && (
                      <Button
                        size="sm"
                        variant="ghost"
                        onClick={() => setRoutes((prev) => prev.filter((_, i) => i !== idx))}
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </Button>
                    )}
                  </div>
                  <div className="grid gap-2 sm:grid-cols-2">
                    <FieldLabel label="物理表 *">
                      <Select
                        value={route.table_ref}
                        onChange={(e) =>
                          setRoutes((prev) =>
                            prev.map((r, i) => (i === idx ? { ...r, table_ref: e.target.value } : r)),
                          )
                        }
                      >
                        <option value="">选择表</option>
                        {availableTables.map((ref) => (
                          <option key={ref} value={ref}>
                            {ref}
                          </option>
                        ))}
                      </Select>
                    </FieldLabel>
                    <FieldLabel label="SQL 聚合公式 *">
                      <Input
                        value={route.expression}
                        onChange={(e) =>
                          setRoutes((prev) =>
                            prev.map((r, i) => (i === idx ? { ...r, expression: e.target.value } : r)),
                          )
                        }
                        placeholder="SUM(cost_micros) / 1000000.0"
                        className="font-mono text-xs"
                      />
                    </FieldLabel>
                    <FieldLabel label="支持维度（逗号分隔）">
                      <Input
                        value={route.dimensions}
                        onChange={(e) =>
                          setRoutes((prev) =>
                            prev.map((r, i) => (i === idx ? { ...r, dimensions: e.target.value } : r)),
                          )
                        }
                        placeholder="stat_date, country_code"
                      />
                    </FieldLabel>
                    <FieldLabel label="路线说明（快慢/适用场景）">
                      <Input
                        value={route.note}
                        onChange={(e) =>
                          setRoutes((prev) =>
                            prev.map((r, i) => (i === idx ? { ...r, note: e.target.value } : r)),
                          )
                        }
                      />
                    </FieldLabel>
                  </div>
                </div>
              ))}
            </div>
          ) : (
            <div className="space-y-3 rounded-xl border border-amber-200 bg-amber-50/40 p-3">
              <div className="grid gap-3 sm:grid-cols-2">
                <FieldLabel label="依赖物理表（逗号分隔）">
                  <Input value={depTables} onChange={(e) => setDepTables(e.target.value)} />
                </FieldLabel>
                <FieldLabel label="依赖子指标 code（逗号分隔）">
                  <Input value={depMetrics} onChange={(e) => setDepMetrics(e.target.value)} />
                </FieldLabel>
              </div>
              <FieldLabel label="大白话算法说明 *">
                <Textarea
                  rows={2}
                  value={algorithm}
                  onChange={(e) => setAlgorithm(e.target.value)}
                  placeholder="如：广告收入除以广告消耗（先各自按天聚合再相除）"
                />
              </FieldLabel>
              <FieldLabel label="认证参考 SQL / CTE 范例 *">
                <Textarea
                  rows={4}
                  value={referenceSql}
                  onChange={(e) => setReferenceSql(e.target.value)}
                  className="font-mono text-xs"
                />
              </FieldLabel>
            </div>
          )}

          <FieldLabel label="业务口径说明">
            <Textarea rows={2} value={desc} onChange={(e) => setDesc(e.target.value)} />
          </FieldLabel>

          <div className="flex justify-end gap-2 pt-2">
            <Button variant="outline" onClick={() => setModalOpen(false)}>
              取消
            </Button>
            <Button onClick={() => saveMetricMut.mutate()} disabled={!name.trim() || saveMetricMut.isPending}>
              {saveMetricMut.isPending ? "保存中..." : "保存指标"}
            </Button>
          </div>
        </div>
      </Modal>

      <ImpactModal
        open={Boolean(impactModal)}
        assetType="metric"
        assetKey={impactModal?.key ?? null}
        actionLabel="确认停用指标"
        onClose={() => setImpactModal(null)}
        onConfirm={
          impactModal?.forDisable ? () => disableMut.mutate(impactModal.key) : undefined
        }
        isSubmitting={disableMut.isPending}
      />
    </div>
  );
}
