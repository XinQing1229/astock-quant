import React, { useMemo } from "react";
import { StatChart } from "@/components/charts/StatChart";
import {
  buildBacktestEquityOption,
  buildCompareBarOption,
  buildFactorIcOption,
  buildWfWindowsOption,
} from "./chartOptions";
import { fmtNum, fmtPct, type LabTab } from "./researchFormatters";

export interface ResearchResultPanelsProps {
  activeTab: LabTab;
  resultsByTab: Record<string, Record<string, unknown>>;
}

export const ResearchResultPanels: React.FC<ResearchResultPanelsProps> = React.memo(
  ({ activeTab, resultsByTab }) => {
  const currentResult = resultsByTab[activeTab];

  const backtestEquityOption = useMemo(
    () => buildBacktestEquityOption(resultsByTab.backtest),
    [resultsByTab.backtest]
  );
  const compareBarOption = useMemo(
    () => buildCompareBarOption(resultsByTab.compare_fills),
    [resultsByTab.compare_fills]
  );
  const factorIcOption = useMemo(
    () => buildFactorIcOption(resultsByTab.factor_lab),
    [resultsByTab.factor_lab]
  );
  const wfWindowsOption = useMemo(
    () => buildWfWindowsOption(resultsByTab.walk_forward),
    [resultsByTab.walk_forward]
  );

  if (!currentResult) return null;

  if (activeTab === "backtest") {
    const m = (currentResult.metrics as Record<string, unknown>) ?? {};
    const cards = [
      { label: "总收益率", value: fmtPct(m.total_return, true) },
      { label: "年化收益", value: fmtPct(m.annual_return, true) },
      { label: "最大回撤", value: fmtPct(m.max_drawdown) },
      { label: "夏普比率", value: fmtNum(m.sharpe_ratio) },
      { label: "卡玛比率", value: fmtNum(m.calmar_ratio) },
      { label: "基准超额", value: fmtPct(m.excess_return, true) },
      { label: "胜率", value: fmtPct(m.win_rate) },
      { label: "交易笔数", value: String(m.trade_count ?? "-") },
    ];
    return (
      <section className="space-y-4 rounded-lg border border-slate-200 bg-white p-4">
        <h2 className="text-sm font-bold text-slate-900">
          回测结果汇总（{String(currentResult.start_date)} ~ {String(currentResult.end_date)} ·{" "}
          {String(currentResult.version_tag || currentResult.source)}）
        </h2>
        <div className="grid grid-cols-2 gap-2.5 md:grid-cols-4">
          {cards.map((c) => (
            <div key={c.label} className="rounded-lg border border-slate-100 bg-slate-50 p-2.5">
              <div className="text-[11px] text-slate-500">{c.label}</div>
              <div className="mt-0.5 font-mono text-sm font-bold text-slate-900">{c.value}</div>
            </div>
          ))}
        </div>
        {backtestEquityOption && (
          <StatChart option={backtestEquityOption} height={320} testId="bt-equity-chart" />
        )}
      </section>
    );
  }

  if (activeTab === "compare_fills") {
    const rows = (currentResult.rows as Array<Record<string, unknown>>) ?? [];
    return (
      <section className="space-y-3 rounded-lg border border-slate-200 bg-white p-4">
        <h2 className="text-sm font-bold text-slate-900">执行差距 4 变体对照</h2>
        <p className="text-xs text-slate-600">{String(currentResult.summary ?? "")}</p>
        {compareBarOption && (
          <StatChart option={compareBarOption} height={260} testId="compare-fills-chart" />
        )}
        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead className="border-b border-slate-200 text-slate-500">
              <tr>
                <th className="py-1.5">变体</th>
                <th className="py-1.5 text-right">总收益</th>
                <th className="py-1.5 text-right">年化</th>
                <th className="py-1.5 text-right">夏普</th>
                <th className="py-1.5 text-right">最大回撤</th>
                <th className="py-1.5 text-right">基准超额</th>
                <th className="py-1.5 text-right">笔数</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {rows.map((r, i) => (
                <tr key={i}>
                  <td className="py-1.5 font-medium text-slate-900">{String(r.variant ?? "")}</td>
                  <td className="py-1.5 text-right font-mono">{fmtPct(r.total_return, true)}</td>
                  <td className="py-1.5 text-right font-mono">{fmtPct(r.annual_return, true)}</td>
                  <td className="py-1.5 text-right font-mono">{fmtNum(r.sharpe_ratio)}</td>
                  <td className="py-1.5 text-right font-mono">{fmtPct(r.max_drawdown)}</td>
                  <td className="py-1.5 text-right font-mono">{fmtPct(r.excess_return, true)}</td>
                  <td className="py-1.5 text-right font-mono">{String(r.trade_count ?? "-")}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>
    );
  }

  if (activeTab === "sensitivity") {
    const rows = (currentResult.rows as Array<Record<string, unknown>>) ?? [];
    return (
      <section className="space-y-3 rounded-lg border border-slate-200 bg-white p-4">
        <h2 className="text-sm font-bold text-slate-900">参数敏感性稳定性矩阵</h2>
        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead className="border-b border-slate-200 text-slate-500">
              <tr>
                <th className="py-1.5">测试组</th>
                <th className="py-1.5 text-right">总收益</th>
                <th className="py-1.5 text-right">年化</th>
                <th className="py-1.5 text-right">最大回撤</th>
                <th className="py-1.5 text-right">夏普</th>
                <th className="py-1.5 text-right">胜率</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {rows.map((r, i) => (
                <tr key={i}>
                  <td className="py-1.5 font-medium text-slate-900">
                    {String(r.label ?? r.name ?? `组#${i + 1}`)}
                  </td>
                  <td className="py-1.5 text-right font-mono">{fmtPct(r.total_return, true)}</td>
                  <td className="py-1.5 text-right font-mono">{fmtPct(r.annual_return, true)}</td>
                  <td className="py-1.5 text-right font-mono">{fmtPct(r.max_drawdown)}</td>
                  <td className="py-1.5 text-right font-mono">{fmtNum(r.sharpe_ratio)}</td>
                  <td className="py-1.5 text-right font-mono">{fmtPct(r.win_rate)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>
    );
  }

  if (activeTab === "factor_lab") {
    const metrics = (currentResult.factor_metrics as Array<Record<string, unknown>>) ?? [];
    return (
      <section className="space-y-3 rounded-lg border border-slate-200 bg-white p-4">
        <h2 className="text-sm font-bold text-slate-900">Factor Lab 因子有效性体检</h2>
        <p className="rounded-lg bg-amber-50 p-2.5 text-xs text-amber-900">
          {String(currentResult.verdict ?? "完成因子体检")}
        </p>
        {factorIcOption && (
          <StatChart option={factorIcOption} height={260} testId="factor-ic-chart" />
        )}
        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead className="border-b border-slate-200 text-slate-500">
              <tr>
                <th className="py-1.5">因子</th>
                <th className="py-1.5 text-right">前瞻期</th>
                <th className="py-1.5 text-right">RankIC均值</th>
                <th className="py-1.5 text-right">ICIR_NW</th>
                <th className="py-1.5 text-right">t_stat_NW</th>
                <th className="py-1.5 text-right">IC胜率</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {metrics.map((r, i) => (
                <tr key={i}>
                  <td className="py-1.5 font-medium text-slate-900">{String(r.factor)}</td>
                  <td className="py-1.5 text-right font-mono">{String(r.horizon)}D</td>
                  <td className="py-1.5 text-right font-mono">{fmtNum(r.mean_rank_ic, 4)}</td>
                  <td className="py-1.5 text-right font-mono">{fmtNum(r.icir_nw, 3)}</td>
                  <td className="py-1.5 text-right font-mono">{fmtNum(r.t_stat_nw, 2)}</td>
                  <td className="py-1.5 text-right font-mono">{fmtPct(r.ic_positive_rate)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>
    );
  }

  return (
    <section className="space-y-3 rounded-lg border border-slate-200 bg-white p-4">
      <h2 className="text-sm font-bold text-slate-900">Walk-Forward 滚动样本外验证</h2>
      <div className="grid grid-cols-2 gap-2.5 text-xs md:grid-cols-4">
        <div className="rounded-lg bg-slate-50 p-2.5">
          <div className="text-slate-500">正收益窗口胜率</div>
          <div className="mt-0.5 font-mono text-sm font-bold">
            {fmtPct(currentResult.oos_positive_window_rate)}
          </div>
        </div>
        <div className="rounded-lg bg-slate-50 p-2.5">
          <div className="text-slate-500">窗口中位夏普</div>
          <div className="mt-0.5 font-mono text-sm font-bold">
            {fmtNum(currentResult.oos_median_sharpe)}
          </div>
        </div>
        <div className="rounded-lg bg-slate-50 p-2.5">
          <div className="text-slate-500">窗口中位卡玛</div>
          <div className="mt-0.5 font-mono text-sm font-bold">
            {fmtNum(currentResult.oos_median_calmar)}
          </div>
        </div>
        <div className="rounded-lg bg-slate-50 p-2.5">
          <div className="text-slate-500">拼接年化收益</div>
          <div className="mt-0.5 font-mono text-sm font-bold">
            {fmtPct(
              ((currentResult.stitched_metrics as Record<string, unknown>) ?? {}).annual_return,
              true
            )}
          </div>
        </div>
      </div>
      {wfWindowsOption && (
        <StatChart option={wfWindowsOption} height={260} testId="wf-windows-chart" />
      )}
    </section>
  );
});

ResearchResultPanels.displayName = "ResearchResultPanels";
