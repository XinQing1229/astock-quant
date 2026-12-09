import React, { useState } from "react";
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
} from "../../api/client";

function formatBytes(bytes: number): string {
  if (!bytes || bytes <= 0) return "0 B";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

export const OpsJobsPage: React.FC = () => {
  const qc = useQueryClient();
  const [auditMode, setAuditMode] = useState<"database" | "preclose">("database");
  const [customRestorePath, setCustomRestorePath] = useState("");
  const [feedback, setFeedback] = useState<{ kind: "ok" | "err"; text: string } | null>(null);

  const healthQuery = useQuery({
    queryKey: ["admin-data-health"],
    queryFn: fetchAdminDataHealth,
  });

  const auditQuery = useQuery({
    queryKey: ["admin-data-audit", auditMode],
    queryFn: () => fetchAdminDataAudit(auditMode),
  });

  const backupsQuery = useQuery({
    queryKey: ["admin-backups"],
    queryFn: fetchAdminBackups,
  });

  const jobsQuery = useQuery({
    queryKey: ["admin-jobs"],
    queryFn: () => fetchAdminJobs(50),
    refetchInterval: 5000,
  });

  const refreshAll = () => {
    void qc.invalidateQueries({ queryKey: ["admin-data-health"] });
    void qc.invalidateQueries({ queryKey: ["admin-data-audit"] });
    void qc.invalidateQueries({ queryKey: ["admin-backups"] });
    void qc.invalidateQueries({ queryKey: ["admin-jobs"] });
    void qc.invalidateQueries({ queryKey: ["admin-health"] });
  };

  const backupMut = useMutation({
    mutationFn: createAdminBackup,
    onSuccess: (bk) => {
      setFeedback({
        kind: "ok",
        text: `已创建数据库备份 ${bk.filename}（${formatBytes(bk.size_bytes)}）。`,
      });
      refreshAll();
    },
    onError: (err) => {
      setFeedback({ kind: "err", text: err instanceof Error ? err.message : "备份失败" });
    },
  });

  const restoreMut = useMutation({
    mutationFn: (path: string) => restoreAdminDatabase(path),
    onSuccess: (res) => {
      setCustomRestorePath("");
      if (res.mode === "supervisor") {
        setFeedback({
          kind: "ok",
          text: `已排期父进程冷恢复任务（作业 ID: ${res.job_id || "-"}），系统将短暂进入 503 维护态并自动重启服务与 Worker。`,
        });
      } else {
        setFeedback({
          kind: "ok",
          text: `安全冷恢复成功（校验: ${res.quick_check}），已自动保留恢复前副本 ${res.safety_backup || "-"}。`,
        });
      }
      refreshAll();
    },
    onError: (err) => {
      setFeedback({
        kind: "err",
        text: err instanceof Error ? `恢复被拦截：${err.message}` : "恢复失败",
      });
    },
  });

  const submitJobMut = useMutation({
    mutationFn: (req: { job_type: string; payload?: Record<string, unknown> }) =>
      submitAdminJob({ job_type: req.job_type, payload: req.payload ?? {}, cooldown_sec: 0 }),
    onSuccess: (res) => {
      setFeedback({
        kind: "ok",
        text: `已入队异步任务 ${res.job.job_type}（${res.job.job_id}）。`,
      });
      refreshAll();
    },
    onError: (err) => {
      setFeedback({ kind: "err", text: err instanceof Error ? err.message : "提交失败" });
    },
  });

  const cancelMut = useMutation({
    mutationFn: cancelAdminJob,
    onSuccess: () => {
      setFeedback({ kind: "ok", text: "已发送取消指令。" });
      refreshAll();
    },
  });

  const dh = healthQuery.data;
  const audit = auditQuery.data;

  const handleRequestRestore = (targetPath: string) => {
    const trimmed = targetPath.trim();
    if (!trimmed) return;
    const confirmed = window.confirm(
      `确认要从以下备份执行数据库冷恢复吗？\n\n${trimmed}\n\n恢复前系统会自动备份当前主库，并在恢复期间短暂进入 503 维护态。`
    );
    if (!confirmed) return;
    restoreMut.mutate(trimmed);
  };

  return (
    <div className="space-y-6">
      {feedback && (
        <div
          role="status"
          className={`flex items-center justify-between rounded-xl border px-4 py-3 text-sm ${
            feedback.kind === "ok"
              ? "border-emerald-200 bg-emerald-50 text-emerald-800"
              : "border-red-200 bg-red-50 text-red-700"
          }`}
        >
          <span>{feedback.text}</span>
          <button
            type="button"
            onClick={() => setFeedback(null)}
            className="text-xs underline opacity-75"
          >
            关闭
          </button>
        </div>
      )}

      {/* Database Health & Quick Actions */}
      <section className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm">
        <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
          <div>
            <h2 className="text-base font-bold text-slate-900">SQLite 健康状态与运维操作</h2>
            <p className="text-xs text-slate-500">
              所有耗时同步、清理与压缩均通过独立 ops.db 异步队列执行，避免阻塞 14:30–14:55 尾盘决策窗口。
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

        <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
          <div className="rounded-lg border border-slate-100 bg-slate-50 p-3">
            <div className="text-[11px] text-slate-500">quick_check</div>
            <div
              className={`mt-1 text-sm font-bold ${
                dh?.quick_check_ok ? "text-emerald-700" : "text-red-600"
              }`}
            >
              {dh ? (dh.quick_check_ok ? "OK" : dh.quick_check) : "-"}
            </div>
          </div>
          <div className="rounded-lg border border-slate-100 bg-slate-50 p-3">
            <div className="text-[11px] text-slate-500">Schema 版本</div>
            <div className="mt-1 font-mono text-sm font-bold text-slate-900">
              v{dh?.schema_version ?? "-"}
            </div>
          </div>
          <div className="rounded-lg border border-slate-100 bg-slate-50 p-3">
            <div className="text-[11px] text-slate-500">主库 / WAL 大小</div>
            <div className="mt-1 font-mono text-sm font-bold text-slate-900">
              {dh ? `${formatBytes(dh.db_size_bytes)} / ${formatBytes(dh.wal_size_bytes)}` : "-"}
            </div>
          </div>
          <div className="rounded-lg border border-slate-100 bg-slate-50 p-3">
            <div className="text-[11px] text-slate-500">最新交易日历</div>
            <div className="mt-1 font-mono text-sm font-bold text-slate-900">
              {dh?.latest_trading_date || "-"}
            </div>
          </div>
        </div>
      </section>

      {/* Data Quality Audit & Safe Restore */}
      <div className="grid grid-cols-1 gap-6 lg:grid-cols-2">
        <section className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm">
          <div className="mb-3 flex items-center justify-between">
            <h2 className="text-base font-bold text-slate-900">数据质量审计</h2>
            <div className="flex gap-1.5">
              {(["database", "preclose"] as const).map((m) => (
                <button
                  key={m}
                  type="button"
                  onClick={() => setAuditMode(m)}
                  className={`rounded-md px-2.5 py-1 text-xs font-medium ${
                    auditMode === m
                      ? "bg-slate-900 text-white"
                      : "bg-slate-100 text-slate-700 hover:bg-slate-200"
                  }`}
                >
                  {m === "database" ? "全库审计" : "尾盘就绪审计"}
                </button>
              ))}
            </div>
          </div>

          {audit ? (
            <div className="space-y-3 text-xs">
              <div className="grid grid-cols-3 gap-2">
                <div className="rounded bg-slate-50 p-2">
                  <div className="text-slate-500">标的总数</div>
                  <div className="font-mono text-sm font-bold">{audit.total_symbols}</div>
                </div>
                <div className="rounded bg-slate-50 p-2">
                  <div className="text-slate-500">K 线总数</div>
                  <div className="font-mono text-sm font-bold">{audit.total_bars}</div>
                </div>
                <div className="rounded bg-slate-50 p-2">
                  <div className="text-slate-500">最新日线</div>
                  <div className="font-mono text-sm font-bold">
                    {audit.latest_trade_date || "-"}
                  </div>
                </div>
              </div>
              {audit.issues && audit.issues.length > 0 ? (
                <ul className="max-h-48 space-y-1.5 overflow-y-auto">
                  {audit.issues.map((iss, idx) => (
                    <li
                      key={`${iss.category}-${idx}`}
                      className={`rounded border px-2.5 py-1.5 ${
                        iss.severity === "ERROR"
                          ? "border-red-200 bg-red-50 text-red-700"
                          : "border-amber-200 bg-amber-50 text-amber-800"
                      }`}
                    >
                      <span className="font-semibold">[{iss.severity}]</span> {iss.message}
                    </li>
                  ))}
                </ul>
              ) : (
                <p className="rounded-lg border border-emerald-200 bg-emerald-50 px-3 py-2 text-emerald-800">
                  未发现数据质量异常。
                </p>
              )}
            </div>
          ) : (
            <p className="text-xs text-slate-400">正在加载审计报告...</p>
          )}
        </section>

        <section className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm">
          <h2 className="mb-1 text-base font-bold text-slate-900">备份列表与安全冷恢复</h2>
          <p className="mb-3 text-xs text-slate-500">
            恢复前强制执行 PRAGMA integrity_check + Schema 兼容校验，损坏文件将被 400 拦截，恢复前自动备份当前主库。
          </p>

          <div className="mb-3 flex gap-2">
            <input
              type="text"
              placeholder="或输入本地备份路径进行校验并恢复..."
              value={customRestorePath}
              onChange={(e) => setCustomRestorePath(e.target.value)}
              className="flex-1 rounded-lg border border-slate-300 px-2.5 py-1.5 font-mono text-xs"
            />
            <button
              type="button"
              disabled={restoreMut.isPending || !customRestorePath.trim()}
              onClick={() => handleRequestRestore(customRestorePath)}
              className="rounded-lg bg-red-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-red-700 disabled:opacity-40"
            >
              安全恢复
            </button>
          </div>

          <div className="max-h-52 overflow-y-auto">
            <table className="w-full text-left text-xs">
              <thead className="border-b border-slate-200 text-slate-500">
                <tr>
                  <th className="py-1.5 pr-2">备份文件</th>
                  <th className="py-1.5 pr-2">大小</th>
                  <th className="py-1.5 text-right">操作</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {(backupsQuery.data ?? []).map((bk) => (
                  <tr key={bk.path}>
                    <td className="py-1.5 pr-2 font-mono text-slate-800">{bk.filename}</td>
                    <td className="py-1.5 pr-2 font-mono text-slate-500">
                      {formatBytes(bk.size_bytes)}
                    </td>
                    <td className="py-1.5 text-right">
                      <button
                        type="button"
                        disabled={restoreMut.isPending}
                        onClick={() => handleRequestRestore(bk.path)}
                        className="rounded border border-red-200 bg-red-50 px-2 py-0.5 text-[11px] font-medium text-red-700 hover:bg-red-100"
                      >
                        恢复此备份
                      </button>
                    </td>
                  </tr>
                ))}
                {(backupsQuery.data ?? []).length === 0 && (
                  <tr>
                    <td colSpan={3} className="py-4 text-center text-slate-400">
                      暂无滚动备份，可点击上方「立即创建备份」。
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>
        </section>
      </div>

      {/* Async Job Monitor */}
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
              {(jobsQuery.data ?? []).map((job) => (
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
                      {job.status}
                    </span>
                  </td>
                  <td className="py-2 pr-3 font-mono">
                    {job.progress_pct}% {job.stage ? `(${job.stage})` : ""}
                  </td>
                  <td className="py-2 pr-3 text-red-600">{job.error_message || "-"}</td>
                  <td className="py-2 text-right">
                    {(job.status === "queued" || job.status === "running") && (
                      <button
                        type="button"
                        onClick={() => cancelMut.mutate(job.job_id)}
                        className="text-xs text-red-600 hover:underline"
                      >
                        取消
                      </button>
                    )}
                  </td>
                </tr>
              ))}
              {(jobsQuery.data ?? []).length === 0 && (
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
    </div>
  );
};
