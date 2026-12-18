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
    <section className="space-y-3">
      <div className="flex items-baseline gap-2">
        <h2 className="text-sm font-semibold tracking-tight text-[#111317]">
          Top {candidates.length} 观察候选
        </h2>
      </div>
      <div className="quant-table-wrap">
        <table className="quant-table min-w-[860px] table-fixed">
          <colgroup>
            <col style={{ width: "20%" }} />
            <col style={{ width: "9%" }} />
            <col style={{ width: "17%" }} />
            <col style={{ width: "54%" }} />
          </colgroup>
          <thead>
            <tr>
              <th>标的</th>
              <th className="text-right">评分</th>
              <th className="text-right">现价 / 涨跌</th>
              <th className="!pl-8">核心理由</th>
            </tr>
          </thead>
          <tbody>
            {candidates.map((c) => (
              <tr
                key={c.code}
                onClick={() => onSelectSymbol(c.code)}
                className={`cursor-pointer ${
                  selectedSymbol === c.code ? "bg-[#eceef1]" : "hover:bg-[#f7f7f8]"
                }`}
              >
                <td className="truncate font-medium text-[#111317]">
                  {c.name}{" "}
                  <span className="font-mono text-[11px] font-normal text-[#646a73]">
                    {c.code}
                  </span>
                </td>
                <td className="text-right font-mono font-semibold text-[#111317]">
                  {c.score.toFixed(1)}
                </td>
                <td
                  className={`text-right font-mono ${
                    c.change_pct >= 0 ? "text-red-600" : "text-green-600"
                  }`}
                >
                  <span className="pnl-pair">
                    <span>{formatPrice(c.price)}</span>
                    <span className="pnl-pct">({formatPct(c.change_pct, true)})</span>
                  </span>
                </td>
                <td className="!pl-8 text-[#4b525c]">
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
