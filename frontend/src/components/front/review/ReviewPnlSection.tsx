import React from "react";
import { formatMoney, formatPct } from "@/lib/format";

export interface DailyPnlPos {
  code: string;
  name: string;
  prev_shares: number;
  curr_shares: number;
  holding_pnl: number;
  intraday_trade_pnl: number;
  fees: number;
  net_pnl: number;
  contribution_bps: number;
}

export type DailyPnlBreakdownView = Record<string, number | string> & {
  positions?: DailyPnlPos[];
};

interface ReviewPnlSectionProps {
  pnl: DailyPnlBreakdownView;
  selectedSymbol: string | null;
  onSelectSymbol: (code: string) => void;
}

export const ReviewPnlSection: React.FC<ReviewPnlSectionProps> = ({
  pnl,
  selectedSymbol,
  onSelectSymbol,
}) => (
  <section className="overflow-hidden rounded-lg border border-slate-200 bg-white">
    <div className="flex flex-wrap items-center justify-between gap-3 px-4 py-3">
      <div className="flex items-center gap-3">
        <h2 className="text-sm font-semibold text-slate-900">当日盈亏拆解与基准超额</h2>
        {(!pnl.positions || pnl.positions.length === 0) && (
          <span className="text-xs text-slate-400">当日无持仓或成交盈亏明细</span>
        )}
      </div>
      <div className="flex items-center gap-4 font-mono text-xs">
        <span
          className={`font-semibold ${
            Number(pnl.total_daily_pnl) >= 0 ? "text-red-600" : "text-green-600"
          }`}
        >
          当日净盈亏 {formatMoney(Number(pnl.total_daily_pnl), true)} (
          {formatPct(Number(pnl.total_daily_return), true)})
        </span>
        <span className="text-slate-600">
          基准超额 {formatPct(Number(pnl.excess_vs_benchmark), true)}
        </span>
      </div>
    </div>
    {pnl.positions && pnl.positions.length > 0 && (
      <div className="overflow-x-auto border-t border-slate-200">
        <table className="w-full text-left text-xs">
          <thead className="border-b border-slate-200 bg-slate-50/80 text-[11px] font-medium text-slate-500">
            <tr>
              <th className="px-4 py-2.5">标的</th>
              <th className="px-4 py-2.5 text-right">前→今股数</th>
              <th className="px-4 py-2.5 text-right">持有盈亏</th>
              <th className="px-4 py-2.5 text-right">净盈亏</th>
              <th className="px-4 py-2.5 text-right">贡献 (bps)</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-100">
            {pnl.positions.map((p) => (
              <tr
                key={p.code}
                onClick={() => onSelectSymbol(p.code)}
                className={`cursor-pointer transition ${
                  selectedSymbol === p.code ? "bg-slate-100/90" : "hover:bg-slate-50/80"
                }`}
              >
                <td className="px-4 py-2.5 font-medium text-slate-900">
                  {p.name} <span className="font-mono text-[11px] text-slate-400">{p.code}</span>
                </td>
                <td className="px-4 py-2.5 text-right font-mono text-slate-700">
                  {p.prev_shares} → {p.curr_shares}
                </td>
                <td className="px-4 py-2.5 text-right font-mono text-slate-700">
                  {formatMoney(p.holding_pnl, true)}
                </td>
                <td
                  className={`px-4 py-2.5 text-right font-mono font-semibold ${
                    p.net_pnl >= 0 ? "text-red-600" : "text-green-600"
                  }`}
                >
                  {formatMoney(p.net_pnl, true)}
                </td>
                <td className="px-4 py-2.5 text-right font-mono text-slate-700">
                  {p.contribution_bps >= 0 ? "+" : ""}
                  {p.contribution_bps.toFixed(1)}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    )}
  </section>
);
