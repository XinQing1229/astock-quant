import React, { useCallback, useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  cancelAdminJob,
  createAdminBackup,
  fetchAdminBackups,
  fetchAdminDataAudit,
  fetchAdminDataHealth,
  fetchAdminJobs,
  restoreAdminDatabase,
  submitAdminJob,
} from "@/api/client";
import { invalidateOpsQueries, queryKeys } from "@/api/queryKeys";
import { BackupsAndRestoreCard } from "@/components/admin/ops/BackupsAndRestoreCard";
import { formatBytes } from "@/lib/format";
import { DataAuditCard } from "@/components/admin/ops/DataAuditCard";
import { OpsJobMonitorCard } from "@/components/admin/ops/OpsJobMonitorCard";
import { ConfirmDialog } from "@/components/common/ConfirmDialog";
import { FeedbackBanner } from "@/components/common/FeedbackBanner";
import { useFeedback } from "@/hooks/useFeedback";

export const OpsJobsPage: React.FC = () => {
  const qc = useQueryClient();
  const [auditMode, setAuditMode] = useState<"database" | "preclose">("database");
  const [customRestorePath, setCustomRestorePath] = useState("");
  const [pendingRestorePath, setPendingRestorePath] = useState<string | null>(null);
  const { feedback, showSuccess, showError, clearFeedback } = useFeedback();

  const healthQuery = useQuery({
    queryKey: queryKeys.admin.dataHealth,
    queryFn: ({ signal }) => fetchAdminDataHealth(signal),
  });

  const auditQuery = useQuery({
    queryKey: queryKeys.admin.dataAudit(auditMode),
    queryFn: ({ signal }) => fetchAdminDataAudit(auditMode, signal),
  });

  const backupsQuery = useQuery({
    queryKey: queryKeys.admin.backups,
    queryFn: ({ signal }) => fetchAdminBackups(signal),
  });

  const jobsQuery = useQuery({
    queryKey: queryKeys.admin.jobs,
    queryFn: ({ signal }) => fetchAdminJobs(50, signal),
    refetchInterval: (query) => {
      const list = query.state.data ?? [];
      const hasActive = list.some((j) => j.status === "queued" || j.status === "running");
      return hasActive ? 3000 : 30_000;
    },
  });

  const refreshAll = useCallback(() => {
    void invalidateOpsQueries(qc);
  }, [qc]);

  const backupMut = useMutation({
    mutationFn: createAdminBackup,
    onSuccess: (bk) => {
      showSuccess(`已创建数据库备份 ${bk.filename}（${formatBytes(bk.size_bytes)}）。`);
      refreshAll();
    },
    onError: (err) => showError(err, "备份失败"),
  });

  const restoreMut = useMutation({
    mutationFn: (path: string) => restoreAdminDatabase(path),
    onSuccess: (res) => {
      setCustomRestorePath("");
      if (res.mode === "supervisor") {
        showSuccess(
          `已排期父进程冷恢复任务（作业 ID: ${res.job_id || "-"}），系统将短暂进入 503 维护态并自动重启服务与 Worker。`
        );
      } else {
        showSuccess(
          `安全冷恢复成功（校验: ${res.quick_check}），已自动保留恢复前副本 ${res.safety_backup || "-"}。`
        );
      }
      refreshAll();
    },
    onError: (err) => showError(err, "恢复失败", "恢复被拦截："),
  });

  const submitJobMut = useMutation({
    mutationFn: (req: { job_type: string; payload?: Record<string, unknown> }) =>
      submitAdminJob({ job_type: req.job_type, payload: req.payload ?? {}, cooldown_sec: 0 }),
    onSuccess: (res) => {
      showSuccess(`已入队异步任务 ${res.job.job_type}（${res.job.job_id}）。`);
      refreshAll();
    },
    onError: (err) => showError(err, "提交失败"),
  });

  const cancelMut = useMutation({
    mutationFn: cancelAdminJob,
    onSuccess: () => {
      showSuccess("已发送取消指令。");
      refreshAll();
    },
  });

  const { mutate: cancelJob } = cancelMut;

  const handleCancelJob = useCallback(
    (jobId: string) => {
      cancelJob(jobId);
    },
    [cancelJob]
  );

  const handleRequestRestore = useCallback((targetPath: string) => {
    const trimmed = targetPath.trim();
    if (!trimmed) return;
    setPendingRestorePath(trimmed);
  }, []);

  const backups = useMemo(() => backupsQuery.data ?? [], [backupsQuery.data]);
  const jobs = useMemo(() => jobsQuery.data ?? [], [jobsQuery.data]);
  const dh = healthQuery.data;

  return (
    <div className="space-y-6">
      <FeedbackBanner feedback={feedback} onDismiss={clearFeedback} />
      <ConfirmDialog
        open={Boolean(pendingRestorePath)}
        title="确认执行数据库冷恢复"
        description={`确认要从以下备份执行数据库冷恢复吗？\n\n${pendingRestorePath || ""}\n\n恢复前系统会自动备份当前主库，并在恢复期间短暂进入 503 维护态。`}
        confirmLabel="确认恢复"
        tone="danger"
        pending={restoreMut.isPending}
        onCancel={() => setPendingRestorePath(null)}
        onConfirm={() => {
          if (!pendingRestorePath) return;
          const target = pendingRestorePath;
          setPendingRestorePath(null);
          restoreMut.mutate(target);
        }}
      />

      {/* Database Health & Quick Actions */}
      <section className="rounded-lg border border-slate-200 bg-white p-5">
        <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
          <div>
            <h2 className="text-base font-bold text-slate-900">SQLite 健康状态与运维操作</h2>
            <p className="text-xs text-slate-500">
              所有耗时同步、清理与压缩均通过独立 ops.db 异步队列执行，避免阻塞 14:30–14:55
              尾盘决策窗口。
            </p>
          </div>
          <div className="flex flex-wrap gap-2">
            <button
              type="button"
              disabled={submitJobMut.isPending}
              onClick={() => submitJobMut.mutate({ job_type: "sync_market" })}
              className="rounded-lg bg-slate-900 px-3 py-1.5 text-xs font-semibold text-white hover:bg-slate-800"
            >
              同步行情日线
            </button>
            <button
              type="button"
              disabled={backupMut.isPending}
              onClick={() => backupMut.mutate()}
              className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50"
            >
              {backupMut.isPending ? "备份中..." : "立即创建备份"}
            </button>
            <button
              type="button"
              disabled={submitJobMut.isPending}
              onClick={() =>
                submitJobMut.mutate({
                  job_type: "data_prune",
                  payload: { keep_signal_days: 90, keep_intraday_days: 30 },
                })
              }
              className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50"
            >
              清理过期快照 (Prune)
            </button>
            <button
              type="button"
              disabled={submitJobMut.isPending}
              onClick={() => submitJobMut.mutate({ job_type: "data_vacuum" })}
              className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50"
            >
              空间压缩 (VACUUM)
            </button>
          </div>
        </div>

        <div className="grid grid-cols-2 divide-y divide-slate-200 overflow-hidden rounded-lg border border-slate-200 sm:grid-cols-4 sm:divide-x sm:divide-y-0">
          <div className="bg-slate-50/50 px-3.5 py-2.5">
            <div className="text-[11px] text-slate-500">quick_check</div>
            <div
              className={`mt-1 text-sm font-bold ${
                dh?.quick_check_ok ? "text-emerald-700" : "text-red-600"
              }`}
            >
              {dh ? (dh.quick_check_ok ? "OK" : dh.quick_check) : "-"}
            </div>
          </div>
          <div className="bg-slate-50/50 px-3.5 py-2.5">
            <div className="text-[11px] text-slate-500">Schema 版本</div>
            <div className="mt-1 font-mono text-sm font-bold text-slate-900">
              v{dh?.schema_version ?? "-"}
            </div>
          </div>
          <div className="bg-slate-50/50 px-3.5 py-2.5">
            <div className="text-[11px] text-slate-500">主库 / WAL 大小</div>
            <div className="mt-1 font-mono text-sm font-bold text-slate-900">
              {dh ? `${formatBytes(dh.db_size_bytes)} / ${formatBytes(dh.wal_size_bytes)}` : "-"}
            </div>
          </div>
          <div className="bg-slate-50/50 px-3.5 py-2.5">
            <div className="text-[11px] text-slate-500">最新交易日历</div>
            <div className="mt-1 font-mono text-sm font-bold text-slate-900">
              {dh?.latest_trading_date || "-"}
            </div>
          </div>
        </div>
      </section>

      <div className="grid grid-cols-1 gap-5 lg:grid-cols-2">
        <DataAuditCard
          auditMode={auditMode}
          onAuditModeChange={setAuditMode}
          audit={auditQuery.data}
        />

        <BackupsAndRestoreCard
          backups={backups}
          customRestorePath={customRestorePath}
          onCustomRestorePathChange={setCustomRestorePath}
          restorePending={restoreMut.isPending}
          onRequestRestore={handleRequestRestore}
        />
      </div>

      <OpsJobMonitorCard jobs={jobs} onCancelJob={handleCancelJob} />
    </div>
  );
};
