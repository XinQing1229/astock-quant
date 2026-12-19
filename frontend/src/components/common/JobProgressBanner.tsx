import React from "react";
import type { AsyncJobRecord } from "@/api/client";
import { Badge, type BadgeTone } from "@/components/ui/badge";
import { cn } from "@/lib/utils";

export interface JobProgressBannerProps {
  job: AsyncJobRecord;
  titlePrefix?: string;
  isCancelling?: boolean;
  onCancel?: () => void;
  className?: string;
}

function resolveStatusTone(status: string): BadgeTone {
  if (status === "succeeded") return "emerald";
  if (status === "failed") return "rose";
  if (status === "queued" || status === "running") return "amber";
  return "neutral";
}

export const JobProgressBanner: React.FC<JobProgressBannerProps> = ({
  job,
  titlePrefix = "当前任务：",
  isCancelling = false,
  onCancel,
  className,
}) => {
  const isActive = job.status === "queued" || job.status === "running";

  return (
    <div
      className={cn(
        "mt-3 space-y-2 rounded-lg border border-slate-200 bg-slate-50 px-3.5 py-2.5 text-xs",
        className
      )}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <span className="font-semibold text-slate-800">
            {titlePrefix}
            {job.job_type}
          </span>
          <Badge tone={resolveStatusTone(job.status)}>{job.status}</Badge>
          <span className="text-slate-500">
            阶段：{job.stage || "-"} · 进度：
            <strong className="font-mono text-slate-800">{job.progress_pct}%</strong>
          </span>
        </div>
        {isActive && onCancel && (
          <button
            type="button"
            disabled={isCancelling}
            onClick={onCancel}
            className="rounded border border-red-200 bg-white px-2.5 py-1 text-[11px] font-medium text-red-600 transition hover:bg-red-50 disabled:opacity-50"
          >
            {isCancelling ? "取消中..." : "取消任务"}
          </button>
        )}
      </div>
      {isActive && (
        <div className="h-1.5 overflow-hidden rounded-full bg-slate-200">
          <div
            className="h-full bg-slate-900 transition-all duration-300"
            style={{ width: `${Math.max(4, job.progress_pct ?? 0)}%` }}
          />
        </div>
      )}
      {job.error_message && <div className="text-red-600">错误：{job.error_message}</div>}
    </div>
  );
};
