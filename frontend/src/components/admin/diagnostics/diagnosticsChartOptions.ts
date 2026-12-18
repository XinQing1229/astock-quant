import type { EChartsCoreOption } from "echarts/core";
import type { DiagnosticBarDTO, SignalResult } from "@/api/client";
import type { PriceLineMarker } from "@/components/charts/CandlestickChart";
import { CHART_TOKENS } from "@/theme/chartTokens";

export function fmtDiagPrice(v: number | null | undefined): string {
  if (v == null || v <= 0) return "-";
  return v < 10 ? v.toFixed(3) : v.toFixed(2);
}

export function fmtDiagPct(v: number | null | undefined): string {
  if (v == null || Number.isNaN(v)) return "-";
  const sign = v > 0 ? "+" : "";
  return `${sign}${(v * 100).toFixed(2)}%`;
}

export function buildPriceLines(
  sig?: SignalResult | null,
  isEtfRotation = false
): PriceLineMarker[] {
  if (!sig || isEtfRotation) return [];
  const lines: PriceLineMarker[] = [];
  if (sig.risk.hard_stop_price && sig.risk.hard_stop_price > 0) {
    lines.push({
      price: sig.risk.hard_stop_price,
      title: "硬止损",
      color: CHART_TOKENS.down,
      dashed: false,
    });
  }
  if (sig.risk.trailing_stop_price && sig.risk.trailing_stop_price > 0) {
    lines.push({
      price: sig.risk.trailing_stop_price,
      title: "移动止盈",
      color: CHART_TOKENS.warning,
      dashed: true,
    });
  }
  if (sig.next_buy_trigger_price && sig.next_buy_trigger_price > 0) {
    lines.push({
      price: sig.next_buy_trigger_price,
      title: "买点观察",
      color: CHART_TOKENS.up,
      dashed: true,
    });
  }
  if (sig.next_sell_trigger_price && sig.next_sell_trigger_price > 0) {
    lines.push({
      price: sig.next_sell_trigger_price,
      title: "卖点警戒",
      color: CHART_TOKENS.secondary,
      dashed: true,
    });
  }
  return lines;
}

export function buildMacdRsiOption(bars: DiagnosticBarDTO[]): EChartsCoreOption {
  const dates = bars.map((b) => b.trade_date);
  return {
    animation: false,
    tooltip: { trigger: "axis", axisPointer: { type: "cross" } },
    legend: {
      top: 4,
      left: 12,
      textStyle: { fontSize: 11, color: CHART_TOKENS.text },
      data: ["DIF", "DEA", "MACD柱", "RSI14"],
    },
    grid: [
      { left: 52, right: 24, top: 30, height: "38%" },
      { left: 52, right: 24, top: "62%", height: "28%" },
    ],
    xAxis: [
      { type: "category", data: dates, gridIndex: 0, axisLabel: { show: false } },
      {
        type: "category",
        data: dates,
        gridIndex: 1,
        axisLabel: { fontSize: 10, color: CHART_TOKENS.mutedText },
      },
    ],
    yAxis: [
      {
        type: "value",
        gridIndex: 0,
        splitLine: { lineStyle: { color: CHART_TOKENS.grid } },
        axisLabel: { fontSize: 10, color: CHART_TOKENS.mutedText },
      },
      {
        type: "value",
        gridIndex: 1,
        min: 0,
        max: 100,
        splitLine: { lineStyle: { color: CHART_TOKENS.grid } },
        axisLabel: { fontSize: 10, color: CHART_TOKENS.mutedText },
      },
    ],
    series: [
      {
        name: "MACD柱",
        type: "bar",
        xAxisIndex: 0,
        yAxisIndex: 0,
        data: bars.map((b) => ({
          value: b.macd_hist ?? 0,
          itemStyle: {
            color: (b.macd_hist ?? 0) >= 0 ? CHART_TOKENS.up : CHART_TOKENS.down,
          },
        })),
      },
      {
        name: "DIF",
        type: "line",
        showSymbol: false,
        xAxisIndex: 0,
        yAxisIndex: 0,
        lineStyle: { width: 1.5, color: CHART_TOKENS.macdDif },
        data: bars.map((b) => b.macd_dif ?? null),
      },
      {
        name: "DEA",
        type: "line",
        showSymbol: false,
        xAxisIndex: 0,
        yAxisIndex: 0,
        lineStyle: { width: 1.5, color: CHART_TOKENS.macdDea },
        data: bars.map((b) => b.macd_dea ?? null),
      },
      {
        name: "RSI14",
        type: "line",
        showSymbol: false,
        xAxisIndex: 1,
        yAxisIndex: 1,
        lineStyle: { width: 1.5, color: CHART_TOKENS.rsi },
        data: bars.map((b) => b.rsi14 ?? null),
        markLine: {
          silent: true,
          symbol: "none",
          lineStyle: { type: "dashed", color: CHART_TOKENS.mutedText },
          data: [{ yAxis: 70 }, { yAxis: 30 }],
        },
      },
    ],
  };
}

export function buildFactorBarOption(sig?: SignalResult | null): EChartsCoreOption {
  const bd = sig?.breakdown;
  const scores = bd?.component_scores ?? {};
  const labels = bd?.component_labels ?? {};
  const keys = Object.keys(scores);
  return {
    animation: false,
    tooltip: { trigger: "axis", axisPointer: { type: "shadow" } },
    grid: { left: 96, right: 24, top: 12, bottom: 20 },
    xAxis: {
      type: "value",
      min: 0,
      max: 100,
      splitLine: { lineStyle: { color: CHART_TOKENS.grid } },
      axisLabel: { fontSize: 10 },
    },
    yAxis: {
      type: "category",
      data: keys.map((k) => labels[k] ?? k),
      axisLabel: { fontSize: 11, color: CHART_TOKENS.text },
    },
    series: [
      {
        type: "bar",
        barWidth: 16,
        data: keys.map((k) => {
          const v = Number(scores[k] ?? 0);
          return {
            value: Number(v.toFixed(1)),
            itemStyle: {
              color: v >= 60 ? CHART_TOKENS.up : v <= 40 ? CHART_TOKENS.down : CHART_TOKENS.primary,
              borderRadius: [0, 4, 4, 0],
            },
          };
        }),
      },
    ],
  };
}
