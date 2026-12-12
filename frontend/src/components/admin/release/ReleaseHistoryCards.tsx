import React, { useState } from "react";
import type { ReleaseAuditEntry, ReleaseMeta } from "@/api/client";

export interface ReleaseHistoryCardsProps {
  releases: ReleaseMeta[];
  auditEntries: ReleaseAuditEntry[];
  resetToken?: number;
  rollbackPending: boolean;
  onRequestRollback: (releaseId: number, versionTag: string, note: string) => void;
}

export const ReleaseHistoryCards: React.FC<ReleaseHistoryCardsProps> = React.memo(
  ({ releases, auditEntries, resetToken = 0, rollbackPending, onRequestRollback }) => {
    const [noteState, setNoteState] = useState<{ token: number; value: string }>({
      token: resetToken,
      value: "",
    });
    const rollbackNote = noteState.token === resetToken ? noteState.value : "";

    return (
      <div className="grid grid-cols-1 gap-5 lg:grid-cols-2">
        <section className="rounded-lg border border-slate-200 bg-white p-5">
          <div className="mb-3 flex items-center justify-between gap-2">
            <h2 className="text-base font-bold text-slate-900">历史版本与一键回滚</h2>
            <input
              type="text"
              placeholder="可选：回滚原因备注"
              value={rollbackNote}
              onChange={(e) => setNoteState({ token: resetToken, value: e.target.value })}
              className="w-44 rounded-md border border-slate-200 px-2.5 py-1 text-xs focus:border-slate-900 focus:outline-none"
            />
          </div>
          <div className="overflow-x-auto">
            <table className="w-full text-left text-xs">
              <thead className="border-b border-slate-200 text-slate-500">
                <tr>
                  <th className="py-2 pr-3">版本</th>
                  <th className="py-2 pr-3">标的数</th>
                  <th className="py-2 pr-3">发布说明</th>
                  <th className="py-2 pr-3">发布时间</th>
                  <th className="py-2 text-right">操作</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {releases.map((rel) => (
                  <tr key={rel.release_id} className="hover:bg-slate-50/70">
                    <td className="py-2 pr-3 font-mono font-semibold">
                      {rel.version_tag}{" "}
                      {rel.is_global_active ? (
                        <span className="ml-1 rounded bg-emerald-100 px-1.5 py-0.5 text-[10px] text-emerald-800">
                          线上生产
                        </span>
                      ) : rel.is_active ? (
                        <span className="ml-1 rounded bg-sky-100 px-1.5 py-0.5 text-[10px] text-sky-800">
                          本策略生效
                        </span>
                      ) : null}
                    </td>
                    <td className="py-2 pr-3 font-mono">{rel.universe_count}</td>
                    <td className="py-2 pr-3 text-slate-700">{rel.note || "-"}</td>
                    <td className="py-2 pr-3 font-mono text-slate-500">
                      {rel.created_at ? rel.created_at.slice(0, 19).replace("T", " ") : "-"}
                    </td>
                    <td className="py-2 text-right">
                      {!rel.is_active && (
                        <button
                          type="button"
                          disabled={rollbackPending}
                          onClick={() =>
                            onRequestRollback(rel.release_id, rel.version_tag, rollbackNote)
                          }
                          className="rounded border border-red-200 bg-red-50 px-2 py-1 text-[11px] font-medium text-red-700 transition hover:bg-red-100"
                        >
                          回滚到此版
                        </button>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>

        <section className="rounded-lg border border-slate-200 bg-white p-5">
          <h2 className="mb-3 text-base font-bold text-slate-900">发布与回滚审计日志</h2>
          <div className="max-h-72 overflow-y-auto">
            <table className="w-full text-left text-xs">
              <thead className="sticky top-0 border-b border-slate-200 bg-white text-slate-500">
                <tr>
                  <th className="py-2 pr-2">动作</th>
                  <th className="py-2 pr-2">版本流转</th>
                  <th className="py-2 pr-2">说明</th>
                  <th className="py-2">时间</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {auditEntries.map((entry, i) => (
                  <tr key={entry.audit_id ?? i} className="hover:bg-slate-50/70">
                    <td className="py-2 pr-2">
                      <span
                        className={`rounded px-1.5 py-0.5 text-[11px] font-semibold ${
                          entry.action === "rollback"
                            ? "bg-amber-100 text-amber-800"
                            : entry.action === "switch_strategy"
                              ? "bg-indigo-100 text-indigo-800"
                              : "bg-emerald-100 text-emerald-800"
                        }`}
                      >
                        {entry.action}
                      </span>
                    </td>
                    <td className="py-2 pr-2 font-mono text-slate-700">
                      {entry.from_release_id ? `#${entry.from_release_id}` : "init"} → #
                      {entry.to_release_id}
                    </td>
                    <td className="py-2 pr-2 text-slate-700">{entry.note || "-"}</td>
                    <td className="py-2 font-mono text-slate-500">
                      {entry.created_at ? entry.created_at.slice(0, 19).replace("T", " ") : "-"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      </div>
    );
  }
);
