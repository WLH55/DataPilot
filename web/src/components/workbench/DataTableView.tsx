import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { ArrowDown, ArrowUp, ArrowUpDown, ChevronLeft, ChevronRight, Clock, Loader2 } from "lucide-react";
import { api, ApiError } from "@/lib/api";
import { formatValue } from "@/lib/format";
import type { ColumnDisplayMeta, FrozenObjectSnapshot } from "@/lib/types";
import { cn } from "@/lib/utils";
import { Button } from "@/components/ui/primitives";

interface DataTableViewProps {
  sessionId: string;
  objId: string;
  frozenSnapshot?: FrozenObjectSnapshot | null;
  visibleColumns?: string[] | null;
  pageSize?: number;
  compact?: boolean;
}

export function DataTableView({
  sessionId,
  objId,
  frozenSnapshot,
  visibleColumns,
  pageSize = 50,
  compact = false,
}: DataTableViewProps) {
  const [page, setPage] = useState(0);
  const [sortBy, setSortBy] = useState<string | null>(null);
  const [sortDir, setSortDir] = useState<"asc" | "desc">("asc");

  const hasLocalSnapshot = Boolean(frozenSnapshot && Array.isArray(frozenSnapshot.rows));

  const remoteQuery = useQuery({
    queryKey: ["agent-object-rows", sessionId, objId, page, pageSize, sortBy, sortDir],
    queryFn: () =>
      api.getObjectRows(sessionId, objId, {
        offset: page * pageSize,
        limit: pageSize,
        sort_by: sortBy ?? undefined,
        sort_dir: sortBy ? sortDir : undefined,
      }),
    enabled: !hasLocalSnapshot && Boolean(sessionId && objId),
    retry: false,
  });

  const handleSort = (colKey: string) => {
    setPage(0);
    if (sortBy === colKey) {
      setSortDir((prev) => (prev === "asc" ? "desc" : "asc"));
    } else {
      setSortBy(colKey);
      setSortDir("desc");
    }
  };

  const localData = useMemo(() => {
    if (!hasLocalSnapshot || !frozenSnapshot) return null;
    const allRows = [...frozenSnapshot.rows];
    if (sortBy) {
      const factor = sortDir === "desc" ? -1 : 1;
      allRows.sort((a, b) => {
        const va = a[sortBy];
        const vb = b[sortBy];
        if (va === null || va === undefined) return 1;
        if (vb === null || vb === undefined) return -1;
        if (typeof va === "number" && typeof vb === "number") {
          return (va - vb) * factor;
        }
        return String(va).localeCompare(String(vb), "zh-CN") * factor;
      });
    }
    const start = page * pageSize;
    return {
      columns: frozenSnapshot.columns,
      rows: allRows.slice(start, start + pageSize),
      valueLabels: frozenSnapshot.value_labels ?? {},
      totalRows: frozenSnapshot.row_count ?? allRows.length,
    };
  }, [hasLocalSnapshot, frozenSnapshot, sortBy, sortDir, page, pageSize]);

  if (!hasLocalSnapshot && remoteQuery.isLoading) {
    return (
      <div className="flex items-center gap-2 py-6 text-xs text-slate-500">
        <Loader2 className="h-4 w-4 animate-spin text-indigo-600" />
        <span>正在加载数据行...</span>
      </div>
    );
  }

  if (!hasLocalSnapshot && remoteQuery.error) {
    const err = remoteQuery.error;
    const isExpired =
      err instanceof ApiError && (err.status === 410 || err.code === "DATA_OBJECT_EXPIRED");
    if (isExpired) {
      return (
        <div className="flex items-start gap-2.5 rounded-lg border border-amber-200 bg-amber-50/80 px-3.5 py-3 text-xs text-amber-900">
          <Clock className="mt-0.5 h-4 w-4 shrink-0 text-amber-600" />
          <div>
            <div className="font-semibold">临时明细数据已过期（DATA_OBJECT_EXPIRED）</div>
            <div className="mt-0.5 text-amber-800">
              普通文字会话的本地明细缓存保留 24 小时且跨自然日失效；请重新发起提问获取最新结果，或点击气泡内的「一键转为可视化报告」永久定格快照。
            </div>
          </div>
        </div>
      );
    }
    return (
      <div className="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
        数据加载失败：{err instanceof Error ? err.message : "未知错误"}
      </div>
    );
  }

  const rawColumns: ColumnDisplayMeta[] = localData?.columns ?? remoteQuery.data?.columns ?? [];
  const rows = localData?.rows ?? remoteQuery.data?.rows ?? [];
  const valueLabels = localData?.valueLabels ?? remoteQuery.data?.value_labels ?? {};
  const totalRows = localData?.totalRows ?? remoteQuery.data?.total_rows ?? rows.length;

  const columns =
    visibleColumns && visibleColumns.length > 0
      ? visibleColumns
          .map((k) => rawColumns.find((c) => c.key === k))
          .filter((c): c is ColumnDisplayMeta => c !== undefined)
      : rawColumns;

  const totalPages = Math.max(1, Math.ceil(totalRows / pageSize));
  const startIdx = totalRows === 0 ? 0 : page * pageSize + 1;
  const endIdx = Math.min(totalRows, (page + 1) * pageSize);

  return (
    <div className="space-y-2">
      <div className={cn("overflow-x-auto rounded-lg border border-slate-200", compact && "max-h-72 overflow-y-auto")}>
        <table className="w-full border-collapse text-left text-xs">
          <thead className="sticky top-0 z-10 bg-slate-50 text-slate-600">
            <tr className="border-b border-slate-200">
              {columns.map((col) => {
                const isSorted = sortBy === col.key;
                const isNumeric = col.value_type === "numeric" || col.semantic_role === "measure";
                return (
                  <th
                    key={col.key}
                    className={cn(
                      "whitespace-nowrap px-3 py-2 font-semibold select-none",
                      isNumeric && "text-right",
                    )}
                  >
                    <button
                      type="button"
                      onClick={() => handleSort(col.key)}
                      className={cn(
                        "inline-flex cursor-pointer items-center gap-1 hover:text-indigo-700",
                        isNumeric && "flex-row-reverse",
                      )}
                    >
                      <span>{col.display_name || col.key}</span>
                      {isSorted ? (
                        sortDir === "asc" ? (
                          <ArrowUp className="h-3 w-3 text-indigo-600" />
                        ) : (
                          <ArrowDown className="h-3 w-3 text-indigo-600" />
                        )
                      ) : (
                        <ArrowUpDown className="h-3 w-3 opacity-35" />
                      )}
                    </button>
                  </th>
                );
              })}
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-100 bg-white">
            {rows.length === 0 ? (
              <tr>
                <td colSpan={Math.max(columns.length, 1)} className="px-3 py-6 text-center text-slate-400">
                  暂无数据行
                </td>
              </tr>
            ) : (
              rows.map((row, rowIdx) => (
                <tr key={rowIdx} className="hover:bg-slate-50/80">
                  {columns.map((col) => {
                    const isNumeric =
                      col.value_type === "numeric" || col.semantic_role === "measure";
                    return (
                      <td
                        key={col.key}
                        className={cn(
                          "whitespace-nowrap px-3 py-2 text-slate-800",
                          isNumeric && "text-right font-mono tabular-nums",
                        )}
                      >
                        {formatValue(row[col.key], col.unit, valueLabels[col.key])}
                      </td>
                    );
                  })}
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>

      {totalRows > pageSize && (
        <div className="flex items-center justify-between text-xs text-slate-500">
          <span>
            显示第 {startIdx}–{endIdx} 行，共 {totalRows.toLocaleString()} 行（每页 {pageSize} 行）
          </span>
          <div className="flex items-center gap-1.5">
            <Button
              variant="outline"
              size="sm"
              disabled={page <= 0}
              onClick={() => setPage((p) => Math.max(0, p - 1))}
            >
              <ChevronLeft className="h-3.5 w-3.5" />
              <span>上一页</span>
            </Button>
            <span className="px-2 font-mono text-slate-700">
              {page + 1} / {totalPages}
            </span>
            <Button
              variant="outline"
              size="sm"
              disabled={page + 1 >= totalPages}
              onClick={() => setPage((p) => Math.min(totalPages - 1, p + 1))}
            >
              <span>下一页</span>
              <ChevronRight className="h-3.5 w-3.5" />
            </Button>
          </div>
        </div>
      )}
    </div>
  );
}
