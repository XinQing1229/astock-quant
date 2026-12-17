import React from "react";
import type { TopCandidateView } from "@/api/client";
import { formatPct, formatPrice } from "@/lib/format";

export const TopCandidatesCard: React.FC<{
  candidates: TopCandidateView[];
  selectedSymbol: string | null;
  onSelectSymbol: (code: string) => void;
}> = ({ candidates, selectedSymbol, onSelectSymbol }) => {
  if (candidates.length === 0) return null;
  return (
    <section className="overflow-hidden rounded-lg border border-slate-200 bg-white">
      <div className="border-b border-slate-200 px-4 py-3">
        <h2 className="text-sm font-semibold text-slate-900">Top {candidates.length} 观察候选</h2>
      </div>
      <div className="overflow-x-auto">
        <table className="w-full text-left text-xs">
          <thead className="border-b border-slate-200 bg-slate-50/80 text-[11px] font-medium text-slate-500">
            <tr>
              <th className="px-4 py-2.5">标的</th>
              <th className="px-4 py-2.5 text-right">评分</th>
              <th className="px-4 py-2.5 text-right">现价 / 涨跌</th>
              <th className="px-4 py-2.5">核心理由</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-100">
            {candidates.map((c) => (
              <tr
                key={c.code}
                onClick={() => onSelectSymbol(c.code)}
                className={`cursor-pointer transition ${
                  selectedSymbol === c.code ? "bg-slate-100/90" : "hover:bg-slate-50/80"
                }`}
              >
                <td className="px-4 py-2.5 font-medium text-slate-900">
                  {c.name} <span className="font-mono text-[11px] text-slate-400">{c.code}</span>
                </td>
                <td className="px-4 py-2.5 text-right font-mono font-semibold text-slate-900">
                  {c.score.toFixed(1)}
                </td>
                <td
                  className={`px-4 py-2.5 text-right font-mono ${
                    c.change_pct >= 0 ? "text-red-600" : "text-green-600"
                  }`}
                >
                  {formatPrice(c.price)} ({formatPct(c.change_pct, true)})
                </td>
                <td className="px-4 py-2.5 text-slate-600">
                  {c.reasons?.slice(0, 2).join("；") || "-"}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
};
