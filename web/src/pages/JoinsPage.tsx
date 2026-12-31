import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { FlaskConical, Plus, Trash2 } from "lucide-react";
import { useGovernance } from "@/components/Layout";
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
import type { JoinProbeResult, StoredAsset } from "@/lib/types";

interface JoinPair {
  left_column: string;
  right_column: string;
}

const CARDINALITY_LABELS: Record<string, string> = {
  many_to_one: "多对一（右表唯一，安全）",
  one_to_one: "一对一（安全）",
  one_to_many: "一对多（易翻倍，护栏拦截）",
  many_to_many: "多对多（易翻倍，护栏拦截）",
};

export function JoinsPage() {
  const queryClient = useQueryClient();
  const { selectedDomainCode, notify, notifyError } = useGovernance();

  const [modalOpen, setModalOpen] = useState(false);
  const [scope, setScope] = useState<string>("");
  const [leftTable, setLeftTable] = useState("");
  const [rightTable, setRightTable] = useState("");
  const [pairs, setPairs] = useState<JoinPair[]>([{ left_column: "", right_column: "" }]);
  const [cardinality, setCardinality] = useState("many_to_one");
  const [extraCond, setExtraCond] = useState("");
  const [note, setNote] = useState("");
  const [probeResults, setProbeResults] = useState<Record<string, JoinProbeResult>>({});

  const tablesQuery = useQuery({
    queryKey: ["assets", "table", { includeDisabled: false }],
    queryFn: () => api.listAssets({ asset_type: "table", include_disabled: false }),
  });

  const joinsQuery = useQuery({
    queryKey: ["assets", "join", { includeDisabled: true }],
    queryFn: () => api.listAssets({ asset_type: "join", include_disabled: true }),
  });

  const leftColsQuery = useQuery({
    queryKey: ["assets", "column", leftTable, { includeDisabled: false }],
    queryFn: () => api.listAssets({ asset_type: "column", table_ref: leftTable, include_disabled: false }),
    enabled: Boolean(leftTable),
  });

  const rightColsQuery = useQuery({
    queryKey: ["assets", "column", rightTable, { includeDisabled: false }],
    queryFn: () => api.listAssets({ asset_type: "column", table_ref: rightTable, include_disabled: false }),
    enabled: Boolean(rightTable),
  });

  const saveJoinMut = useMutation({
    mutationFn: () =>
      api.upsertAsset("join", {
        scope: scope.trim() || null,
        left_table_ref: leftTable,
        right_table_ref: rightTable,
        on: pairs.filter((p) => p.left_column && p.right_column),
        cardinality,
        extra_condition: extraCond.trim() || null,
        note: note.trim(),
      }),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["assets", "join"] });
      void queryClient.invalidateQueries({ queryKey: ["domains"] });
      setModalOpen(false);
      notify("emerald", "表间关联边已保存，建议立即点击「实库测通」核验防翻倍");
    },
    onError: (err) => notifyError(err),
  });

  const probeMut = useMutation({
    mutationFn: (joinKey: string) => api.probeJoin(joinKey),
    onSuccess: (res) => {
      setProbeResults((prev) => ({ ...prev, [res.join_key]: res }));
      notify(res.fanout_detected ? "rose" : "emerald", res.message);
    },
    onError: (err) => notifyError(err),
  });

  const toggleStatusMut = useMutation({
    mutationFn: (item: StoredAsset) =>
      item.status === "active"
        ? api.disableAsset("join", item.asset_key)
        : api.enableAsset("join", item.asset_key),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["assets", "join"] });
      notify("indigo", "关联边状态已更新");
    },
    onError: (err) => notifyError(err),
  });

  const openCreate = () => {
    const tables = tablesQuery.data ?? [];
    setScope(selectedDomainCode || "");
    setLeftTable(tables[0]?.asset_key ?? "");
    setRightTable(tables[1]?.asset_key ?? tables[0]?.asset_key ?? "");
    setPairs([{ left_column: "", right_column: "" }]);
    setCardinality("many_to_one");
    setExtraCond("");
    setNote("");
    setModalOpen(true);
  };

  const openEdit = (item: StoredAsset) => {
    const c = item.content;
    setScope(String(c.scope ?? ""));
    setLeftTable(String(c.left_table_ref ?? ""));
    setRightTable(String(c.right_table_ref ?? ""));
    const rawOn = Array.isArray(c.on) ? (c.on as JoinPair[]) : [];
    setPairs(rawOn.length > 0 ? rawOn : [{ left_column: "", right_column: "" }]);
    setCardinality(String(c.cardinality ?? "many_to_one"));
    setExtraCond(String(c.extra_condition ?? ""));
    setNote(String(c.note ?? ""));
    setModalOpen(true);
  };

  const joins = (joinsQuery.data ?? []).filter(
    (j) => !selectedDomainCode || !j.domain_code || j.domain_code === selectedDomainCode,
  );
  const tables = tablesQuery.data ?? [];
  const leftCols = leftColsQuery.data ?? [];
  const rightCols = rightColsQuery.data ?? [];

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-xl font-semibold text-slate-900">3. 表间关联路网与实库测通</h1>
          <p className="mt-0.5 text-sm text-slate-500">
            下拉配对左右表与关联列、填写中文业务备注，并一键执行「实库测通」核验右表关联键唯一性，杜绝连表翻倍。
          </p>
        </div>
        <Button onClick={openCreate}>
          <Plus className="h-4 w-4" />
          <span>新增关联边</span>
        </Button>
      </div>

      <div className="space-y-3">
        {joins.length === 0 ? (
          <Card className="p-8 text-center text-sm text-slate-500">
            当前模块暂无关联边。点击右上角「新增关联边」进行可视化配对。
          </Card>
        ) : (
          joins.map((item) => {
            const c = item.content;
            const onPairs = Array.isArray(c.on) ? (c.on as JoinPair[]) : [];
            const probe = probeResults[item.asset_key];
            return (
              <Card key={item.asset_key} className="p-4">
                <div className="flex flex-wrap items-start justify-between gap-3">
                  <div className="space-y-1.5">
                    <div className="flex flex-wrap items-center gap-2">
                      <Badge tone={c.scope ? "indigo" : "slate"}>
                        {c.scope ? `模块:${String(c.scope)}` : "全局边 (*)"}
                      </Badge>
                      <Badge
                        tone={
                          c.cardinality === "many_to_one" || c.cardinality === "one_to_one"
                            ? "emerald"
                            : "amber"
                        }
                      >
                        {String(c.cardinality)}
                      </Badge>
                      {item.status === "disabled" && <Badge tone="rose">已停用</Badge>}
                    </div>
                    <div className="font-mono text-xs text-slate-900">
                      <span className="font-semibold">{String(c.left_table_ref)}</span>
                      <span className="mx-2 text-indigo-600">LEFT JOIN</span>
                      <span className="font-semibold">{String(c.right_table_ref)}</span>
                    </div>
                    <div className="font-mono text-xs text-slate-600">
                      ON {onPairs.map((p) => `${p.left_column} = ${p.right_column}`).join(" AND ")}
                      {Boolean(c.extra_condition) && ` AND (${String(c.extra_condition)})`}
                    </div>
                    {Boolean(c.note) && <div className="text-xs text-slate-700">备注：{String(c.note)}</div>}
                  </div>

                  <div className="flex flex-wrap gap-1.5">
                    <Button
                      size="sm"
                      variant="outline"
                      onClick={() => probeMut.mutate(item.asset_key)}
                      disabled={probeMut.isPending}
                    >
                      <FlaskConical className="h-3.5 w-3.5" />
                      <span>实库测通</span>
                    </Button>
                    <Button size="sm" variant="ghost" onClick={() => openEdit(item)}>
                      编辑
                    </Button>
                    <Button size="sm" variant="ghost" onClick={() => toggleStatusMut.mutate(item)}>
                      {item.status === "active" ? "停用" : "启用"}
                    </Button>
                  </div>
                </div>

                {probe && (
                  <div
                    className={`mt-3 rounded-lg border px-3.5 py-2.5 text-xs ${
                      probe.fanout_detected
                        ? "border-rose-200 bg-rose-50 text-rose-800"
                        : "border-emerald-200 bg-emerald-50 text-emerald-800"
                    }`}
                  >
                    <div className="font-semibold">{probe.message}</div>
                    <div className="mt-1 text-[11px] opacity-90">
                      探针模式：{probe.probe_mode} · 右表行数：{probe.right_total_rows ?? "-"} · 右表去重键数：
                      {probe.right_distinct_keys ?? "-"} · 空键行：{probe.right_null_key_rows ?? "-"}
                    </div>
                  </div>
                )}
              </Card>
            );
          })
        )}
      </div>

      <Modal open={modalOpen} title="配置表间关联边" onClose={() => setModalOpen(false)}>
        <div className="space-y-3.5">
          <div className="grid gap-3 sm:grid-cols-2">
            <FieldLabel label="适用作用域" hint="留空表示全局复用 (*)">
              <Input value={scope} onChange={(e) => setScope(e.target.value)} placeholder="留空或模块 code" />
            </FieldLabel>
            <FieldLabel label="声明对应关系">
              <Select value={cardinality} onChange={(e) => setCardinality(e.target.value)}>
                {Object.entries(CARDINALITY_LABELS).map(([val, label]) => (
                  <option key={val} value={val}>
                    {label}
                  </option>
                ))}
              </Select>
            </FieldLabel>
            <FieldLabel label="左表（业务主表）*">
              <Select value={leftTable} onChange={(e) => setLeftTable(e.target.value)}>
                <option value="">请选择左表</option>
                {tables.map((t) => (
                  <option key={t.asset_key} value={t.asset_key}>
                    {String(t.content.name)} ({t.asset_key})
                  </option>
                ))}
              </Select>
            </FieldLabel>
            <FieldLabel label="右表（关联维表/配置表）*">
              <Select value={rightTable} onChange={(e) => setRightTable(e.target.value)}>
                <option value="">请选择右表</option>
                {tables.map((t) => (
                  <option key={t.asset_key} value={t.asset_key}>
                    {String(t.content.name)} ({t.asset_key})
                  </option>
                ))}
              </Select>
            </FieldLabel>
          </div>

          <div className="space-y-2 rounded-xl border border-slate-200 bg-slate-50/70 p-3">
            <div className="flex items-center justify-between text-xs font-medium text-slate-700">
              <span>关联等值列配对 (ON) *</span>
              <Button
                size="sm"
                variant="outline"
                onClick={() => setPairs((prev) => [...prev, { left_column: "", right_column: "" }])}
              >
                + 添加配对列
              </Button>
            </div>
            {pairs.map((pair, idx) => (
              <div key={idx} className="grid grid-cols-11 items-center gap-2">
                <div className="col-span-5">
                  <Select
                    value={pair.left_column}
                    onChange={(e) =>
                      setPairs((prev) =>
                        prev.map((p, i) => (i === idx ? { ...p, left_column: e.target.value } : p)),
                      )
                    }
                  >
                    <option value="">选择左表列</option>
                    {leftCols.map((col) => (
                      <option key={col.asset_key} value={String(col.content.column_name)}>
                        {String(col.content.column_name)} ({String(col.content.name)})
                      </option>
                    ))}
                  </Select>
                </div>
                <div className="col-span-1 text-center font-mono text-xs text-slate-500">=</div>
                <div className="col-span-4">
                  <Select
                    value={pair.right_column}
                    onChange={(e) =>
                      setPairs((prev) =>
                        prev.map((p, i) => (i === idx ? { ...p, right_column: e.target.value } : p)),
                      )
                    }
                  >
                    <option value="">选择右表列</option>
                    {rightCols.map((col) => (
                      <option key={col.asset_key} value={String(col.content.column_name)}>
                        {String(col.content.column_name)} ({String(col.content.name)})
                      </option>
                    ))}
                  </Select>
                </div>
                <div className="col-span-1 flex justify-end">
                  {pairs.length > 1 && (
                    <Button
                      size="sm"
                      variant="ghost"
                      onClick={() => setPairs((prev) => prev.filter((_, i) => i !== idx))}
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                    </Button>
                  )}
                </div>
              </div>
            ))}
          </div>

          <FieldLabel label="附加区间/过滤条件 extra_condition" hint="可选，如生效日期区间">
            <Input value={extraCond} onChange={(e) => setExtraCond(e.target.value)} />
          </FieldLabel>
          <FieldLabel label="中文业务备注 note" hint="帮助 AI 区分多条关联路径">
            <Textarea
              rows={2}
              value={note}
              onChange={(e) => setNote(e.target.value)}
              placeholder="如：按国家编码关联国家字典，用于展示中文国家名"
            />
          </FieldLabel>

          <div className="flex justify-end gap-2 pt-2">
            <Button variant="outline" onClick={() => setModalOpen(false)}>
              取消
            </Button>
            <Button onClick={() => saveJoinMut.mutate()} disabled={saveJoinMut.isPending}>
              {saveJoinMut.isPending ? "保存中..." : "保存关联边"}
            </Button>
          </div>
        </div>
      </Modal>
    </div>
  );
}
