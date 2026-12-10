import type { EChartsCoreOption } from "echarts/core";
import { CHART_TOKENS } from "@/theme/chartTokens";

export function buildBacktestEquityOption(
  res?: Record<string, unknown>
): EChartsCoreOption | null {
  const curve = (res?.equity_curve as Array<Record<string, unknown>> | undefined) ?? [];
  if (curve.length === 0) return null;
  const dates = curve.map((p) => String(p.trade_date ?? ""));
  const eq0 = Number(curve[0]?.equity ?? 1) || 1;
  const bm0 = Number(curve[0]?.benchmark ?? curve[0]?.benchmark_equity ?? 1) || 1;
  const eqNav = curve.map((p) => Number(((Number(p.equity ?? eq0) / eq0) * 100).toFixed(2)));
  const bmNav = curve.map((p) => {
    const raw = Number(p.benchmark ?? p.benchmark_equity ?? bm0);
    return Number(((raw / bm0) * 100).toFixed(2));
  });
  const ddSeries = curve.map((p) => {
    const dd = Number(p.drawdown ?? 0);
    return Number((dd * 100).toFixed(2));
  });
  return {
    animation: false,
    tooltip: { trigger: "axis" },
    legend: { top: 4, data: ["策略净值(基期100)", "基准净值(基期100)", "回撤(%)"] },
    grid: [
      { left: 56, right: 24, top: 32, height: "48%" },
      { left: 56, right: 24, top: "68%", height: "22%" },
    ],
    xAxis: [
      { type: "category", data: dates, gridIndex: 0, axisLabel: { show: false } },
      { type: "category", data: dates, gridIndex: 1, axisLabel: { fontSize: 10 } },
    ],
    yAxis: [
      { type: "value", gridIndex: 0, scale: true },
      { type: "value", gridIndex: 1, max: 0 },
    ],
    series: [
      {
        name: "策略净值(基期100)",
        type: "line",
        showSymbol: false,
        xAxisIndex: 0,
        yAxisIndex: 0,
        lineStyle: { width: 2, color: CHART_TOKENS.up },
        data: eqNav,
      },
      {
        name: "基准净值(基期100)",
        type: "line",
        showSymbol: false,
        xAxisIndex: 0,
        yAxisIndex: 0,
        lineStyle: { width: 1.5, type: "dashed", color: CHART_TOKENS.benchmark },
        data: bmNav,
      },
      {
        name: "回撤(%)",
        type: "line",
        showSymbol: false,
        xAxisIndex: 1,
        yAxisIndex: 1,
        areaStyle: { color: CHART_TOKENS.downSoft },
        lineStyle: { width: 1, color: CHART_TOKENS.down },
        data: ddSeries,
      },
    ],
  };
}

export function buildCompareBarOption(
  res?: Record<string, unknown>
): EChartsCoreOption | null {
  const rows = (res?.rows as Array<Record<string, unknown>> | undefined) ?? [];
  if (rows.length === 0) return null;
  return {
    animation: false,
    tooltip: { trigger: "axis" },
    legend: { top: 4, data: ["年化收益(%)", "夏普比率"] },
    grid: { left: 52, right: 48, top: 32, bottom: 32 },
    xAxis: { type: "category", data: rows.map((r) => String(r.variant ?? "")) },
    yAxis: [
      { type: "value", name: "年化%" },
      { type: "value", name: "夏普" },
    ],
    series: [
      {
        name: "年化收益(%)",
        type: "bar",
        yAxisIndex: 0,
        itemStyle: { color: CHART_TOKENS.up },
        data: rows.map((r) => Number((Number(r.annual_return ?? 0) * 100).toFixed(2))),
      },
      {
        name: "夏普比率",
        type: "bar",
        yAxisIndex: 1,
        itemStyle: { color: CHART_TOKENS.primary },
        data: rows.map((r) => Number(Number(r.sharpe_ratio ?? 0).toFixed(2))),
      },
    ],
  };
}

export function buildFactorIcOption(
  res?: Record<string, unknown>
): EChartsCoreOption | null {
  const rows = (res?.factor_metrics as Array<Record<string, unknown>> | undefined) ?? [];
  if (rows.length === 0) return null;
  const labels = rows.map((r) => `${String(r.factor)}(${String(r.horizon)}D)`);
  return {
    animation: false,
    tooltip: { trigger: "axis" },
    grid: { left: 56, right: 20, top: 24, bottom: 48 },
    xAxis: {
      type: "category",
      data: labels,
      axisLabel: { rotate: 20, fontSize: 10 },
    },
    yAxis: { type: "value", name: "RankIC" },
    series: [
      {
        name: "RankIC",
        type: "bar",
        data: rows.map((r) => {
          const v = Number(r.mean_rank_ic ?? 0);
          return {
            value: Number(v.toFixed(4)),
            itemStyle: { color: v >= 0 ? CHART_TOKENS.up : CHART_TOKENS.down },
          };
        }),
      },
    ],
  };
}

export function buildWfWindowsOption(
  res?: Record<string, unknown>
): EChartsCoreOption | null {
  const windows = (res?.windows as Array<Record<string, unknown>> | undefined) ?? [];
  if (windows.length === 0) return null;
  return {
    animation: false,
    tooltip: { trigger: "axis" },
    legend: { top: 4, data: ["窗口收益(%)", "基准超额(%)"] },
    grid: { left: 52, right: 20, top: 32, bottom: 32 },
    xAxis: {
      type: "category",
      data: windows.map((w) => `W${String(w.window_index ?? "")}`),
    },
    yAxis: { type: "value", name: "%" },
    series: [
      {
        name: "窗口收益(%)",
        type: "bar",
        itemStyle: { color: CHART_TOKENS.up },
        data: windows.map((w) => Number((Number(w.total_return ?? 0) * 100).toFixed(2))),
      },
      {
        name: "基准超额(%)",
        type: "bar",
        itemStyle: { color: CHART_TOKENS.primary },
        data: windows.map((w) => Number((Number(w.excess_return ?? 0) * 100).toFixed(2))),
      },
    ],
  };
}
