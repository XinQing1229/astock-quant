import React from "react";
import type { BackupFileEntry } from "@/api/client";

export function formatBytes(bytes: number): string {
  if (!bytes || bytes <= 0) return "0 B";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

export interface BackupsAndRestoreCardProps {
  backups: BackupFileEntry[];
  customRestorePath: string;
  onCustomRestorePathChange: (path: string) => void;
  restorePending: boolean;
  onRequestRestore: (path: string) => void;
}

export const BackupsAndRestoreCard: React.FC<BackupsAndRestoreCardProps> = ({
  backups,
  customRestorePath,
  onCustomRestorePathChange,
  restorePending,
  onRequestRestore,
}) => (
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
        onChange={(e) => onCustomRestorePathChange(e.target.value)}
        className="flex-1 rounded-lg border border-slate-300 px-2.5 py-1.5 font-mono text-xs"
      />
      <button
        type="button"
        disabled={restorePending || !customRestorePath.trim()}
        onClick={() => onRequestRestore(customRestorePath)}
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
          {backups.map((bk) => (
            <tr key={bk.path}>
              <td className="py-1.5 pr-2 font-mono text-slate-800">{bk.filename}</td>
              <td className="py-1.5 pr-2 font-mono text-slate-500">
                {formatBytes(bk.size_bytes)}
              </td>
              <td className="py-1.5 text-right">
                <button
                  type="button"
                  disabled={restorePending}
                  onClick={() => onRequestRestore(bk.path)}
                  className="rounded border border-red-200 bg-red-50 px-2 py-0.5 text-[11px] font-medium text-red-700 hover:bg-red-100"
                >
                  恢复此备份
                </button>
              </td>
            </tr>
          ))}
          {backups.length === 0 && (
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
);
