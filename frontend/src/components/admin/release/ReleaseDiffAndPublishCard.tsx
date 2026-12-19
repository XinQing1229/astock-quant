import React, { useState } from "react";
import type { DraftDiffResponse } from "@/api/client";
import { DIFF_CHANGE_LABELS } from "@/constants/labels";
import { isEtfRotationStrategy } from "@/constants/strategyCapabilities";

export interface ReleaseDiffAndPublishCardProps {
  strategyKey?: string;
  isActiveStrategy?: boolean;
  diff?: DraftDiffResponse;
  dirty: boolean;
  resetToken?: number;
  publishPending: boolean;
  onPublish: (note: string) => void;
}

export const ReleaseDiffAndPublishCard: React.FC<ReleaseDiffAndPublishCardProps> = React.memo(
  ({
    strategyKey,
    isActiveStrategy = true,
    diff,
    dirty,
    resetToken = 0,
    publishPending,
    onPublish,
  }) => {
    const [noteState, setNoteState] = useState<{ token: number; value: string }>({
      token: resetToken,
      value: "",
    });
    const publishNote = noteState.token === resetToken ? noteState.value : "";

    return (
      <section
        id="release-diff"
        className="scroll-mt-20 rounded-lg border border-slate-200 bg-white p-5"
      >
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <div>
            <h2 className="text-base font-bold text-slate-900">
              {isActiveStrategy
                ? `草稿 vs 当前生产 (${diff?.active_version_tag ?? "-"}) 结构化差异`
                : `草稿 vs 本策略生效版 (${diff?.active_version_tag ?? "-"}) 结构化差异`}
            </h2>
            <p className="text-xs text-slate-500">
              共检测到 <strong className="text-slate-900">{diff?.total_changes ?? 0}</strong> 项差异
              {diff &&
                ((diff.universe_added ?? []).length > 0 ||
                  (diff.universe_removed ?? []).length > 0) && (
                  <span>
                    {" "}
                    · 标的池新增 {(diff.universe_added ?? []).length} 只 / 移除{" "}
                    {(diff.universe_removed ?? []).length} 只
                  </span>
                )}
            </p>
          </div>
        </div>

        {diff && (diff.protected_holdings_warning ?? []).length > 0 && (
          <div className="mb-3 rounded-md border border-amber-200 border-l-2 border-l-amber-500 bg-amber-50/80 px-3 py-2 text-xs text-amber-900">
            <strong>脱池持仓保护提醒：</strong>当前持仓标的{" "}
            <span className="font-mono">{(diff.protected_holdings_warning ?? []).join(", ")}</span>{" "}
            不在新草稿标的池中。发布后它们将自动进入「保护态」（
            {isEtfRotationStrategy(strategyKey)
              ? "仅允许按策略退出，禁止新开仓或加仓"
              : "仅监控硬止损/移动止盈与退出，禁止开仓或加仓"}
            ）。
          </div>
        )}

        {diff && (diff.items ?? []).length > 0 ? (
          <div className="mb-4 max-h-64 overflow-auto rounded-lg border border-slate-200">
            <table className="w-full text-left text-xs">
              <thead className="sticky top-0 border-b border-slate-200 bg-slate-50 text-slate-600">
                <tr>
                  <th className="px-3 py-2">分组</th>
                  <th className="px-3 py-2">字段路径</th>
                  <th className="px-3 py-2">变更类型</th>
                  <th className="px-3 py-2">
                    {isActiveStrategy ? "旧值（生产）" : "旧值（本策略生效）"}
                  </th>
                  <th className="px-3 py-2">新值（草稿）</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {(diff.items ?? []).map((item, idx) => (
                  <tr key={`${item.section}-${item.path}-${idx}`} className="hover:bg-slate-50/70">
                    <td className="px-3 py-1.5 font-mono text-slate-500">{item.section}</td>
                    <td className="px-3 py-1.5 font-mono font-medium text-slate-900">
                      {item.path}
                    </td>
                    <td className="px-3 py-1.5">
                      <span
                        className={`rounded px-1.5 py-0.5 text-[11px] font-semibold ${
                          item.change_type === "added"
                            ? "bg-sky-50 text-sky-700"
                            : item.change_type === "removed"
                              ? "bg-slate-200 text-slate-700"
                              : "bg-amber-50 text-amber-700"
                        }`}
                      >
                        {DIFF_CHANGE_LABELS[item.change_type] || item.change_type}
                      </span>
                    </td>
                    <td className="px-3 py-1.5 font-mono text-slate-500">
                      {JSON.stringify(item.old_value)}
                    </td>
                    <td className="px-3 py-1.5 font-mono font-semibold text-slate-900">
                      {JSON.stringify(item.new_value)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <p className="mb-4 text-xs text-slate-500">
            {isActiveStrategy
              ? "当前草稿与生产版本完全一致，无未发布变更。"
              : "当前草稿与本策略生效版本完全一致，无未发布变更。"}
          </p>
        )}

        <div className="flex flex-wrap items-center gap-3">
          <input
            type="text"
            aria-label="发布变更说明"
            placeholder={
              isEtfRotationStrategy(strategyKey)
                ? "必填：填写本次发布变更说明（例如：调整 Core/Satellite 配比至 75/25，收紧单标上限至 50%）"
                : "必填：填写本次发布变更说明（例如：调整因子权重或风控参数）"
            }
            value={publishNote}
            onChange={(e) => setNoteState({ token: resetToken, value: e.target.value })}
            className="min-w-[280px] flex-1 rounded-md border border-slate-200 px-3 py-2 text-xs focus:border-slate-900 focus:outline-none focus:ring-1 focus:ring-slate-900"
          />
          <button
            type="button"
            disabled={
              publishPending || dirty || !publishNote.trim() || (diff?.total_changes ?? 0) === 0
            }
            onClick={() => onPublish(publishNote)}
            className="rounded-md bg-slate-900 px-4 py-2 text-xs font-semibold text-white transition hover:bg-slate-800 disabled:opacity-40"
          >
            {publishPending
              ? "发布中..."
              : isActiveStrategy
                ? "发布到生产"
                : `发布 ${strategyKey ?? "本策略"} 新版本`}
          </button>
        </div>
        {dirty && (
          <p className="mt-1.5 text-[11px] text-amber-700">
            检测到表单有未保存修改，请先点击「保存草稿」后再执行发布。
          </p>
        )}
      </section>
    );
  }
);
