import React, { useEffect, useRef } from "react";
import {
  CandlestickSeries,
  ColorType,
  HistogramSeries,
  LineSeries,
  LineStyle,
  createChart,
  type IChartApi,
  type Time,
} from "lightweight-charts";
import type { DiagnosticBarDTO } from "../../api/client";
import { CHART_TOKENS } from "../../theme/chartTokens";

export interface PriceLineMarker {
  price: number;
  title: string;
  color: string;
  dashed?: boolean;
}

interface CandlestickChartProps {
  bars: DiagnosticBarDTO[];
  height?: number;
  showMA?: boolean;
  showBoll?: boolean;
  priceLines?: PriceLineMarker[];
  onVisibleRangeChange?: (fromDate: string, toDate: string) => void;
}

function canRenderCanvas(): boolean {
  if (typeof document === "undefined") return false;
  if (typeof navigator !== "undefined" && /jsdom/i.test(navigator.userAgent)) {
    return false;
  }
  try {
    const c = document.createElement("canvas");
    return Boolean(c && typeof c.getContext === "function" && c.getContext("2d"));
  } catch {
    return false;
  }
}

export const CandlestickChart: React.FC<CandlestickChartProps> = ({
  bars,
  height = 360,
  showMA = true,
  showBoll = false,
  priceLines = [],
  onVisibleRangeChange,
}) => {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const rangeCbRef = useRef(onVisibleRangeChange);
  rangeCbRef.current = onVisibleRangeChange;

  useEffect(() => {
    const el = containerRef.current;
    if (!el || bars.length === 0 || !canRenderCanvas()) return;

    const chart: IChartApi = createChart(el, {
      width: el.clientWidth || 720,
      height,
      layout: {
        background: { type: ColorType.Solid, color: CHART_TOKENS.surface },
        textColor: CHART_TOKENS.text,
        fontSize: 11,
      },
      grid: {
        vertLines: { color: CHART_TOKENS.grid },
        horzLines: { color: CHART_TOKENS.grid },
      },
      rightPriceScale: {
        borderColor: CHART_TOKENS.grid,
      },
      timeScale: {
        borderColor: CHART_TOKENS.grid,
        timeVisible: false,
      },
      crosshair: {
        mode: 0,
      },
    });

    const candleSeries = chart.addSeries(CandlestickSeries, {
      upColor: CHART_TOKENS.up,
      downColor: CHART_TOKENS.down,
      borderVisible: false,
      wickUpColor: CHART_TOKENS.up,
      wickDownColor: CHART_TOKENS.down,
    });

    candleSeries.setData(
      bars.map((b) => ({
        time: b.trade_date as Time,
        open: b.open,
        high: b.high,
        low: b.low,
        close: b.close,
      }))
    );

    const volSeries = chart.addSeries(HistogramSeries, {
      priceFormat: { type: "volume" },
      priceScaleId: "",
    });
    volSeries.priceScale().applyOptions({
      scaleMargins: { top: 0.82, bottom: 0 },
    });
    volSeries.setData(
      bars.map((b) => ({
        time: b.trade_date as Time,
        value: b.volume ?? 0,
        color: b.close >= b.open ? CHART_TOKENS.upSoft : CHART_TOKENS.downSoft,
      }))
    );

    const addOverlayLine = (
      getter: (b: DiagnosticBarDTO) => number | null | undefined,
      color: string,
      title: string,
      dashed = false
    ) => {
      const pts = bars
        .map((b) => {
          const v = getter(b);
          return v != null ? { time: b.trade_date as Time, value: v } : null;
        })
        .filter((p): p is { time: Time; value: number } => p !== null);
      if (pts.length === 0) return;
      const line = chart.addSeries(LineSeries, {
        color,
        lineWidth: 1,
        lineStyle: dashed ? LineStyle.Dashed : LineStyle.Solid,
        priceLineVisible: false,
        lastValueVisible: false,
        title,
      });
      line.setData(pts);
    };

    if (showMA) {
      addOverlayLine((b) => b.ma5, CHART_TOKENS.ma5, "MA5");
      addOverlayLine((b) => b.ma10, CHART_TOKENS.ma10, "MA10");
      addOverlayLine((b) => b.ma20, CHART_TOKENS.ma20, "MA20");
      addOverlayLine((b) => b.ma60, CHART_TOKENS.ma60, "MA60");
    }
    if (showBoll) {
      addOverlayLine((b) => b.boll_upper, CHART_TOKENS.bollBand, "BOLL上", true);
      addOverlayLine((b) => b.boll_mid, CHART_TOKENS.ma20, "BOLL中");
      addOverlayLine((b) => b.boll_lower, CHART_TOKENS.bollBand, "BOLL下", true);
    }

    for (const marker of priceLines) {
      if (!Number.isFinite(marker.price) || marker.price <= 0) continue;
      candleSeries.createPriceLine({
        price: marker.price,
        color: marker.color,
        lineWidth: 1,
        lineStyle: marker.dashed === false ? LineStyle.Solid : LineStyle.Dashed,
        axisLabelVisible: true,
        title: marker.title,
      });
    }

    chart.timeScale().fitContent();

    chart.timeScale().subscribeVisibleTimeRangeChange((range) => {
      if (!range || !rangeCbRef.current) return;
      const fromStr = typeof range.from === "string" ? range.from : "";
      const toStr = typeof range.to === "string" ? range.to : "";
      if (fromStr && toStr) {
        rangeCbRef.current(fromStr, toStr);
      }
    });

    const ro =
      typeof ResizeObserver !== "undefined"
        ? new ResizeObserver((entries) => {
            for (const entry of entries) {
              const w = Math.floor(entry.contentRect.width);
              if (w > 0) chart.applyOptions({ width: w });
            }
          })
        : null;
    ro?.observe(el);

    return () => {
      ro?.disconnect();
      chart.remove();
    };
  }, [bars, height, showMA, showBoll, priceLines]);

  return (
    <div
      ref={containerRef}
      data-testid="candlestick-chart"
      className="w-full overflow-hidden rounded-lg border border-slate-200 bg-white"
      style={{ height }}
    />
  );
};
