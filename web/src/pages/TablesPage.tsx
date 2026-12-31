import { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ChevronDown, ChevronRight, DownloadCloud, Link2, Plus, RefreshCw } from "lucide-react";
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
import type { PhysicalColumnInfo, StoredAsset, TableStateSnapshot, TableSyncResponse } from "@/lib/types";
import { splitListInput } from "@/lib/utils";

const PRIVACY_LABELS: Record<string, string> = {
  normal: "正常",
  masked: "脱敏打码",
  pii: "PII 禁入模型",
  confidential: "机密封锁",
};

const ADDITIVITY_LABELS: Record<string, string> = {
  "": "未声明",
  additive: "完全可加",
  semi_additive: "不可跨天累加",
  non_additive: "比率/不可直接汇总",
};

export function TablesPage() {
  const queryClient = useQueryClient();
  const { selectedDomain, notify, notifyError } = useGovernance();

  const [selectedTableRef, setSelectedTableRef] = useState<string>("");
  const [showPhysicalCols, setShowPhysicalCols] = useState(false);

  // Sync Modal (preview-first)
  const [syncOpen, setSyncOpen] = useState(false);
  const [syncDs, setSyncDs] = useState("");
  const [syncMode, setSyncMode] = useState<"tables" | "prefixes" | "all">("all");
  const [syncFilter, setSyncFilter] = useState("");
  const [syncPreview, setSyncPreview] = useState<TableSyncResponse | null>(null);

  // Table / Logical View Editor Modal
  const [tableModalOpen, setTableModalOpen] = useState(false);
  const [tDatasource, setTDatasource] = useState("");
  const [tFqn, setTFqn] = useState("");
  const [tName, setTName] = useState("");
  const [tCategory, setTCategory] = useState<"business" | "dictionary">("business");
  const [tGrain, setTGrain] = useState("");
  const [tPartition, setTPartition] = useState("");
  const [tTimezone, setTTimezone] = useState("Asia/Shanghai");
  const [tLookback, setTLookback] = useState("0");
  const [tWeekStart, setTWeekStart] = useState("1");
  const [tDefaultFilter, setTDefaultFilter] = useState("");
  const [tViewSql, setTViewSql] = useState("");
  const [tSynonyms, setTSynonyms] = useState("");
  const [tEditing, setTEditing] = useState(false);

  // Column Editor Modal
  const [colModalOpen, setColModalOpen] = useState(false);
  const [editingCol, setEditingCol] = useState<StoredAsset | null>(null);
  const [cName, setCName] = useState("");
  const [cDesc, setCDesc] = useState("");
  const [cSynonyms, setCSynonyms] = useState("");
  const [cConversion, setCConversion] = useState("");
  const [cUnit, setCUnit] = useState("");
  const [cAdditivity, setCAdditivity] = useState("");
  const [cPrivacy, setCPrivacy] = useState("normal");
  const [cRls, setCRls] = useState("");

  // Impact Disable Modal
  const [impactTarget, setImpactTarget] = useState<{ key: string } | null>(null);

  const datasourcesQuery = useQuery({ queryKey: ["datasources"], queryFn: api.listDatasources });
  const tablesQuery = useQuery({
    queryKey: ["assets", "table", { includeDisabled: true }],
    queryFn: () => api.listAssets({ asset_type: "table", include_disabled: true }),
  });
  const statesQuery = useQuery({ queryKey: ["table-states"], queryFn: api.listTableStates });

  const tables = tablesQuery.data ?? [];
  const activeTableRef = selectedTableRef || tables[0]?.asset_key || "";

  const columnsQuery = useQuery({
    queryKey: ["assets", "column", activeTableRef, { includeDisabled: true }],
    queryFn: () =>
      api.listAssets({ asset_type: "column", table_ref: activeTableRef, include_disabled: true }),
    enabled: Boolean(activeTableRef),
  });

  const stateByRef = useMemo(() => {
    const map: Record<string, TableStateSnapshot> = {};
    for (const s of statesQuery.data ?? []) {
      map[s.table_ref] = s;
    }
    return map;
  }, [statesQuery.data]);

  const physicalByCol = useMemo(() => {
    const map: Record<string, PhysicalColumnInfo> = {};
    const st = stateByRef[activeTableRef];
    for (const col of st?.columns_snapshot ?? []) {
      map[col.column_name.toLowerCase()] = col;
    }
    return map;
  }, [stateByRef, activeTableRef]);

  const buildSyncBody = (preview: boolean) => ({
    all_tables: syncMode === "all",
    tables: syncMode === "tables" ? splitListInput(syncFilter) : null,
    prefixes: syncMode === "prefixes" ? splitListInput(syncFilter) : null,
    preview,
  });

  const previewSyncMut = useMutation({
    mutationFn: () => api.syncDatasource(syncDs, buildSyncBody(true)),
    onSuccess: (res) => {
      setSyncPreview(res);
      notify("indigo", `预览完成：发现 ${res.table_count} 张表（尚未写入数据库）`);
    },
    onError: (err) => notifyError(err),
  });

  const commitSyncMut = useMutation({
    mutationFn: () => api.syncDatasource(syncDs, buildSyncBody(false)),
    onSuccess: (res) => {
      void queryClient.invalidateQueries({ queryKey: ["assets"] });
      void queryClient.invalidateQueries({ queryKey: ["table-states"] });
      void queryClient.invalidateQueries({ queryKey: ["domains"] });
      setSyncOpen(false);
      setSyncPreview(null);
      notify(
        "emerald",
        `同步落库成功：新增 ${res.created_table_count} 张表、${res.created_column_count} 个字段`,
      );
    },
    onError: (err) => notifyError(err),
  });

  const refreshWmMut = useMutation({
    mutationFn: () =>
      api.refreshWatermarks(
        selectedDomain ? { domain_code: selectedDomain.code } : { table_refs: [activeTableRef] },
      ),
    onSuccess: (res) => {
      void queryClient.invalidateQueries({ queryKey: ["table-states"] });
      notify("emerald", `水位线探测完成，共处理 ${res.count} 张表`);
    },
    onError: (err) => notifyError(err),
  });

  const saveTableMut = useMutation({
    mutationFn: () =>
      api.upsertAsset("table", {
        datasource: tDatasource.trim(),
        table_fqn: tFqn.trim(),
        name: tName.trim(),
        category: tCategory,
        grain: tGrain.trim() || null,
        partition_column: tPartition.trim() || null,
        timezone: tTimezone.trim() || "UTC",
        lookback_days: Number(tLookback) || 0,
        week_start: Number(tWeekStart) || 1,
        default_filter: tDefaultFilter.trim() || null,
        view_sql: tViewSql.trim() || null,
        synonyms: splitListInput(tSynonyms),
      }),
    onSuccess: (saved) => {
      void queryClient.invalidateQueries({ queryKey: ["assets", "table"] });
      setSelectedTableRef(saved.asset_key);
      setTableModalOpen(false);
      notify("emerald", `表 '${saved.asset_key}' 配置已保存`);
    },
    onError: (err) => notifyError(err),
  });

  const toggleBindMut = useMutation({
    mutationFn: (tableRef: string) => {
      if (!selectedDomain) throw new Error("请先在顶部选择或创建报表模块");
      const exists = selectedDomain.table_refs.includes(tableRef);
      const nextRefs = exists
        ? selectedDomain.table_refs.filter((r) => r !== tableRef)
        : [...selectedDomain.table_refs, tableRef];
      return api.upsertAsset("domain", {
        code: selectedDomain.code,
        name: selectedDomain.name,
        description: selectedDomain.description,
        synonyms: selectedDomain.synonyms,
        table_refs: nextRefs,
      });
    },
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["domains"] });
      notify("emerald", "模块表绑定关系已更新");
    },
    onError: (err) => notifyError(err),
  });

  const saveColMut = useMutation({
    mutationFn: () => {
      if (!editingCol) throw new Error("未选择字段");
      return api.upsertAsset("column", {
        table_ref: editingCol.content.table_ref,
        column_name: editingCol.content.column_name,
        name: cName.trim(),
        description: cDesc.trim(),
        synonyms: splitListInput(cSynonyms),
        conversion_hint: cConversion.trim() || null,
        unit: cUnit.trim() || null,
        additivity: cAdditivity || null,
        privacy: cPrivacy,
        rls_dimension: cRls.trim() || null,
        data_type: editingCol.content.data_type ?? null,
      });
    },
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["assets", "column", activeTableRef] });
      setColModalOpen(false);
      notify("emerald", "字段语义配置已保存");
    },
    onError: (err) => notifyError(err),
  });

  const disableTableMut = useMutation({
    mutationFn: (key: string) => api.disableAsset("table", key),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["assets", "table"] });
      void queryClient.invalidateQueries({ queryKey: ["domains"] });
      setImpactTarget(null);
      notify("amber", "该数据表已停用");
    },
    onError: (err) => notifyError(err),
  });

  const enableTableMut = useMutation({
    mutationFn: (key: string) => api.enableAsset("table", key),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["assets", "table"] });
      void queryClient.invalidateQueries({ queryKey: ["domains"] });
      notify("emerald", "该数据表已重新启用");
    },
    onError: (err) => notifyError(err),
  });

  const enableColMut = useMutation({
    mutationFn: (key: string) => api.enableAsset("column", key),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["assets", "column", activeTableRef] });
      void queryClient.invalidateQueries({ queryKey: ["domains"] });
      notify("emerald", "字段已重新启用");
    },
    onError: (err) => notifyError(err),
  });

  const openEditTable = (tbl: StoredAsset) => {
    const c = tbl.content;
    setTEditing(true);
    setTDatasource(String(c.datasource ?? ""));
    setTFqn(String(c.table_fqn ?? ""));
    setTName(String(c.name ?? ""));
    setTCategory((c.category as "business" | "dictionary") || "business");
    setTGrain(String(c.grain ?? ""));
    setTPartition(String(c.partition_column ?? ""));
    setTTimezone(String(c.timezone ?? "Asia/Shanghai"));
    setTLookback(String(c.lookback_days ?? 0));
    setTWeekStart(String(c.week_start ?? 1));
    setTDefaultFilter(String(c.default_filter ?? ""));
    setTViewSql(String(c.view_sql ?? ""));
    setTSynonyms(Array.isArray(c.synonyms) ? c.synonyms.join(", ") : "");
    setTableModalOpen(true);
  };

  const openNewTable = () => {
    setTEditing(false);
    setTDatasource(datasourcesQuery.data?.[0]?.code ?? "");
    setTFqn("");
    setTName("");
    setTCategory("business");
    setTGrain("");
    setTPartition("");
    setTTimezone("Asia/Shanghai");
    setTLookback("0");
    setTWeekStart("1");
    setTDefaultFilter("");
    setTViewSql("");
    setTSynonyms("");
    setTableModalOpen(true);
  };

  const openEditCol = (col: StoredAsset) => {
    const c = col.content;
    setEditingCol(col);
    setCName(String(c.name ?? ""));
    setCDesc(String(c.description ?? ""));
    setCSynonyms(Array.isArray(c.synonyms) ? c.synonyms.join(", ") : "");
    setCConversion(String(c.conversion_hint ?? ""));
    setCUnit(String(c.unit ?? ""));
    setCAdditivity(String(c.additivity ?? ""));
    setCPrivacy(String(c.privacy ?? "normal"));
    setCRls(String(c.rls_dimension ?? ""));
    setColModalOpen(true);
  };

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-xl font-semibold text-slate-900">2. 表与字段同步工作台</h1>
          <p className="mt-0.5 text-sm text-slate-500">
            先预览差异再勾选落库，支持逻辑视图登记与字段中文业务名、单位、隐私、行权限配置（默认折叠物理类型列）。
          </p>
        </div>
        <div className="flex flex-wrap gap-2">
          <Button
            variant="outline"
            onClick={() => refreshWmMut.mutate()}
            disabled={refreshWmMut.isPending || (!selectedDomain && !activeTableRef)}
          >
            <RefreshCw className="h-4 w-4" />
            <span>刷新水位线</span>
          </Button>
          <Button variant="outline" onClick={openNewTable}>
            <Plus className="h-4 w-4" />
            <span>登记逻辑视图/表</span>
          </Button>
          <Button
            onClick={() => {
              setSyncDs(datasourcesQuery.data?.[0]?.code ?? "");
              setSyncPreview(null);
              setSyncOpen(true);
            }}
          >
            <DownloadCloud className="h-4 w-4" />
            <span>一键同步数仓表</span>
          </Button>
        </div>
      </div>

      <div className="grid gap-5 lg:grid-cols-12">
        {/* Left: Table List */}
        <Card className="p-4 lg:col-span-5">
          <div className="mb-3 flex items-center justify-between">
            <h2 className="text-sm font-semibold text-slate-900">已同步数据表 ({tables.length})</h2>
            {selectedDomain && (
              <span className="text-xs text-slate-500">当前模块：{selectedDomain.name}</span>
            )}
          </div>
          <div className="space-y-2">
            {tables.length === 0 && (
              <div className="rounded-lg border border-dashed border-slate-200 py-8 text-center text-xs text-slate-500">
                暂无数据表，请点击「一键同步数仓表」预览并导入。
              </div>
            )}
            {tables.map((tbl) => {
              const isSelected = tbl.asset_key === activeTableRef;
              const isBound = selectedDomain?.table_refs.includes(tbl.asset_key) ?? false;
              const st = stateByRef[tbl.asset_key];
              return (
                <div
                  key={tbl.asset_key}
                  onClick={() => setSelectedTableRef(tbl.asset_key)}
                  className={`cursor-pointer rounded-xl border p-3 transition-colors ${
                    isSelected
                      ? "border-indigo-400 bg-indigo-50/40"
                      : "border-slate-200 bg-white hover:bg-slate-50"
                  }`}
                >
                  <div className="flex items-start justify-between gap-2">
                    <div>
                      <div className="text-sm font-medium text-slate-900">
                        {String(tbl.content.name ?? tbl.asset_key)}
                      </div>
                      <div className="font-mono text-[11px] text-slate-500">{tbl.asset_key}</div>
                    </div>
                    <div className="flex flex-wrap justify-end gap-1">
                      <Badge tone={tbl.content.category === "business" ? "indigo" : "slate"}>
                        {tbl.content.category === "business" ? "业务数据表" : "字典/配置表"}
                      </Badge>
                      {Boolean(tbl.content.view_sql) && <Badge tone="amber">逻辑视图</Badge>}
                      {tbl.status === "disabled" && <Badge tone="rose">已停用</Badge>}
                    </div>
                  </div>
                  <div className="mt-2 flex flex-wrap items-center gap-2 text-[11px] text-slate-500">
                    <span>分区列：{String(tbl.content.partition_column ?? "无")}</span>
                    <span>· 水位线：{st?.watermark_date ?? "未探测"}</span>
                    <span>· 时区：{String(tbl.content.timezone ?? "UTC")}</span>
                  </div>
                  <div className="mt-2.5 flex flex-wrap gap-1.5">
                    {selectedDomain && (
                      <Button
                        size="sm"
                        variant={isBound ? "secondary" : "outline"}
                        onClick={(e) => {
                          e.stopPropagation();
                          toggleBindMut.mutate(tbl.asset_key);
                        }}
                      >
                        <Link2 className="h-3.5 w-3.5" />
                        <span>{isBound ? "已绑当前模块" : "绑入当前模块"}</span>
                      </Button>
                    )}
                    <Button
                      size="sm"
                      variant="ghost"
                      onClick={(e) => {
                        e.stopPropagation();
                        openEditTable(tbl);
                      }}
                    >
                      编辑表属性
                    </Button>
                    {tbl.status === "active" ? (
                      <Button
                        size="sm"
                        variant="ghost"
                        onClick={(e) => {
                          e.stopPropagation();
                          setImpactTarget({ key: tbl.asset_key });
                        }}
                      >
                        停用
                      </Button>
                    ) : (
                      <Button
                        size="sm"
                        variant="ghost"
                        disabled={enableTableMut.isPending}
                        onClick={(e) => {
                          e.stopPropagation();
                          enableTableMut.mutate(tbl.asset_key);
                        }}
                      >
                        重新启用
                      </Button>
                    )}
                  </div>
                </div>
              );
            })}
          </div>
        </Card>

        {/* Right: Columns Editor */}
        <Card className="p-4 lg:col-span-7">
          <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
            <div>
              <h2 className="text-sm font-semibold text-slate-900">
                字段语义字典 {activeTableRef ? `· ${activeTableRef}` : ""}
              </h2>
              <p className="text-xs text-slate-500">突出业务名、换算提示、单位、可加性与隐私/行权限；物理列默认折叠。</p>
            </div>
            <Button
              size="sm"
              variant="outline"
              onClick={() => setShowPhysicalCols((v) => !v)}
            >
              {showPhysicalCols ? (
                <ChevronDown className="h-3.5 w-3.5" />
              ) : (
                <ChevronRight className="h-3.5 w-3.5" />
              )}
              <span>{showPhysicalCols ? "折叠物理类型列" : "展开物理类型列"}</span>
            </Button>
          </div>

          <div className="overflow-x-auto">
            <table className="w-full text-left text-xs">
              <thead>
                <tr className="border-b border-slate-200 text-slate-500">
                  <th className="py-2 pr-3 font-medium">字段 / 中文名</th>
                  {showPhysicalCols && <th className="py-2 pr-3 font-medium">物理类型 / 主键</th>}
                  <th className="py-2 pr-3 font-medium">单位 & 可加性</th>
                  <th className="py-2 pr-3 font-medium">隐私 / 行权限</th>
                  <th className="py-2 pr-3 font-medium">换算提示</th>
                  <th className="py-2 text-right font-medium">操作</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {(columnsQuery.data ?? []).map((col) => {
                  const c = col.content;
                  const phys = physicalByCol[String(c.column_name ?? "").toLowerCase()];
                  const privacy = String(c.privacy ?? "normal");
                  return (
                    <tr key={col.asset_key}>
                      <td className="py-2.5 pr-3">
                        <div className="flex flex-wrap items-center gap-1.5">
                          <span className="font-medium text-slate-900">{String(c.name ?? "")}</span>
                          {col.status === "disabled" && <Badge tone="rose">已停用</Badge>}
                        </div>
                        <div className="font-mono text-[11px] text-slate-500">
                          {String(c.column_name ?? "")}
                        </div>
                      </td>
                      {showPhysicalCols && (
                        <td className="py-2.5 pr-3 font-mono text-[11px] text-slate-600">
                          {phys ? `${phys.raw_type}${phys.is_key ? " [KEY]" : ""}` : "-"}
                        </td>
                      )}
                      <td className="py-2.5 pr-3">
                        <div>{String(c.unit || "-")}</div>
                        <div className="text-[11px] text-slate-500">
                          {ADDITIVITY_LABELS[String(c.additivity ?? "")] ?? String(c.additivity)}
                        </div>
                      </td>
                      <td className="py-2.5 pr-3">
                        <div className="flex flex-wrap gap-1">
                          <Badge tone={privacy === "normal" ? "slate" : privacy === "masked" ? "amber" : "rose"}>
                            {PRIVACY_LABELS[privacy] ?? privacy}
                          </Badge>
                          {Boolean(c.rls_dimension) && (
                            <Badge tone="indigo">RLS:{String(c.rls_dimension)}</Badge>
                          )}
                        </div>
                      </td>
                      <td className="py-2.5 pr-3 font-mono text-[11px] text-slate-600">
                        {String(c.conversion_hint ?? "-")}
                      </td>
                      <td className="py-2.5 text-right">
                        <div className="inline-flex items-center justify-end gap-1">
                          <Button size="sm" variant="ghost" onClick={() => openEditCol(col)}>
                            编辑
                          </Button>
                          {col.status === "disabled" && (
                            <Button
                              size="sm"
                              variant="ghost"
                              disabled={enableColMut.isPending}
                              onClick={() => enableColMut.mutate(col.asset_key)}
                            >
                              重新启用
                            </Button>
                          )}
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </Card>
      </div>

      {/* Preview-First Sync Modal */}
      <Modal
        open={syncOpen}
        title="一键同步数仓表结构（先预览、后落库）"
        onClose={() => setSyncOpen(false)}
        maxWidth="max-w-3xl"
      >
        <div className="space-y-4">
          <div className="grid gap-3 sm:grid-cols-3">
            <FieldLabel label="选择数据源 *">
              <Select value={syncDs} onChange={(e) => setSyncDs(e.target.value)}>
                <option value="">请选择数据源</option>
                {(datasourcesQuery.data ?? []).map((ds) => (
                  <option key={ds.code} value={ds.code}>
                    {ds.name} ({ds.code})
                  </option>
                ))}
              </Select>
            </FieldLabel>
            <FieldLabel label="筛选方式">
              <Select
                value={syncMode}
                onChange={(e) => setSyncMode(e.target.value as "tables" | "prefixes" | "all")}
              >
                <option value="all">同步库内全部表</option>
                <option value="tables">指定表名（逗号分隔）</option>
                <option value="prefixes">按表名前缀（逗号分隔）</option>
              </Select>
            </FieldLabel>
            <FieldLabel label="表名或前缀" hint={syncMode === "all" ? "全库模式无需填写" : "逗号分隔"}>
              <Input
                value={syncFilter}
                onChange={(e) => setSyncFilter(e.target.value)}
                disabled={syncMode === "all"}
                placeholder={syncMode === "tables" ? "ads_google_ads_realtime_daily, country_info" : "ads_, dim_"}
              />
            </FieldLabel>
          </div>

          <div className="flex items-center gap-2">
            <Button
              variant="outline"
              onClick={() => previewSyncMut.mutate()}
              disabled={!syncDs || previewSyncMut.isPending}
            >
              {previewSyncMut.isPending ? "正在探查数仓..." : "第 1 步：预览变更差异（不写库）"}
            </Button>
            {syncPreview && (
              <Button onClick={() => commitSyncMut.mutate()} disabled={commitSyncMut.isPending}>
                {commitSyncMut.isPending ? "落库中..." : "第 2 步：确认落库"}
              </Button>
            )}
          </div>

          {syncPreview && (
            <div className="space-y-2 rounded-xl border border-indigo-200 bg-indigo-50/40 p-3.5 text-xs">
              <div className="font-semibold text-indigo-950">
                预览结果：命中 {syncPreview.table_count} 张表 · 新增表草稿{" "}
                {syncPreview.created_table_count} · 新增字段草稿 {syncPreview.created_column_count} ·
                待停用缺失列 {syncPreview.columns_to_disable_count}
              </div>
              <div className="max-h-60 divide-y divide-slate-200 overflow-y-auto rounded-lg bg-white">
                {syncPreview.tables.map((t) => (
                  <div key={t.table_ref} className="px-3 py-2">
                    <div className="flex items-center justify-between font-mono font-medium text-slate-900">
                      <span>{t.table_ref}</span>
                      <Badge tone={t.draft_table ? "emerald" : t.fingerprint_changed ? "amber" : "slate"}>
                        {t.draft_table ? "新建初稿" : t.fingerprint_changed ? "结构变动" : "无变化"}
                      </Badge>
                    </div>
                    <div className="mt-1 text-slate-600">
                      建议粒度：{t.state_snapshot.suggested_grain || "无"} · 物理列{" "}
                      {t.state_snapshot.columns_snapshot.length} · 保留人工列 {t.preserved_column_count}
                    </div>
                  </div>
                ))}
              </div>
            </div>
          )}
        </div>
      </Modal>

      {/* Table / Logical View Editor Modal */}
      <Modal
        open={tableModalOpen}
        title={tEditing ? `编辑表属性：${tDatasource}:${tFqn}` : "登记逻辑视图 / 数据表"}
        onClose={() => setTableModalOpen(false)}
      >
        <div className="space-y-3">
          <div className="grid gap-3 sm:grid-cols-2">
            <FieldLabel label="所属数据源 *">
              <Input value={tDatasource} onChange={(e) => setTDatasource(e.target.value)} disabled={tEditing} />
            </FieldLabel>
            <FieldLabel label="物理表名 (db.table) *">
              <Input
                value={tFqn}
                onChange={(e) => setTFqn(e.target.value)}
                disabled={tEditing}
                placeholder="analytics_dw.ads_daily"
              />
            </FieldLabel>
            <FieldLabel label="中文业务名 *">
              <Input value={tName} onChange={(e) => setTName(e.target.value)} />
            </FieldLabel>
            <FieldLabel label="大白话分类">
              <Select
                value={tCategory}
                onChange={(e) => setTCategory(e.target.value as "business" | "dictionary")}
              >
                <option value="business">业务数据表</option>
                <option value="dictionary">字典/配置表</option>
              </Select>
            </FieldLabel>
            <FieldLabel label="分区日期列">
              <Input value={tPartition} onChange={(e) => setTPartition(e.target.value)} placeholder="stat_date" />
            </FieldLabel>
            <FieldLabel label="时区 (IANA)">
              <Input value={tTimezone} onChange={(e) => setTTimezone(e.target.value)} placeholder="Asia/Shanghai" />
            </FieldLabel>
            <FieldLabel label="回溯稳定天数">
              <Input type="number" value={tLookback} onChange={(e) => setTLookback(e.target.value)} />
            </FieldLabel>
            <FieldLabel label="周起始日 (1=周一..7=周日)">
              <Input type="number" min={1} max={7} value={tWeekStart} onChange={(e) => setTWeekStart(e.target.value)} />
            </FieldLabel>
          </div>
          <FieldLabel label="业务粒度 grain">
            <Input value={tGrain} onChange={(e) => setTGrain(e.target.value)} placeholder="天 + 广告组 + 国家" />
          </FieldLabel>
          <FieldLabel label="默认过滤条件 default_filter">
            <Input value={tDefaultFilter} onChange={(e) => setTDefaultFilter(e.target.value)} placeholder="is_deleted = 0" />
          </FieldLabel>
          <FieldLabel label="逻辑视图 SQL (可选，冷热表合并等场景)">
            <Textarea
              rows={3}
              value={tViewSql}
              onChange={(e) => setTViewSql(e.target.value)}
              placeholder="SELECT * FROM hist_tbl UNION ALL SELECT * FROM today_tbl"
              className="font-mono text-xs"
            />
          </FieldLabel>
          <FieldLabel label="同义词（逗号分隔）">
            <Input value={tSynonyms} onChange={(e) => setTSynonyms(e.target.value)} />
          </FieldLabel>
          <div className="flex justify-end gap-2 pt-2">
            <Button variant="outline" onClick={() => setTableModalOpen(false)}>
              取消
            </Button>
            <Button onClick={() => saveTableMut.mutate()} disabled={saveTableMut.isPending}>
              {saveTableMut.isPending ? "保存中..." : "保存表配置"}
            </Button>
          </div>
        </div>
      </Modal>

      {/* Column Editor Modal */}
      <Modal
        open={colModalOpen}
        title={`编辑字段：${String(editingCol?.content.column_name ?? "")}`}
        onClose={() => setColModalOpen(false)}
      >
        <div className="space-y-3">
          <div className="grid gap-3 sm:grid-cols-2">
            <FieldLabel label="中文业务名 *">
              <Input value={cName} onChange={(e) => setCName(e.target.value)} />
            </FieldLabel>
            <FieldLabel label="单位 unit" hint="界面选中文，底层存国际标准码">
              <UnitSelector value={cUnit} onChange={setCUnit} />
            </FieldLabel>
            <FieldLabel label="汇总可加性">
              <Select value={cAdditivity} onChange={(e) => setCAdditivity(e.target.value)}>
                <option value="">未声明</option>
                <option value="additive">完全可加 (additive)</option>
                <option value="semi_additive">不可跨天累加 (semi_additive)</option>
                <option value="non_additive">比率/不可直接汇总 (non_additive)</option>
              </Select>
            </FieldLabel>
            <FieldLabel label="隐私安全等级">
              <Select value={cPrivacy} onChange={(e) => setCPrivacy(e.target.value)}>
                <option value="normal">正常 (normal)</option>
                <option value="masked">脱敏打码 (masked)</option>
                <option value="pii">PII 禁入模型 (pii)</option>
                <option value="confidential">机密封锁 (confidential)</option>
              </Select>
            </FieldLabel>
            <FieldLabel label="行权限维度 rls_dimension" hint="如 country / project_id">
              <Input value={cRls} onChange={(e) => setCRls(e.target.value)} />
            </FieldLabel>
            <FieldLabel label="换算提示 conversion_hint" hint="如 cost_micros / 1000000.0">
              <Input value={cConversion} onChange={(e) => setCConversion(e.target.value)} />
            </FieldLabel>
          </div>
          <FieldLabel label="同义词（逗号分隔）">
            <Input value={cSynonyms} onChange={(e) => setCSynonyms(e.target.value)} />
          </FieldLabel>
          <FieldLabel label="业务说明">
            <Textarea rows={2} value={cDesc} onChange={(e) => setCDesc(e.target.value)} />
          </FieldLabel>
          <div className="flex justify-end gap-2 pt-2">
            <Button variant="outline" onClick={() => setColModalOpen(false)}>
              取消
            </Button>
            <Button onClick={() => saveColMut.mutate()} disabled={!cName.trim() || saveColMut.isPending}>
              {saveColMut.isPending ? "保存中..." : "保存字段"}
            </Button>
          </div>
        </div>
      </Modal>

      <ImpactModal
        open={Boolean(impactTarget)}
        assetType="table"
        assetKey={impactTarget?.key ?? null}
        onClose={() => setImpactTarget(null)}
        onConfirm={() => impactTarget && disableTableMut.mutate(impactTarget.key)}
        isSubmitting={disableTableMut.isPending}
      />
    </div>
  );
}
