import React from "react";

export interface ReviewDeltaView {
  prev_report_date?: string;
  new_top_candidates?: Array<{
    code: string;
    name: string;
    curr_rank: number;
    delta_rank: number;
    curr_score: number;
  }>;
  action_transitions?: Array<{
    code: string;
    name: string;
    prev_action: string;
    curr_action: string;
    curr_score: number;
  }>;
  trigger_reviews?: Array<{
    code: string;
    name: string;
    status_note: string;
    buy_triggered: boolean;
    sell_triggered: boolean;
  }>;
}

interface ReviewSignalDeltaSectionProps {
  delta: ReviewDeltaView;
  selectedSymbol: string | null;
  onSelectSymbol: (code: string) => void;
}

export const ReviewSignalDeltaSection: React.FC<ReviewSignalDeltaSectionProps> = ({
  delta,
  selectedSymbol,
  onSelectSymbol,
}) => (
  <section className="overflow-hidden rounded-lg border border-slate-200 bg-white">
    <div className="border-b border-slate-200 px-4 py-3">
      <h2 className="text-sm font-semibold text-slate-900">
        信号变化
        <span className="ml-1.5 font-mono text-xs font-normal text-slate-500">
          Delta vs {delta.prev_report_date || "上日"}
        </span>
      </h2>
    </div>
    <div className="grid grid-cols-1 divide-y divide-slate-200 md:grid-cols-2 md:divide-x md:divide-y-0">
      <div>
        <div className="border-b border-slate-100 bg-slate-50/80 px-4 py-2 text-[11px] font-medium text-slate-500">
          新进 Top 观察候选
        </div>
        {delta.new_top_candidates && delta.new_top_candidates.length > 0 ? (
          <table className="w-full text-left text-xs">
            <tbody className="divide-y divide-slate-100">
              {delta.new_top_candidates.slice(0, 6).map((it) => (
                <tr
                  key={it.code}
                  onClick={() => onSelectSymbol(it.code)}
                  className={`cursor-pointer transition ${
                    selectedSymbol === it.code ? "bg-slate-100/90" : "hover:bg-slate-50/80"
                  }`}
                >
                  <td className="px-4 py-2 font-medium text-slate-900">
                    {it.name}{" "}
                    <span className="font-mono text-[11px] text-slate-400">{it.code}</span>
                  </td>
                  <td className="px-3 py-2 text-right font-mono text-[11px] text-slate-500">
                    #{it.curr_rank}
                  </td>
                  <td className="px-4 py-2 text-right font-mono font-semibold text-slate-800">
                    {it.curr_score.toFixed(1)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        ) : (
          <div className="px-4 py-4 text-xs text-slate-400">暂无新进候选</div>
        )}
      </div>

      <div>
        <div className="border-b border-slate-100 bg-slate-50/80 px-4 py-2 text-[11px] font-medium text-slate-500">
          动作状态切换
        </div>
        {delta.action_transitions && delta.action_transitions.length > 0 ? (
          <table className="w-full text-left text-xs">
            <tbody className="divide-y divide-slate-100">
              {delta.action_transitions.slice(0, 6).map((it) => (
                <tr
                  key={it.code}
                  onClick={() => onSelectSymbol(it.code)}
                  className={`cursor-pointer transition ${
                    selectedSymbol === it.code ? "bg-slate-100/90" : "hover:bg-slate-50/80"
                  }`}
                >
                  <td className="px-4 py-2 font-medium text-slate-900">
                    {it.name}{" "}
                    <span className="font-mono text-[11px] text-slate-400">{it.code}</span>
                  </td>
                  <td className="px-4 py-2 text-right font-mono text-[11px]">
                    <span className="text-slate-400">{it.prev_action}</span>
                    <span className="mx-1.5 text-slate-300">→</span>
                    <span
                      className={
                        it.curr_action === "BUY"
                          ? "font-semibold text-red-600"
                          : it.curr_action === "SELL"
                            ? "font-semibold text-green-600"
                            : "font-medium text-slate-600"
                      }
                    >
                      {it.curr_action}
                    </span>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        ) : (
          <div className="px-4 py-4 text-xs text-slate-400">暂无动作切换</div>
        )}
      </div>
    </div>
  </section>
);
