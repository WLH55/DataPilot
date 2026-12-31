import { useState } from "react";
import { AlertTriangle, CheckCircle2, ChevronDown, ChevronUp, ShieldCheck } from "lucide-react";
import type { JudgeReview } from "@/lib/types";
import { cn } from "@/lib/utils";

interface JudgeReviewBannerProps {
  review?: JudgeReview | null;
  compact?: boolean;
}

export function JudgeReviewBanner({ review, compact = false }: JudgeReviewBannerProps) {
  const [expanded, setExpanded] = useState(
    () => review?.status === "caveat_only" || review?.status === "degraded",
  );

  if (!review) return null;

  const isPass = review.status === "pass";
  const isRevised = review.status === "revise" || review.revised;
  const isDegraded = review.status === "degraded";
  const hasDetails =
    review.issues.length > 0 || Boolean(review.summary) || Boolean(review.error_message);

  const toneClasses = isPass
    ? "border-emerald-200 bg-emerald-50/70 text-emerald-900"
    : isRevised
      ? "border-indigo-200 bg-indigo-50/70 text-indigo-900"
      : "border-amber-200 bg-amber-50/80 text-amber-900";

  const title = isPass
    ? "独立审稿通过"
    : isRevised
      ? `已按独立审稿修正${review.revision_steps > 0 ? `（${review.revision_steps} 步）` : ""}`
      : isDegraded
        ? "独立审稿未完成（已保留 0-Token 核查报告）"
        : `独立审稿复核提示（${review.issues.length} 项）`;

  return (
    <div className={cn("rounded-xl border text-xs", toneClasses, compact ? "px-3 py-2" : "px-3.5 py-2.5")}>
      <div className="flex items-center justify-between gap-2">
        <div className="flex min-w-0 items-center gap-1.5 font-medium">
          {isPass ? (
            <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-emerald-600" />
          ) : isRevised ? (
            <ShieldCheck className="h-3.5 w-3.5 shrink-0 text-indigo-600" />
          ) : (
            <AlertTriangle className="h-3.5 w-3.5 shrink-0 text-amber-600" />
          )}
          <span className="truncate">{title}</span>
          {review.model && (
            <span className="hidden truncate font-mono text-[10px] opacity-60 sm:inline">
              · {review.model}
            </span>
          )}
        </div>
        {hasDetails && (
          <button
            type="button"
            onClick={() => setExpanded((v) => !v)}
            className="inline-flex shrink-0 cursor-pointer items-center gap-0.5 text-[11px] font-medium opacity-80 hover:opacity-100"
          >
            <span>{expanded ? "收起" : "详情"}</span>
            {expanded ? <ChevronUp className="h-3 w-3" /> : <ChevronDown className="h-3 w-3" />}
          </button>
        )}
      </div>

      {expanded && hasDetails && (
        <div className="mt-2 space-y-1.5 border-t border-current/10 pt-2 text-[11px] leading-relaxed">
          {review.summary && <div>{review.summary}</div>}
          {review.issues.length > 0 && (
            <ul className="list-disc space-y-1 pl-4">
              {review.issues.map((issue, idx) => (
                <li key={`${issue.category}-${idx}`}>
                  <span className="font-semibold">
                    [{issue.severity === "high" ? "已修正/高危" : "复核提示"}]
                  </span>{" "}
                  <span>{issue.finding}</span>
                  {issue.suggestion && <span className="opacity-80">（建议：{issue.suggestion}）</span>}
                </li>
              ))}
            </ul>
          )}
          {isDegraded && review.error_message && (
            <div className="font-mono text-[10px] opacity-75">原因：{review.error_message}</div>
          )}
        </div>
      )}
    </div>
  );
}
