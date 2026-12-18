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
      <section className="space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-[#e5e7eb] pb-4">
          <h1 className="text-lg font-semibold tracking-tight text-[#111317]">
            SQLite 健康状态与运维操作
          </h1>
          <div className="flex flex-wrap gap-2">
            <button
              type="button"
              disabled={submitJobMut.isPending}
              onClick={() => submitJobMut.mutate({ job_type: "sync_market" })}
              className="h-8 rounded-md bg-[#111317] px-3 text-xs font-medium text-white transition hover:bg-[#262a33] disabled:opacity-50"
            >
              同步行情日线
            </button>
            <button
              type="button"
              disabled={backupMut.isPending}
              onClick={() => backupMut.mutate()}
              className="h-8 rounded-md border border-[#e5e7eb] bg-white px-3 text-xs font-medium text-[#111317] transition hover:border-[#d1d5db] hover:bg-[#f7f7f8] disabled:opacity-50"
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
              className="h-8 rounded-md border border-[#e5e7eb] bg-white px-3 text-xs font-medium text-[#111317] transition hover:border-[#d1d5db] hover:bg-[#f7f7f8] disabled:opacity-50"
            >
              清理过期快照 (Prune)
            </button>
            <button
              type="button"
              disabled={submitJobMut.isPending}
              onClick={() => submitJobMut.mutate({ job_type: "data_vacuum" })}
              className="h-8 rounded-md border border-[#e5e7eb] bg-white px-3 text-xs font-medium text-[#111317] transition hover:border-[#d1d5db] hover:bg-[#f7f7f8] disabled:opacity-50"
            >
              空间压缩 (VACUUM)
            </button>
          </div>
        </div>

        <div className="grid grid-cols-4 overflow-hidden rounded-lg border border-[#e5e7eb] bg-white sm:grid-cols-8 lg:grid-cols-12">
          <div className="col-span-2 flex flex-col gap-1 px-5 py-4 sm:col-span-4 lg:col-span-3">
            <div className="text-[11px] font-medium text-[#646a73]">quick_check</div>
            <div
              className={`font-mono text-base font-semibold ${
                dh?.quick_check_ok ? "text-green-600" : "text-red-600"
              }`}
            >
              {dh ? (dh.quick_check_ok ? "OK" : dh.quick_check) : "—"}
            </div>
          </div>
          <div className="col-span-2 flex flex-col gap-1 border-l border-[#e5e7eb] px-5 py-4 sm:col-span-4 lg:col-span-3">
            <div className="text-[11px] font-medium text-[#646a73]">Schema 版本</div>
            <div className="font-mono text-base font-semibold text-[#111317]">
              v{dh?.schema_version ?? "—"}
            </div>
          </div>
          <div className="col-span-2 flex flex-col gap-1 border-t border-[#e5e7eb] px-5 py-4 sm:col-span-4 lg:col-span-3 lg:border-l lg:border-t-0">
            <div className="text-[11px] font-medium text-[#646a73]">主库 / WAL 大小</div>
            <div className="font-mono text-base font-semibold text-[#111317]">
              {dh ? `${formatBytes(dh.db_size_bytes)} / ${formatBytes(dh.wal_size_bytes)}` : "—"}
            </div>
          </div>
          <div className="col-span-2 flex flex-col gap-1 border-l border-t border-[#e5e7eb] px-5 py-4 sm:col-span-4 lg:col-span-3 lg:border-t-0">
            <div className="text-[11px] font-medium text-[#646a73]">最新交易日历</div>
            <div className="font-mono text-base font-semibold text-[#111317]">
              {dh?.latest_trading_date || "—"}
            </div>
          </div>
        </div>
      </section>

      <div className="grid grid-cols-1 gap-6 lg:grid-cols-12">
        <div className="lg:col-span-6">
          <DataAuditCard
            auditMode={auditMode}
            onAuditModeChange={setAuditMode}
            audit={auditQuery.data}
          />
        </div>

        <div className="lg:col-span-6">
          <BackupsAndRestoreCard
            backups={backups}
            customRestorePath={customRestorePath}
            onCustomRestorePathChange={setCustomRestorePath}
            restorePending={restoreMut.isPending}
            onRequestRestore={handleRequestRestore}
          />
        </div>
      </div>

      <OpsJobMonitorCard jobs={jobs} onCancelJob={handleCancelJob} />
    </div>
  );
};
