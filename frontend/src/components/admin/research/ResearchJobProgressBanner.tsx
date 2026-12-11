import React from "react";
import type { AsyncJobRecord } from "@/api/client";

interface ResearchJobProgressBannerProps {
  activeJob: AsyncJobRecord;
  isCancelling: boolean;
  onCancelJob?: () => void;
}

export const ResearchJobProgressBanner: React.FC<ResearchJobProgressBannerProps> = ({
  activeJob,
  isCancelling,
  onCancelJob,
}) => {
  const isActive = activeJob.status === "queued" || activeJob.status === "running";

  return (
    <div className="mt-3 space-y-2 rounded-lg border border-slate-200 bg-slate-50 px-3.5 py-2.5 text-xs">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <span className="font-semibold text-slate-800">当前任务：{activeJob.job_type}</span>
          <span
            className={`rounded px-1.5 py-0.5 text-[11px] font-semibold ${
              activeJob.status === "succeeded"
                ? "bg-emerald-100 text-emerald-800"
                : activeJob.status === "failed"
                  ? "bg-red-100 text-red-700"
                  : isActive
                    ? "bg-amber-100 text-amber-800"
                    : "bg-slate-200 text-slate-700"
            }`}
          >
            {activeJob.status}
          </span>
          <span className="text-slate-500">
            阶段：{activeJob.stage || "-"} · 进度：
            <strong className="font-mono text-slate-800">{activeJob.progress_pct}%</strong>
          </span>
        </div>
        {isActive && onCancelJob && (
          <button
            type="button"
            disabled={isCancelling}
            onClick={onCancelJob}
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
            style={{ width: `${Math.max(4, activeJob.progress_pct ?? 0)}%` }}
          />
        </div>
      )}
      {activeJob.error_message && (
        <div className="text-red-600">错误：{activeJob.error_message}</div>
      )}
    </div>
  );
};
