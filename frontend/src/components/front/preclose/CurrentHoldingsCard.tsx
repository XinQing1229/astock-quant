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
      <section className="space-y-3">
        <div className="flex items-baseline gap-2">
          <h2 className="text-sm font-semibold tracking-tight text-[#111317]">当前持仓</h2>
          <span className="font-mono text-xs text-[#646a73]">0 只</span>
        </div>
        <div className="rounded-lg border border-[#e5e7eb] bg-white px-5 py-4 text-xs text-[#646a73]">
          当前空仓
        </div>
      </section>
    );
  }

  return (
    <section className="space-y-3">
      <div className="flex items-baseline gap-2">
        <h2 className="text-sm font-semibold tracking-tight text-[#111317]">当前持仓</h2>
        <span className="font-mono text-xs text-[#646a73]">{holdings.length} 只</span>
      </div>
      <div className="quant-table-wrap">
        <table className="quant-table min-w-[1040px] table-fixed">
          <colgroup>
            <col style={{ width: "17%" }} />
            <col style={{ width: "12%" }} />
            <col style={{ width: "12%" }} />
            <col style={{ width: "10%" }} />
            <col style={{ width: "16%" }} />
            <col style={{ width: "16%" }} />
            <col style={{ width: "17%" }} />
          </colgroup>
          <thead>
            <tr>
              <th>标的</th>
              <th className="text-right">总股 / 可卖</th>
              <th className="text-right">成本 / 现价</th>
              <th className="text-right">持有金额</th>
              <th className="text-right">今日盈亏</th>
              <th className="text-right">浮盈亏</th>
              <th className="text-right">
                {getStrategyCapabilities(isEtfRotation).riskColumnHeader}
              </th>
            </tr>
          </thead>
          <tbody>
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
                  className={`cursor-pointer ${
                    selectedSymbol === h.code ? "bg-[#eceef1]" : "hover:bg-[#f7f7f8]"
                  }`}
                >
                  <td className="truncate font-medium text-[#111317]">
                    {h.name}{" "}
                    <span className="font-mono text-[11px] font-normal text-[#646a73]">
                      {h.code}
                    </span>
                    {h.protected_holding && (
                      <span className="ml-1.5 rounded border border-amber-200 bg-amber-50 px-1.5 py-0.5 text-[10px] font-medium text-amber-800">
                        保护态
                      </span>
                    )}
                  </td>
                  <td className="text-right font-mono text-[#111317]">
                    {h.total_shares.toLocaleString()} / {h.available_shares.toLocaleString()}
                  </td>
                  <td className="text-right font-mono text-[#111317]">
                    {formatPrice(h.avg_cost)} / {formatPrice(h.last_price)}
                  </td>
                  <td className="text-right font-mono font-medium text-[#111317]">
                    {formatMoney(holdingAmount)}
                  </td>
                  <td
                    className={`text-right font-mono font-semibold ${
                      !hasDailyPnl
                        ? "text-[#646a73]"
                        : dailyPnlVal >= 0
                          ? "text-red-600"
                          : "text-green-600"
                    }`}
                  >
                    {hasDailyPnl ? (
                      <span className="pnl-pair">
                        <span>{formatMoney(dailyPnlVal, true)}</span>
                        <span className="pnl-pct">({formatPct(dailyPnlPctVal, true)})</span>
                      </span>
                    ) : (
                      "—"
                    )}
                  </td>
                  <td
                    className={`text-right font-mono font-semibold ${
                      h.unrealized_pnl >= 0 ? "text-red-600" : "text-green-600"
                    }`}
                  >
                    <span className="pnl-pair">
                      <span>{formatMoney(h.unrealized_pnl, true)}</span>
                      <span className="pnl-pct">({formatPct(h.unrealized_pnl_pct, true)})</span>
                    </span>
                  </td>
                  <td className="text-right font-mono text-[#111317]">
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
