import React, { useCallback, useEffect, useMemo, useState } from "react";
import type { DiagnosticBarDTO, SignalResult } from "@/api/client";
import { CandlestickChart } from "@/components/charts/CandlestickChart";
import { StatChart } from "@/components/charts/StatChart";
import { buildMacdRsiOption, buildPriceLines } from "./diagnosticsChartOptions";

export interface DiagnosticsChartPanelProps {
  bars: DiagnosticBarDTO[];
  totalBars: number;
  signal?: SignalResult | null;
  showMA: boolean;
  showBoll: boolean;
}

export const DiagnosticsChartPanel: React.FC<DiagnosticsChartPanelProps> = React.memo(
  ({ bars, totalBars, signal, showMA, showBoll }) => {
    const [visibleRange, setVisibleRange] = useState<{ from: string; to: string } | null>(null);

    useEffect(() => {
      setVisibleRange(null);
    }, [bars]);

    const handleVisibleRangeChange = useCallback((from: string, to: string) => {
      setVisibleRange((prev) =>
        prev && prev.from === from && prev.to === to ? prev : { from, to }
      );
    }, []);

    const syncedBars = useMemo(() => {
      if (!visibleRange || bars.length === 0) return bars;
      const filtered = bars.filter(
        (b) => b.trade_date >= visibleRange.from && b.trade_date <= visibleRange.to
      );
      return filtered.length >= 5 ? filtered : bars;
    }, [bars, visibleRange]);

    const priceLines = useMemo(() => buildPriceLines(signal), [signal]);
    const macdRsiOption = useMemo(() => buildMacdRsiOption(syncedBars), [syncedBars]);

    return (
      <>
        <CandlestickChart
          bars={bars}
          height={360}
          showMA={showMA}
          showBoll={showBoll}
          priceLines={priceLines}
          onVisibleRangeChange={handleVisibleRangeChange}
        />

        <div className="mt-3">
          <div className="mb-1 flex items-center justify-between text-[11px] text-slate-500">
            <span>MACD (12,26,9) &amp; RSI14 联动副图</span>
            <span>
              展示 {syncedBars.length} / {totalBars} 根日线
            </span>
          </div>
          <StatChart option={macdRsiOption} height={240} testId="diag-macd-rsi-chart" />
        </div>
      </>
    );
  }
);

DiagnosticsChartPanel.displayName = "DiagnosticsChartPanel";
