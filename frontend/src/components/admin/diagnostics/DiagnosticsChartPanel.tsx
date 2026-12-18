import React, { useCallback, useMemo, useState } from "react";
import type { DiagnosticBarDTO, SignalResult } from "@/api/client";
import { CandlestickChart } from "@/components/charts/CandlestickChart";
import { StatChart } from "@/components/charts/StatChart";
import { buildMacdRsiOption, buildPriceLines } from "./diagnosticsChartOptions";

export interface DiagnosticsChartPanelProps {
  bars: DiagnosticBarDTO[];
  totalBars: number;
  signal?: SignalResult | null;
  isEtfRotation?: boolean;
  showMA: boolean;
  showBoll: boolean;
}

function sliceBarsByDateRange(
  bars: DiagnosticBarDTO[],
  from: string,
  to: string
): DiagnosticBarDTO[] {
  const n = bars.length;
  if (n === 0) return bars;
  // Lower bound: first index with trade_date >= from
  let lo = 0;
  let hi = n;
  while (lo < hi) {
    const mid = (lo + hi) >>> 1;
    if (bars[mid].trade_date < from) {
      lo = mid + 1;
    } else {
      hi = mid;
    }
  }
  const startIdx = lo;

  // Upper bound: first index with trade_date > to
  lo = startIdx;
  hi = n;
  while (lo < hi) {
    const mid = (lo + hi) >>> 1;
    if (bars[mid].trade_date <= to) {
      lo = mid + 1;
    } else {
      hi = mid;
    }
  }
  const endIdx = lo;

  return endIdx - startIdx >= 5 ? bars.slice(startIdx, endIdx) : bars;
}

export const DiagnosticsChartPanel: React.FC<DiagnosticsChartPanelProps> = React.memo(
  ({ bars, totalBars, signal, isEtfRotation = false, showMA, showBoll }) => {
    const [visibleRange, setVisibleRange] = useState<{
      barsRef: DiagnosticBarDTO[];
      from: string;
      to: string;
    } | null>(null);

    const handleVisibleRangeChange = useCallback(
      (from: string, to: string) => {
        setVisibleRange((prev) =>
          prev && prev.barsRef === bars && prev.from === from && prev.to === to
            ? prev
            : { barsRef: bars, from, to }
        );
      },
      [bars]
    );

    const syncedBars = useMemo(() => {
      if (!visibleRange || visibleRange.barsRef !== bars || bars.length === 0) return bars;
      return sliceBarsByDateRange(bars, visibleRange.from, visibleRange.to);
    }, [bars, visibleRange]);

    const priceLines = useMemo(
      () => buildPriceLines(signal, isEtfRotation),
      [signal, isEtfRotation]
    );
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
          <StatChart
            option={macdRsiOption}
            height={240}
            testId="diag-macd-rsi-chart"
            notMerge={false}
          />
        </div>
      </>
    );
  }
);

DiagnosticsChartPanel.displayName = "DiagnosticsChartPanel";
