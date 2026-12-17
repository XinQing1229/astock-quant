import React, { useMemo } from "react";
import { StatChart } from "@/components/charts/StatChart";
import {
  buildBacktestEquityOption,
  buildCompareBarOption,
  buildFactorIcOption,
  buildWfWindowsOption,
} from "./chartOptions";
import { fmtNum, fmtPct, type LabTab } from "./researchFormatters";
import { getStrategyCapabilities } from "@/constants/strategyCapabilities";

export interface ResearchResultPanelsProps {
  activeTab: LabTab;
  resultsByTab: Record<string, Record<string, unknown>>;
  onApplyEtfOverrides?: (overrides: Record<string, unknown>, label?: string) => void;
}

export const ResearchResultPanels: React.FC<ResearchResultPanelsProps> = React.memo(
  ({ activeTab, resultsByTab, onApplyEtfOverrides }) => {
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
      const isM = (currentResult.in_sample_metrics as Record<string, unknown> | null) ?? null;
      const oosM = (currentResult.out_of_sample_metrics as Record<string, unknown> | null) ?? null;
      const etfGate =
        (currentResult.etf_gate as {
          passed?: boolean;
          passed_count?: number;
          total_count?: number;
          checks?: Array<{ name: string; passed: boolean; actual: string; threshold: string }>;
        } | null) ?? null;
      const etfSummary = (currentResult.etf_summary as Record<string, unknown> | null) ?? null;
      const yearlyReturns = (currentResult.yearly_returns as Record<string, number> | null) ?? null;
      const isEtf =
        getStrategyCapabilities(currentResult.scoring_mode as string | undefined).isEtfRotation ||
        Boolean(etfSummary);
      const cards = [
        { label: "总收益率", value: fmtPct(m.total_return, true) },
        { label: "年化收益", value: fmtPct(m.annual_return, true) },
        { label: "最大回撤", value: fmtPct(m.max_drawdown) },
        { label: "夏普比率", value: fmtNum(m.sharpe_ratio) },
        { label: "卡玛比率", value: fmtNum(m.calmar_ratio) },
        { label: "基准超额", value: fmtPct(m.excess_return, true) },
        { label: getStrategyCapabilities(isEtf).winRateLabel, value: fmtPct(m.win_rate) },
        { label: "交易笔数", value: String(m.trade_count ?? "-") },
      ];
      return (
        <section className="space-y-4 rounded-lg border border-slate-200 bg-white p-4">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <h2 className="text-sm font-bold text-slate-900">
                回测结果汇总（{String(currentResult.start_date)} ~ {String(currentResult.end_date)}{" "}
                · {String(currentResult.version_tag || currentResult.source)}）
              </h2>
              {Boolean(currentResult.execution_bias_note) && (
                <p className="mt-0.5 text-xs text-slate-500">
                  {String(currentResult.execution_bias_note)}
                </p>
              )}
            </div>
            {etfGate && (
              <span
                className={`rounded-full px-2.5 py-1 font-mono text-xs font-semibold ${
                  etfGate.passed ? "bg-emerald-100 text-emerald-800" : "bg-rose-100 text-rose-800"
                }`}
              >
                上线门禁 {etfGate.passed_count ?? 0}/{etfGate.total_count ?? 0}{" "}
                {etfGate.passed ? "PASS" : "FAIL"}
              </span>
            )}
          </div>

          <div className="grid grid-cols-2 gap-2.5 md:grid-cols-4">
            {cards.map((c) => (
              <div key={c.label} className="rounded-lg border border-slate-100 bg-slate-50 p-2.5">
                <div className="text-[11px] text-slate-500">{c.label}</div>
                <div className="mt-0.5 font-mono text-sm font-bold text-slate-900">{c.value}</div>
              </div>
            ))}
          </div>

          {etfSummary && (
            <div className="flex flex-wrap gap-2 text-[11px] text-slate-600">
              <span className="rounded bg-slate-100 px-2 py-0.5 font-mono">
                平均仓位 {fmtPct(etfSummary.avg_invested)}
              </span>
              <span className="rounded bg-slate-100 px-2 py-0.5 font-mono">
                单标峰值 {fmtPct(etfSummary.max_single_weight)}
              </span>
              <span className="rounded bg-slate-100 px-2 py-0.5 font-mono">
                年化换手 {fmtNum(m.annual_turnover)}x
              </span>
              <span className="rounded bg-slate-100 px-2 py-0.5 font-mono">
                Sortino {fmtNum(m.sortino_ratio)}
              </span>
              {etfSummary.stress_10bps_sharpe != null && (
                <span className="rounded bg-amber-50 px-2 py-0.5 font-mono text-amber-800">
                  10bps 压测夏普 {fmtNum(etfSummary.stress_10bps_sharpe)}
                </span>
              )}
            </div>
          )}

          {backtestEquityOption && (
            <StatChart option={backtestEquityOption} height={320} testId="bt-equity-chart" />
          )}

          {(isM || oosM) && (
            <div className="overflow-x-auto rounded-lg border border-slate-100">
              <table className="w-full text-left text-xs tabular-nums">
                <thead className="border-b border-slate-200 bg-slate-50 text-slate-500">
                  <tr>
                    <th className="px-3 py-1.5">区间分段</th>
                    <th className="px-3 py-1.5 text-right">年化收益</th>
                    <th className="px-3 py-1.5 text-right">年化波动</th>
                    <th className="px-3 py-1.5 text-right">Sharpe</th>
                    <th className="px-3 py-1.5 text-right">Sortino</th>
                    <th className="px-3 py-1.5 text-right">最大回撤</th>
                    <th className="px-3 py-1.5 text-right">Calmar</th>
                    <th className="px-3 py-1.5 text-right">换手</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-100">
                  {[
                    { label: "全周期 (Full)", data: m },
                    ...(isM ? [{ label: "样本内 (IS)", data: isM }] : []),
                    ...(oosM ? [{ label: "样本外 (OOS)", data: oosM }] : []),
                  ].map((seg) => (
                    <tr key={seg.label}>
                      <td className="px-3 py-1.5 font-medium text-slate-900">{seg.label}</td>
                      <td className="px-3 py-1.5 text-right font-mono">
                        {fmtPct(seg.data.annual_return, true)}
                      </td>
                      <td className="px-3 py-1.5 text-right font-mono">
                        {fmtPct(seg.data.annual_volatility)}
                      </td>
                      <td className="px-3 py-1.5 text-right font-mono font-semibold">
                        {fmtNum(seg.data.sharpe_ratio)}
                      </td>
                      <td className="px-3 py-1.5 text-right font-mono">
                        {fmtNum(seg.data.sortino_ratio)}
                      </td>
                      <td className="px-3 py-1.5 text-right font-mono">
                        {fmtPct(seg.data.max_drawdown)}
                      </td>
                      <td className="px-3 py-1.5 text-right font-mono">
                        {fmtNum(seg.data.calmar_ratio)}
                      </td>
                      <td className="px-3 py-1.5 text-right font-mono">
                        {fmtNum(seg.data.annual_turnover)}x
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}

          {yearlyReturns && Object.keys(yearlyReturns).length > 0 && (
            <div>
              <div className="mb-1.5 text-xs font-semibold text-slate-700">逐年收益率</div>
              <div className="flex flex-wrap gap-1.5">
                {Object.entries(yearlyReturns).map(([yr, val]) => {
                  const pos = Number(val) >= 0;
                  return (
                    <div
                      key={yr}
                      className={`rounded-md border px-2 py-1 font-mono text-[11px] ${
                        pos
                          ? "border-rose-200 bg-rose-50/70 text-rose-700"
                          : "border-emerald-200 bg-emerald-50/70 text-emerald-700"
                      }`}
                    >
                      <span className="mr-1 text-slate-500">{yr}</span>
                      <span className="font-semibold">{fmtPct(val, true)}</span>
                    </div>
                  );
                })}
              </div>
            </div>
          )}

          {etfGate && Array.isArray(etfGate.checks) && etfGate.checks.length > 0 && (
            <div>
              <div className="mb-1.5 text-xs font-semibold text-slate-700">
                ETF 上线门禁明细（{etfGate.passed_count}/{etfGate.total_count}）
              </div>
              <div className="grid grid-cols-1 gap-2 sm:grid-cols-2 lg:grid-cols-4">
                {etfGate.checks.map((chk) => (
                  <div
                    key={chk.name}
                    className={`rounded-lg border px-2.5 py-2 text-xs ${
                      chk.passed
                        ? "border-emerald-200 bg-emerald-50/40"
                        : "border-rose-200 bg-rose-50/60"
                    }`}
                  >
                    <div className="flex items-center justify-between gap-1">
                      <span className="font-medium text-slate-800">{chk.name}</span>
                      <span
                        className={`rounded px-1.5 py-0.2 font-mono text-[10px] font-bold ${
                          chk.passed
                            ? "bg-emerald-100 text-emerald-800"
                            : "bg-rose-100 text-rose-800"
                        }`}
                      >
                        {chk.passed ? "PASS" : "FAIL"}
                      </span>
                    </div>
                    <div className="mt-1 font-mono text-[11px] text-slate-900">{chk.actual}</div>
                    <div className="text-[10px] text-slate-500">门槛：{chk.threshold}</div>
                  </div>
                ))}
              </div>
            </div>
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
      const isEtfMatrix = rows.some((r) => "gate_score" in r || "oos_sharpe" in r);
      return (
        <section className="space-y-3 rounded-lg border border-slate-200 bg-white p-4">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h2 className="text-sm font-bold text-slate-900">
              {isEtfMatrix
                ? `ETF 配比与消融实验对比矩阵（${String(currentResult.sweep_preset ?? "core_sat_ratio")}）`
                : "参数敏感性稳定性矩阵"}
            </h2>
            {isEtfMatrix && (
              <span className="text-[11px] text-slate-500">
                点击任意行右侧「带此参数回测」可直达历史回测查看完整曲线、8 项门禁并入库。
              </span>
            )}
          </div>
          <div className="overflow-x-auto">
            {isEtfMatrix ? (
              <table className="w-full text-left text-xs tabular-nums">
                <thead className="border-b border-slate-200 text-slate-500">
                  <tr>
                    <th className="py-1.5 pr-2">变体</th>
                    <th className="px-1.5 py-1.5 text-right">全期年化</th>
                    <th className="px-1.5 py-1.5 text-right">全期夏普</th>
                    <th className="px-1.5 py-1.5 text-right">全期回撤</th>
                    <th className="px-1.5 py-1.5 text-right">Calmar</th>
                    <th className="px-1.5 py-1.5 text-right">IS夏普</th>
                    <th className="px-1.5 py-1.5 text-right">OOS年化</th>
                    <th className="px-1.5 py-1.5 text-right">OOS夏普</th>
                    <th className="px-1.5 py-1.5 text-right">OOS回撤</th>
                    <th className="px-1.5 py-1.5 text-right">10bp夏普</th>
                    <th className="px-1.5 py-1.5 text-right">换手</th>
                    <th className="px-1.5 py-1.5 text-right">单标峰</th>
                    <th className="px-1.5 py-1.5 text-center">门禁</th>
                    {onApplyEtfOverrides && <th className="py-1.5 pl-2 text-right">操作</th>}
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-100">
                  {rows.map((r, i) => {
                    const gateOk = Boolean(r.gate_passed);
                    const ov =
                      r.etf_overrides && typeof r.etf_overrides === "object"
                        ? (r.etf_overrides as Record<string, unknown>)
                        : null;
                    const canApply = Boolean(
                      onApplyEtfOverrides && ov && Object.keys(ov).length > 0
                    );
                    return (
                      <tr key={i} className="hover:bg-slate-50/70">
                        <td className="py-1.5 pr-2 font-medium text-slate-900">
                          {String(r.label ?? r.name ?? `组#${i + 1}`)}
                        </td>
                        <td className="px-1.5 py-1.5 text-right font-mono">
                          {fmtPct(r.annual_return, true)}
                        </td>
                        <td className="px-1.5 py-1.5 text-right font-mono font-semibold text-slate-900">
                          {fmtNum(r.sharpe_ratio)}
                        </td>
                        <td className="px-1.5 py-1.5 text-right font-mono">
                          {fmtPct(r.max_drawdown)}
                        </td>
                        <td className="px-1.5 py-1.5 text-right font-mono">
                          {fmtNum(r.calmar_ratio)}
                        </td>
                        <td className="px-1.5 py-1.5 text-right font-mono">
                          {r.is_sharpe != null ? fmtNum(r.is_sharpe) : "-"}
                        </td>
                        <td className="px-1.5 py-1.5 text-right font-mono">
                          {r.oos_annual_return != null ? fmtPct(r.oos_annual_return, true) : "-"}
                        </td>
                        <td className="px-1.5 py-1.5 text-right font-mono font-semibold">
                          {r.oos_sharpe != null ? fmtNum(r.oos_sharpe) : "-"}
                        </td>
                        <td className="px-1.5 py-1.5 text-right font-mono">
                          {r.oos_max_drawdown != null ? fmtPct(r.oos_max_drawdown) : "-"}
                        </td>
                        <td className="px-1.5 py-1.5 text-right font-mono">
                          {r.stress_sharpe != null ? fmtNum(r.stress_sharpe) : "-"}
                        </td>
                        <td className="px-1.5 py-1.5 text-right font-mono">
                          {fmtNum(r.annual_turnover, 1)}x
                        </td>
                        <td className="px-1.5 py-1.5 text-right font-mono">
                          {fmtPct(r.max_single_weight)}
                        </td>
                        <td className="px-1.5 py-1.5 text-center">
                          <span
                            title={
                              Array.isArray(r.failed_gates) && r.failed_gates.length > 0
                                ? `未通过: ${(r.failed_gates as string[]).join(", ")}`
                                : "全部通过"
                            }
                            className={`rounded px-1.5 py-0.5 font-mono text-[10px] font-semibold ${
                              gateOk
                                ? "bg-emerald-100 text-emerald-800"
                                : "bg-amber-100 text-amber-800"
                            }`}
                          >
                            {String(r.gate_score ?? (gateOk ? "PASS" : "FAIL"))}
                          </span>
                        </td>
                        {onApplyEtfOverrides && (
                          <td className="py-1.5 pl-2 text-right">
                            {canApply ? (
                              <button
                                type="button"
                                onClick={() =>
                                  onApplyEtfOverrides(ov!, String(r.name ?? r.label ?? ""))
                                }
                                className="rounded border border-slate-200 bg-white px-2 py-0.5 text-[11px] font-medium text-slate-700 hover:border-slate-900 hover:text-slate-900"
                              >
                                带此参数回测
                              </button>
                            ) : (
                              <span className="text-slate-300">-</span>
                            )}
                          </td>
                        )}
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            ) : (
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
                      <td className="py-1.5 text-right font-mono">
                        {fmtPct(r.total_return, true)}
                      </td>
                      <td className="py-1.5 text-right font-mono">
                        {fmtPct(r.annual_return, true)}
                      </td>
                      <td className="py-1.5 text-right font-mono">{fmtPct(r.max_drawdown)}</td>
                      <td className="py-1.5 text-right font-mono">{fmtNum(r.sharpe_ratio)}</td>
                      <td className="py-1.5 text-right font-mono">{fmtPct(r.win_rate)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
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
  }
);

ResearchResultPanels.displayName = "ResearchResultPanels";
