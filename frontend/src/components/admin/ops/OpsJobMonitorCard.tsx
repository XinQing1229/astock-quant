import React from "react";
import type { AsyncJobRecord } from "@/api/client";
import { JOB_STAGE_LABELS, JOB_STATUS_LABELS } from "@/theme/chartTokens";

export interface OpsJobMonitorCardProps {
  jobs: AsyncJobRecord[];
  onCancelJob: (jobId: string) => void;
}

export const OpsJobMonitorCard: React.FC<OpsJobMonitorCardProps> = ({
  jobs,
  onCancelJob,
}) => (
  <section className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm">
    <h2 className="mb-3 text-base font-bold text-slate-900">异步任务队列监控 (ops.db)</h2>
    <div className="overflow-x-auto">
      <table className="w-full text-left text-xs">
        <thead className="border-b border-slate-200 text-slate-500">
          <tr>
            <th className="py-2 pr-3">任务 ID</th>
            <th className="py-2 pr-3">类型</th>
            <th className="py-2 pr-3">锁级别</th>
            <th className="py-2 pr-3">状态</th>
            <th className="py-2 pr-3">进度 / 阶段</th>
            <th className="py-2 pr-3">错误信息</th>
            <th className="py-2 text-right">操作</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-slate-100">
          {jobs.map((job) => (
            <tr key={job.job_id}>
              <td className="py-2 pr-3 font-mono text-slate-700">{job.job_id.slice(0, 12)}</td>
              <td className="py-2 pr-3 font-mono font-medium">{job.job_type}</td>
              <td className="py-2 pr-3 font-mono text-slate-500">{job.lock_class}</td>
              <td className="py-2 pr-3">
                <span
                  className={`rounded px-1.5 py-0.5 text-[11px] font-semibold ${
                    job.status === "succeeded"
                      ? "bg-emerald-100 text-emerald-800"
                      : job.status === "failed"
                        ? "bg-red-100 text-red-700"
                        : job.status === "running"
                          ? "bg-amber-100 text-amber-800"
                          : "bg-slate-100 text-slate-700"
                  }`}
                >
                  {JOB_STATUS_LABELS[job.status] || job.status}
                </span>
              </td>
              <td className="py-2 pr-3 font-mono">
                {job.progress_pct}%{" "}
                {job.stage ? `(${JOB_STAGE_LABELS[job.stage] || job.stage})` : ""}
              </td>
              <td className="py-2 pr-3 text-red-600">{job.error_message || "-"}</td>
              <td className="py-2 text-right">
                {(job.status === "queued" || job.status === "running") && (
                  <button
                    type="button"
                    onClick={() => onCancelJob(job.job_id)}
                    className="text-xs text-red-600 hover:underline"
                  >
                    取消
                  </button>
                )}
              </td>
            </tr>
          ))}
          {jobs.length === 0 && (
            <tr>
              <td colSpan={7} className="py-6 text-center text-slate-400">
                暂无历史后台任务
              </td>
            </tr>
          )}
        </tbody>
      </table>
    </div>
  </section>
);
