import React, { useMemo } from "react";
import type { AccountType, DiagnosticsResponse } from "@/api/client";
import { StatChart } from "@/components/charts/StatChart";
import { buildFactorBarOption, fmtDiagPct, fmtDiagPrice } from "./diagnosticsChartOptions";

export interface DiagnosticsSidePanelsProps {
  data: DiagnosticsResponse;
  account: AccountType;
  isEtfRotation?: boolean;
}

export const DiagnosticsSidePanels: React.FC<DiagnosticsSidePanelsProps> = ({
  data,
  account,
  isEtfRotation = false,
}) => {
  const factorBarOption = useMemo(() => buildFactorBarOption(data.signal), [data.signal]);
  const hasBlockReasons = Boolean(data.signal && (data.signal.risk.block_reasons ?? []).length > 0);
  const showRiskSection = !isEtfRotation || hasBlockReasons || Boolean(data.position);

  return (
    <div className="space-y-4 lg:col-span-4">
      <section className="rounded-lg border border-slate-200 bg-white p-4">
        <h2 className="text-sm font-bold text-slate-900">
          {isEtfRotation ? "ETF 信号拆解" : "多维因子拆解"}
        </h2>
        {data.signal ? (
          <>
            <div className="mt-2">
              <StatChart option={factorBarOption} height={190} testId="diag-factor-chart" />
            </div>
            <div className="mt-3 space-y-1.5 text-xs">
              <div className="font-semibold text-slate-700">核心打分理由</div>
              {(data.signal.breakdown.reasons ?? []).length > 0 ? (
                <ul className="list-disc space-y-1 pl-4 text-slate-600">
                  {(data.signal.breakdown.reasons ?? []).map((r, idx) => (
                    <li key={idx}>{r}</li>
                  ))}
                </ul>
              ) : (
                <p className="text-slate-400">暂无额外文字理由</p>
              )}
            </div>
          </>
        ) : (
          <p className="mt-2 text-xs text-slate-500">暂无信号评分数据</p>
        )}
      </section>

      {showRiskSection && (
        <section className="rounded-lg border border-slate-200 bg-white p-4">
          <h2 className="text-sm font-bold text-slate-900">
            {isEtfRotation ? "持仓与风控提示" : "风控止损与观察价位"}
          </h2>
          {!isEtfRotation && (
            <dl className="mt-2 grid grid-cols-2 gap-2 text-xs">
              <div className="rounded-md border border-slate-100 bg-slate-50 p-2">
                <dt className="text-slate-500">硬止损价</dt>
                <dd className="mt-0.5 font-mono font-bold text-green-700">
                  {fmtDiagPrice(data.signal?.risk.hard_stop_price)}
                </dd>
              </div>
              <div className="rounded-md border border-slate-100 bg-slate-50 p-2">
                <dt className="text-slate-500">移动止盈价</dt>
                <dd className="mt-0.5 font-mono font-bold text-amber-700">
                  {fmtDiagPrice(data.signal?.risk.trailing_stop_price)}
                </dd>
              </div>
              <div className="rounded-md border border-slate-100 bg-slate-50 p-2">
                <dt className="text-slate-500">明日买点触发</dt>
                <dd className="mt-0.5 font-mono font-bold text-red-600">
                  {fmtDiagPrice(data.signal?.next_buy_trigger_price)}
                </dd>
              </div>
              <div className="rounded-md border border-slate-100 bg-slate-50 p-2">
                <dt className="text-slate-500">明日卖点警戒</dt>
                <dd className="mt-0.5 font-mono font-bold text-green-600">
                  {fmtDiagPrice(data.signal?.next_sell_trigger_price)}
                </dd>
              </div>
            </dl>
          )}

          {hasBlockReasons && (
            <div className="mt-3 rounded-md border border-red-200 border-l-2 border-l-red-600 bg-red-50/80 p-2.5 text-xs text-red-700">
              <div className="font-semibold">风控拦截原因</div>
              <ul className="mt-1 list-disc pl-4">
                {(data.signal?.risk.block_reasons ?? []).map((b, i) => (
                  <li key={i}>{b}</li>
                ))}
              </ul>
            </div>
          )}

          {data.position && (
            <div className="mt-3 rounded-md border border-slate-200 bg-slate-50 p-2.5 text-xs">
              <div className="font-semibold text-slate-800">当前账本持仓 ({account})</div>
              <div className="mt-1 grid grid-cols-2 gap-1 text-slate-600">
                <span>
                  {isEtfRotation ? "持仓" : "持股"}：{data.position.total_shares}{" "}
                  {isEtfRotation ? "份" : "股"}
                </span>
                <span>
                  可卖：{data.position.available_shares} {isEtfRotation ? "份" : "股"}
                </span>
                <span>成本：¥{fmtDiagPrice(data.position.avg_cost)}</span>
                <span
                  className={data.position.unrealized_pnl >= 0 ? "text-red-600" : "text-green-600"}
                >
                  浮盈：{fmtDiagPct(data.position.unrealized_pnl_pct)}
                </span>
              </div>
            </div>
          )}
        </section>
      )}
    </div>
  );
};
