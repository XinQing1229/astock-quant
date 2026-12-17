import React, { useMemo, useState } from "react";
import type { AsyncJobRecord } from "@/api/client";
import { JOB_STAGE_LABELS, JOB_STATUS_LABELS } from "@/constants/labels";

export interface OpsJobMonitorCardProps {
  jobs: AsyncJobRecord[];
  onCancelJob: (jobId: string) => void;
}

type JobFilter = "all" | "active" | "failed" | "succeeded";

export const OpsJobMonitorCard: React.FC<OpsJobMonitorCardProps> = React.memo(
  ({ jobs, onCancelJob }) => {
    const [statusFilter, setStatusFilter] = useState<JobFilter>("all");
    const [expandedErrors, setExpandedErrors] = useState<Record<string, boolean>>({});

    const counts = useMemo(() => {
      let active = 0;
      let failed = 0;
      let succeeded = 0;
      for (const j of jobs) {
        if (j.status === "queued" || j.status === "running") active += 1;
        else if (j.status === "failed") failed += 1;
        else if (j.status === "succeeded") succeeded += 1;
      }
      return { all: jobs.length, active, failed, succeeded };
    }, [jobs]);

    const filteredJobs = useMemo(() => {
      if (statusFilter === "all") return jobs;
      if (statusFilter === "active") {
        return jobs.filter((j) => j.status === "queued" || j.status === "running");
      }
      return jobs.filter((j) => j.status === statusFilter);
    }, [jobs, statusFilter]);

    return (
      <section className="rounded-lg border border-slate-200 bg-white p-5">
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <h2 className="text-base font-bold text-slate-900">异步任务队列监控 (ops.db)</h2>
          <div className="inline-flex rounded-md border border-slate-200 bg-slate-100 p-0.5 text-[11px]">
            {(
              [
                ["all", `全部 (${counts.all})`],
                ["active", `运行中 (${counts.active})`],
                ["failed", `失败 (${counts.failed})`],
                ["succeeded", `已完成 (${counts.succeeded})`],
              ] as const
            ).map(([key, label]) => (
              <button
                key={key}
                type="button"
                onClick={() => setStatusFilter(key)}
                className={`rounded px-2.5 py-1 font-medium transition ${
                  statusFilter === key
                    ? "bg-white text-slate-900"
                    : "text-slate-600 hover:text-slate-900"
                }`}
              >
                {label}
              </button>
            ))}
          </div>
        </div>

        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead className="border-b border-slate-200 bg-slate-50/70 text-slate-500">
              <tr>
                <th className="px-2 py-2">任务 ID / 创建时间</th>
                <th className="px-2 py-2">类型</th>
                <th className="px-2 py-2">锁级别</th>
                <th className="px-2 py-2">状态</th>
                <th className="min-w-[160px] px-2 py-2">进度 / 阶段</th>
                <th className="max-w-[260px] px-2 py-2">错误信息</th>
                <th className="px-2 py-2 text-right">操作</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {filteredJobs.map((job) => {
                const isActive = job.status === "queued" || job.status === "running";
                const isErrExpanded = Boolean(expandedErrors[job.job_id]);
                const errMsg = job.error_message || "";
                const isLongErr = errMsg.length > 60;
                const pct = Math.max(0, Math.min(100, job.progress_pct ?? 0));

                return (
                  <tr key={job.job_id} className="hover:bg-slate-50/70">
                    <td className="px-2 py-2">
                      <div className="font-mono text-slate-800">{job.job_id.slice(0, 12)}</div>
                      {job.created_at && (
                        <div className="font-mono text-[10px] text-slate-400">
                          {job.created_at.slice(5, 19).replace("T", " ")}
                        </div>
                      )}
                    </td>
                    <td className="px-2 py-2 font-mono font-medium text-slate-900">
                      {job.job_type}
                    </td>
                    <td className="px-2 py-2 font-mono text-slate-500">{job.lock_class}</td>
                    <td className="px-2 py-2">
                      <span
                        className={`inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[11px] font-semibold ${
                          job.status === "succeeded"
                            ? "bg-emerald-100 text-emerald-800"
                            : job.status === "failed"
                              ? "bg-red-100 text-red-700"
                              : isActive
                                ? "bg-amber-100 text-amber-800"
                                : "bg-slate-100 text-slate-700"
                        }`}
                      >
                        {isActive && (
                          <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-amber-600" />
                        )}
                        {JOB_STATUS_LABELS[job.status] || job.status}
                      </span>
                    </td>
                    <td className="px-2 py-2">
                      <div className="flex items-center justify-between gap-2 font-mono text-[11px]">
                        <span className="text-slate-600">
                          {job.stage ? JOB_STAGE_LABELS[job.stage] || job.stage : "-"}
                        </span>
                        <span className="font-semibold text-slate-800">{pct}%</span>
                      </div>
                      <div className="mt-1 h-1.5 w-full overflow-hidden rounded-full bg-slate-100">
                        <div
                          className={`h-full rounded-full transition-all duration-300 ${
                            job.status === "failed"
                              ? "bg-red-500"
                              : job.status === "succeeded"
                                ? "bg-emerald-500"
                                : "bg-slate-900"
                          }`}
                          style={{ width: `${isActive ? Math.max(4, pct) : pct}%` }}
                        />
                      </div>
                    </td>
                    <td className="max-w-[260px] px-2 py-2 text-red-600">
                      {errMsg ? (
                        <div>
                          <span
                            className={
                              isErrExpanded ? "whitespace-pre-wrap break-all" : "block truncate"
                            }
                          >
                            {errMsg}
                          </span>
                          {isLongErr && (
                            <button
                              type="button"
                              onClick={() =>
                                setExpandedErrors((prev) => ({
                                  ...prev,
                                  [job.job_id]: !prev[job.job_id],
                                }))
                              }
                              className="mt-0.5 text-[10px] text-slate-500 underline hover:text-slate-800"
                            >
                              {isErrExpanded ? "收起" : "展开全部"}
                            </button>
                          )}
                        </div>
                      ) : (
                        <span className="text-slate-300">-</span>
                      )}
                    </td>
                    <td className="px-2 py-2 text-right">
                      {isActive && (
                        <button
                          type="button"
                          onClick={() => onCancelJob(job.job_id)}
                          className="rounded border border-red-200 bg-red-50 px-2 py-0.5 text-[11px] font-medium text-red-700 transition hover:bg-red-100"
                        >
                          取消
                        </button>
                      )}
                    </td>
                  </tr>
                );
              })}
              {filteredJobs.length === 0 && (
                <tr>
                  <td colSpan={7} className="py-6 text-center text-slate-400">
                    {statusFilter === "all" ? "暂无历史后台任务" : "当前筛选条件下暂无任务"}
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </section>
    );
  }
);
