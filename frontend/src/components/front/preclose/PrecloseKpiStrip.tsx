import React from "react";
import { formatMoney, formatPct } from "@/lib/format";

export const PrecloseKpiStrip: React.FC<{
  summary: Record<string, number | string>;
}> = ({ summary }) => {
  const totalEquity = Number(summary.total_equity);
  const cash = Number(summary.cash);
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
  const totalPnl = Number(summary.total_pnl);
  const totalPnlPct = Number(summary.total_pnl_pct);

  return (
    <section
      aria-label="账户核心指标"
      className="grid grid-cols-4 overflow-hidden rounded-lg border border-[#e5e7eb] bg-white sm:grid-cols-8 lg:grid-cols-12"
    >
      <div className="col-span-2 flex flex-col gap-1.5 px-5 py-4 sm:col-span-4 lg:col-span-3">
        <span className="text-[11px] font-medium text-[#646a73]">总资产</span>
        <span className="font-mono text-[22px] font-semibold leading-tight tracking-tight text-[#111317]">
          {formatMoney(totalEquity)}
        </span>
      </div>

      <div className="col-span-2 flex flex-col gap-1.5 border-l border-[#e5e7eb] px-5 py-4 sm:col-span-4 lg:col-span-3">
        <span className="text-[11px] font-medium text-[#646a73]">仓位结构</span>
        <span className="font-mono text-[22px] font-semibold leading-tight tracking-tight text-[#111317]">
          {formatPct(positionRatio)}
        </span>
        <span className="flex flex-wrap items-center gap-1.5 font-mono text-xs text-[#4b525c]">
          <span>市值 {formatMoney(marketValue)}</span>
          <span className="text-[#d1d5db]">·</span>
          <span>现金 {formatMoney(cash)}</span>
        </span>
      </div>

      <div className="col-span-2 flex flex-col gap-1.5 border-t border-[#e5e7eb] px-5 py-4 sm:col-span-4 lg:col-span-3 lg:border-l lg:border-t-0">
        <span className="text-[11px] font-medium text-[#646a73]">今日盈亏</span>
        {hasDailyPnl ? (
          <>
            <span
              className={`font-mono text-[22px] font-semibold leading-tight tracking-tight ${
                dailyPnl >= 0 ? "text-red-600" : "text-green-600"
              }`}
            >
              {formatMoney(dailyPnl, true)}
            </span>
            <span
              className={`font-mono text-xs font-medium ${
                dailyPnl >= 0 ? "text-red-600" : "text-green-600"
              }`}
            >
              {formatPct(dailyPnlPct, true)}
            </span>
          </>
        ) : (
          <span className="font-mono text-[22px] font-semibold leading-tight text-[#646a73]">
            —
          </span>
        )}
      </div>

      <div className="col-span-2 flex flex-col gap-1.5 border-l border-t border-[#e5e7eb] px-5 py-4 sm:col-span-4 lg:col-span-3 lg:border-t-0">
        <span className="text-[11px] font-medium text-[#646a73]">累计盈亏</span>
        <span
          className={`font-mono text-[22px] font-semibold leading-tight tracking-tight ${
            totalPnl >= 0 ? "text-red-600" : "text-green-600"
          }`}
        >
          {formatMoney(totalPnl, true)}
        </span>
        <span
          className={`font-mono text-xs font-medium ${
            totalPnl >= 0 ? "text-red-600" : "text-green-600"
          }`}
        >
          {formatPct(totalPnlPct, true)}
        </span>
      </div>
    </section>
  );
};
