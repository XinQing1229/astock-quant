import React from "react";
import { Link } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Activity, Database, Layers, XCircle, ArrowLeft } from "lucide-react";
import {
  cancelAdminJob,
  fetchAdminHealth,
  fetchAdminJobs,
  fetchAdminReleases,
} from "../../api/client";
import { JOB_STAGE_LABELS } from "../../theme/chartTokens";

export const AdminShellPage: React.FC = () => {
  const queryClient = useQueryClient();
  const healthQ = useQuery({ queryKey: ["admin-health"], queryFn: fetchAdminHealth });
  const releasesQ = useQuery({ queryKey: ["admin-releases"], queryFn: fetchAdminReleases });
  const jobsQ = useQuery({
    queryKey: ["admin-jobs"],
    queryFn: () => fetchAdminJobs(30),
    refetchInterval: 4000,
  });

  const handleCancel = async (jobId: string) => {
    await cancelAdminJob(jobId);
    await queryClient.invalidateQueries({ queryKey: ["admin-jobs"] });
  };

  return (
    <div className="min-h-screen bg-slate-100 text-slate-900">
      <header className="bg-slate-900 text-white px-6 py-3.5 flex items-center justify-between">
        <div className="flex items-center gap-3">
          <span className="font-bold tracking-tight">AStock Quant 研究与运维后台</span>
          {healthQ.data?.active_release && (
            <span className="px-2 py-0.5 rounded bg-emerald-600 text-xs font-mono">
              当前生产 {healthQ.data.active_release.version_tag}
            </span>
          )}
        </div>
        <Link
          to="/front"
          className="inline-flex items-center gap-1.5 text-xs text-slate-300 hover:text-white"
        >
          <ArrowLeft className="w-3.5 h-3.5" />
          返回极简前台
        </Link>
      </header>

      <main className="max-w-6xl mx-auto p-6 space-y-5">
        <div className="rounded-xl border border-sky-200 bg-sky-50 px-4 py-3 text-xs text-sky-900">
          系统健康、发布版本一览与异步作业队列监控视图。
        </div>

        <section className="grid grid-cols-1 md:grid-cols-3 gap-4">
          <div className="rounded-xl bg-white border border-slate-200 p-4 shadow-xs">
            <div className="flex items-center gap-2 text-xs text-slate-500">
              <Database className="w-4 h-4" />
              SQLite 健康状态
            </div>
            <div className="mt-2 text-lg font-bold">
              {healthQ.data?.quick_check_ok ? "正常 (OK)" : "检查中 / 异常"}
            </div>
            <div className="text-xs text-slate-500 mt-1">
              Schema v{healthQ.data?.schema_version ?? "-"}
            </div>
          </div>

          <div className="rounded-xl bg-white border border-slate-200 p-4 shadow-xs">
            <div className="flex items-center gap-2 text-xs text-slate-500">
              <Layers className="w-4 h-4" />
              已发布版本数
            </div>
            <div className="mt-2 text-lg font-bold">
              {releasesQ.data?.length ?? 0} 个版本
            </div>
            <div className="text-xs text-slate-500 mt-1">
              当前激活：{healthQ.data?.active_release?.version_tag || "-"}
            </div>
          </div>

          <div className="rounded-xl bg-white border border-slate-200 p-4 shadow-xs">
            <div className="flex items-center gap-2 text-xs text-slate-500">
              <Activity className="w-4 h-4" />
              异步作业队列 (ops.db)
            </div>
            <div className="mt-2 text-lg font-bold">
              运行中 {healthQ.data?.running_jobs ?? 0} / 排队 {healthQ.data?.queued_jobs ?? 0}
            </div>
            <div className="text-xs text-slate-500 mt-1">
              维护模式：{healthQ.data?.maintenance.in_maintenance ? "开启 (503)" : "关闭"}
            </div>
          </div>
        </section>

        <section className="rounded-xl bg-white border border-slate-200 shadow-xs overflow-hidden">
          <div className="px-5 py-3 border-b border-slate-200 font-bold text-sm">
            最近异步作业（data/ops.db）
          </div>
          <div className="overflow-x-auto">
            <table className="w-full text-xs text-left">
              <thead className="bg-slate-50 text-slate-500 border-b border-slate-200">
                <tr>
                  <th className="px-4 py-2">任务 ID</th>
                  <th className="px-4 py-2">类型</th>
                  <th className="px-4 py-2">状态 / 阶段</th>
                  <th className="px-4 py-2 text-right">进度</th>
                  <th className="px-4 py-2">创建时间</th>
                  <th className="px-4 py-2 text-right">操作</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {(jobsQ.data ?? []).map((j) => (
                  <tr key={j.job_id}>
                    <td className="px-4 py-2 font-mono">{j.job_id.slice(0, 10)}</td>
                    <td className="px-4 py-2 font-medium">{j.job_type}</td>
                    <td className="px-4 py-2">
                      {j.status} · {JOB_STAGE_LABELS[j.stage || ""] || j.stage || "-"}
                    </td>
                    <td className="px-4 py-2 text-right font-mono">{j.progress_pct ?? 0}%</td>
                    <td className="px-4 py-2 font-mono text-slate-500">
                      {(j.created_at || "").slice(0, 19).replace("T", " ")}
                    </td>
                    <td className="px-4 py-2 text-right">
                      {(j.status === "queued" || j.status === "running") && (
                        <button
                          type="button"
                          onClick={() => handleCancel(j.job_id)}
                          className="inline-flex items-center gap-1 text-red-600 hover:text-red-800 cursor-pointer"
                        >
                          <XCircle className="w-3.5 h-3.5" />
                          取消
                        </button>
                      )}
                    </td>
                  </tr>
                ))}
                {(jobsQ.data ?? []).length === 0 && (
                  <tr>
                    <td colSpan={6} className="px-4 py-6 text-center text-slate-400">
                      暂无异步作业记录。
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>
        </section>
      </main>
    </div>
  );
};
