import { useQuery } from "@tanstack/react-query";
import { AlertTriangle } from "lucide-react";
import { api } from "@/lib/api";
import type { AssetType } from "@/lib/types";
import { Badge, Button, Modal } from "./ui/primitives";

export function ImpactModal({
  open,
  assetType,
  assetKey,
  actionLabel = "确认停用",
  onClose,
  onConfirm,
  isSubmitting = false,
}: {
  open: boolean;
  assetType: AssetType | null;
  assetKey: string | null;
  actionLabel?: string;
  onClose: () => void;
  onConfirm?: () => void;
  isSubmitting?: boolean;
}) {
  const impactQuery = useQuery({
    queryKey: ["impact", assetType, assetKey],
    queryFn: () => api.analyzeImpact(assetType!, assetKey!),
    enabled: open && Boolean(assetType && assetKey),
  });

  const items = impactQuery.data?.items ?? [];

  return (
    <Modal open={open} title="下游影响面分析" onClose={onClose} maxWidth="max-w-xl">
      <div className="space-y-4">
        <div className="rounded-lg border border-amber-200 bg-amber-50 px-3.5 py-2.5 text-xs text-amber-900">
          目标资产：
          <code className="ml-1 font-mono font-semibold">
            {assetType}|{assetKey}
          </code>
        </div>

        {impactQuery.isLoading ? (
          <div className="py-6 text-center text-sm text-slate-500">正在扫描上下游依赖...</div>
        ) : impactQuery.isError ? (
          <div className="text-sm text-rose-600">
            影响面扫描失败：{impactQuery.error instanceof Error ? impactQuery.error.message : "未知错误"}
          </div>
        ) : items.length === 0 ? (
          <div className="rounded-lg border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm text-emerald-800">
            未检测到依赖该资产的下游活跃指标、关联边、规则或案例，可安全操作。
          </div>
        ) : (
          <div className="space-y-2">
            <div className="flex items-center gap-1.5 text-sm font-medium text-rose-700">
              <AlertTriangle className="h-4 w-4" />
              <span>共波及 {items.length} 个下游资产，请确认后再执行：</span>
            </div>
            <div className="max-h-64 divide-y divide-slate-100 overflow-y-auto rounded-lg border border-slate-200">
              {items.map((item, idx) => (
                <div key={idx} className="flex items-start justify-between gap-2 px-3 py-2 text-xs">
                  <div>
                    <div className="font-mono font-medium text-slate-900">
                      {item.asset_type} | {item.asset_key}
                    </div>
                    <div className="mt-0.5 text-slate-600">{item.reason}</div>
                  </div>
                  <Badge tone={item.direct ? "rose" : "amber"}>
                    {item.direct ? "直接依赖" : "传递依赖"}
                  </Badge>
                </div>
              ))}
            </div>
          </div>
        )}

        <div className="flex justify-end gap-2 pt-2">
          <Button variant="outline" onClick={onClose}>
            取消
          </Button>
          {onConfirm && (
            <Button variant="danger" onClick={onConfirm} disabled={isSubmitting}>
              {isSubmitting ? "执行中..." : actionLabel}
            </Button>
          )}
        </div>
      </div>
    </Modal>
  );
}
