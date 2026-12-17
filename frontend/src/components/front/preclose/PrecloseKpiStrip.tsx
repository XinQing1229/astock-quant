import React from "react";
import { formatMoney, formatPct } from "@/lib/format";

export const PrecloseKpiStrip: React.FC<{
  summary: Record<string, number | string>;
}> = ({ summary }) => {
  const totalEquity = Number(summary.total_equity);
  const cash = Number(summary.cash);
  const cashRatio =
    Number.isFinite(totalEquity) && totalEquity > 0 && Number.isFinite(cash)
      ? cash / totalEquity
      : 0;
  const marketValue =
    summary.market_value !== undefined
      ? Number(summary.market_value)
      : Number.isFinite(totalEquity) && Number.isFinite(cash)
        ? Math.max(0, totalEquity - cash)
        : 0;
  const positionRatio = Number(summary.position_ratio);
  const hasDailyPnl =
    summary.daily_pnl !== undefined &&
    summary.daily_pnl !== null &&
    Number.isFinite(Number(summary.daily_pnl));
  const dailyPnl = hasDailyPnl ? Number(summary.daily_pnl) : 0;
  const dailyPnlPct =
    summary.daily_pnl_pct !== undefined &&
    summary.daily_pnl_pct !== null &&
    Number.isFinite(Number(summary.daily_pnl_pct))
      ? Number(summary.daily_pnl_pct)
      : 0;

  return (
    <section className="grid grid-cols-2 divide-y divide-slate-200 overflow-hidden rounded-lg border border-slate-200 bg-white sm:grid-cols-3 lg:grid-cols-5 lg:divide-x lg:divide-y-0">
      <div className="px-4 py-3">
        <div className="text-[11px] font-medium text-slate-500">总资产</div>
        <div className="mt-1 font-mono text-base font-semibold text-slate-900">
          {formatMoney(totalEquity)}
        </div>
      </div>
      <div className="px-4 py-3">
        <div className="text-[11px] font-medium text-slate-500">持仓市值</div>
        <div className="mt-1 font-mono text-base font-semibold text-slate-900">
          {formatMoney(marketValue)}{" "}
          <span className="text-xs font-medium text-slate-500">({formatPct(positionRatio)})</span>
        </div>
      </div>
      <div className="px-4 py-3">
        <div className="text-[11px] font-medium text-slate-500">可用现金</div>
        <div className="mt-1 font-mono text-base font-semibold text-slate-900">
          {formatMoney(cash)}{" "}
          <span className="text-xs font-medium text-slate-500">({formatPct(cashRatio)})</span>
        </div>
      </div>
      <div className="px-4 py-3">
        <div className="text-[11px] font-medium text-slate-500">今日盈亏</div>
        {hasDailyPnl ? (
          <div
            className={`mt-1 font-mono text-base font-semibold ${
              dailyPnl >= 0 ? "text-red-600" : "text-green-600"
            }`}
          >
            {formatMoney(dailyPnl, true)}{" "}
            <span className="text-xs font-medium">({formatPct(dailyPnlPct, true)})</span>
          </div>
        ) : (
          <div className="mt-1 font-mono text-base font-semibold text-slate-400">—</div>
        )}
      </div>
      <div className="px-4 py-3">
        <div className="text-[11px] font-medium text-slate-500">累计盈亏</div>
        <div
          className={`mt-1 font-mono text-base font-semibold ${
            Number(summary.total_pnl) >= 0 ? "text-red-600" : "text-green-600"
          }`}
        >
          {formatMoney(Number(summary.total_pnl), true)}{" "}
          <span className="text-xs font-medium">
            ({formatPct(Number(summary.total_pnl_pct), true)})
          </span>
        </div>
      </div>
    </section>
  );
};
