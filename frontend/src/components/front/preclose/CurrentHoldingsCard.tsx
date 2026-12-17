import React from "react";
import type { HoldingView } from "@/api/client";
import { formatMoney, formatPct, formatPrice } from "@/lib/format";
import { getStrategyCapabilities } from "@/constants/strategyCapabilities";
import { renderEtfEngineAndPremiumCell } from "./etfHelpers";

export const CurrentHoldingsCard: React.FC<{
  holdings: HoldingView[];
  selectedSymbol: string | null;
  isEtfRotation?: boolean;
  onSelectSymbol: (code: string) => void;
}> = ({ holdings, selectedSymbol, isEtfRotation = false, onSelectSymbol }) => {
  if (holdings.length === 0) {
    return (
      <section className="flex items-center justify-between rounded-lg border border-slate-200 bg-white px-4 py-3">
        <h2 className="text-sm font-semibold text-slate-900">
          当前持仓
          <span className="ml-1.5 font-mono text-xs font-normal text-slate-500">0 只</span>
        </h2>
        <span className="text-xs text-slate-400">当前空仓</span>
      </section>
    );
  }

  return (
    <section className="overflow-hidden rounded-lg border border-slate-200 bg-white">
      <div className="border-b border-slate-200 px-4 py-3">
        <h2 className="text-sm font-semibold text-slate-900">
          当前持仓
          <span className="ml-1.5 font-mono text-xs font-normal text-slate-500">
            {holdings.length} 只
          </span>
        </h2>
      </div>
      <div className="overflow-x-auto">
        <table className="w-full text-left text-xs">
          <thead className="border-b border-slate-200 bg-slate-50/80 text-[11px] font-medium text-slate-500">
            <tr>
              <th className="px-4 py-2.5">标的</th>
              <th className="px-4 py-2.5 text-right">总股 / 可卖</th>
              <th className="px-4 py-2.5 text-right">成本 / 现价</th>
              <th className="px-4 py-2.5 text-right">持有金额</th>
              <th className="px-4 py-2.5 text-right">今日盈亏</th>
              <th className="px-4 py-2.5 text-right">浮盈亏</th>
              <th className="px-4 py-2.5 text-right">
                {getStrategyCapabilities(isEtfRotation).riskColumnHeader}
              </th>
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-100">
            {holdings.map((h) => {
              const holdingAmount =
                typeof h.market_value === "number" && Number.isFinite(h.market_value)
                  ? h.market_value
                  : h.total_shares * h.last_price;
              const hasDailyPnl = typeof h.daily_pnl === "number" && Number.isFinite(h.daily_pnl);
              const dailyPnlVal = hasDailyPnl ? Number(h.daily_pnl) : 0;
              const dailyPnlPctVal =
                typeof h.daily_pnl_pct === "number" && Number.isFinite(h.daily_pnl_pct)
                  ? Number(h.daily_pnl_pct)
                  : 0;
              return (
                <tr
                  key={h.code}
                  onClick={() => onSelectSymbol(h.code)}
                  className={`cursor-pointer transition ${
                    selectedSymbol === h.code ? "bg-slate-100/90" : "hover:bg-slate-50/80"
                  }`}
                >
                  <td className="px-4 py-2.5 font-medium text-slate-900">
                    {h.name} <span className="font-mono text-[11px] text-slate-400">{h.code}</span>
                    {h.protected_holding && (
                      <span className="ml-1.5 rounded bg-amber-50 px-1.5 py-0.5 text-[10px] font-medium text-amber-800 ring-1 ring-inset ring-amber-200">
                        保护态
                      </span>
                    )}
                  </td>
                  <td className="px-4 py-2.5 text-right font-mono text-slate-700">
                    {h.total_shares} / {h.available_shares}
                  </td>
                  <td className="px-4 py-2.5 text-right font-mono text-slate-700">
                    {formatPrice(h.avg_cost)} / {formatPrice(h.last_price)}
                  </td>
                  <td className="px-4 py-2.5 text-right font-mono font-medium text-slate-900">
                    {formatMoney(holdingAmount)}
                  </td>
                  <td
                    className={`px-4 py-2.5 text-right font-mono font-semibold ${
                      !hasDailyPnl
                        ? "text-slate-400"
                        : dailyPnlVal >= 0
                          ? "text-red-600"
                          : "text-green-600"
                    }`}
                  >
                    {hasDailyPnl
                      ? `${formatMoney(dailyPnlVal, true)} (${formatPct(dailyPnlPctVal, true)})`
                      : "—"}
                  </td>
                  <td
                    className={`px-4 py-2.5 text-right font-mono font-semibold ${
                      h.unrealized_pnl >= 0 ? "text-red-600" : "text-green-600"
                    }`}
                  >
                    {formatMoney(h.unrealized_pnl, true)} ({formatPct(h.unrealized_pnl_pct, true)})
                  </td>
                  <td className="px-4 py-2.5 text-right font-mono text-slate-700">
                    {isEtfRotation
                      ? renderEtfEngineAndPremiumCell(
                          h.engine_type,
                          h.engine_label,
                          h.target_weight,
                          h.etf_premium_rate
                        )
                      : `${formatPrice(h.hard_stop_price)} / ${formatPrice(h.trailing_stop_price)}`}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </section>
  );
};
