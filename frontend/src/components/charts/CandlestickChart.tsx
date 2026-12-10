import React, { useEffect, useMemo, useRef, useState } from "react";
import {
  CandlestickSeries,
  ColorType,
  HistogramSeries,
  LineSeries,
  LineStyle,
  createChart,
  type IChartApi,
  type IPriceLine,
  type ISeriesApi,
  type Time,
} from "lightweight-charts";
import type { DiagnosticBarDTO } from "../../api/client";
import { CHART_TOKENS } from "../../theme/chartTokens";
import { canRenderCanvas } from "./canvasUtils";

export interface PriceLineMarker {
  price: number;
  title: string;
  color: string;
  dashed?: boolean;
}

const EMPTY_PRICE_LINES: PriceLineMarker[] = [];

interface CandlestickChartProps {
  bars: DiagnosticBarDTO[];
  height?: number;
  showMA?: boolean;
  showBoll?: boolean;
  priceLines?: PriceLineMarker[];
  onVisibleRangeChange?: (fromDate: string, toDate: string) => void;
}

export const CandlestickChart: React.FC<CandlestickChartProps> = ({
  bars,
  height = 360,
  showMA = true,
  showBoll = false,
  priceLines = EMPTY_PRICE_LINES,
  onVisibleRangeChange,
}) => {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const rangeCbRef = useRef(onVisibleRangeChange);
  rangeCbRef.current = onVisibleRangeChange;
  const candleSeriesRef = useRef<ISeriesApi<"Candlestick"> | null>(null);
  const priceLineRefs = useRef<IPriceLine[]>([]);
  const maSeriesRef = useRef<ISeriesApi<"Line">[]>([]);
  const bollSeriesRef = useRef<ISeriesApi<"Line">[]>([]);
  const showMARef = useRef(showMA);
  const showBollRef = useRef(showBoll);
  showMARef.current = showMA;
  showBollRef.current = showBoll;

  const [hoveredDate, setHoveredDate] = useState<string | null>(null);

  const barByDate = useMemo(() => {
    const map = new Map<string, DiagnosticBarDTO>();
    for (const b of bars) {
      map.set(b.trade_date, b);
    }
    return map;
  }, [bars]);

  useEffect(() => {
    setHoveredDate(null);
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
        scaleMargins: { top: 0.08, bottom: 0.22 },
      },
      timeScale: {
        borderColor: CHART_TOKENS.grid,
        timeVisible: false,
        rightOffset: 6,
      },
      crosshair: {
        mode: 0,
      },
    });

    // 1. Volume histogram at the bottom layer
    const volSeries = chart.addSeries(HistogramSeries, {
      priceFormat: { type: "volume" },
      priceScaleId: "",
      lastValueVisible: false,
      priceLineVisible: false,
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

    // 2. MA / BOLL overlay lines rendered BEHIND candlesticks (toggled via `visible` to preserve zoom)
    const addOverlayLine = (
      getter: (b: DiagnosticBarDTO) => number | null | undefined,
      color: string,
      visible: boolean,
      dashed = false
    ): ISeriesApi<"Line"> | null => {
      const pts = bars
        .map((b) => {
          const v = getter(b);
          return v != null ? { time: b.trade_date as Time, value: v } : null;
        })
        .filter((p): p is { time: Time; value: number } => p !== null);
      if (pts.length === 0) return null;
      const line = chart.addSeries(LineSeries, {
        color,
        lineWidth: 1,
        lineStyle: dashed ? LineStyle.Dashed : LineStyle.Solid,
        priceLineVisible: false,
        lastValueVisible: false,
        crosshairMarkerVisible: false,
        visible,
      });
      line.setData(pts);
      return line;
    };

    maSeriesRef.current = [
      addOverlayLine((b) => b.ma5, CHART_TOKENS.ma5, showMARef.current),
      addOverlayLine((b) => b.ma10, CHART_TOKENS.ma10, showMARef.current),
      addOverlayLine((b) => b.ma20, CHART_TOKENS.ma20, showMARef.current),
      addOverlayLine((b) => b.ma60, CHART_TOKENS.ma60, showMARef.current),
    ].filter((s): s is ISeriesApi<"Line"> => s !== null);

    bollSeriesRef.current = [
      addOverlayLine((b) => b.boll_upper, CHART_TOKENS.bollBand, showBollRef.current, true),
      addOverlayLine((b) => b.boll_mid, CHART_TOKENS.ma20, showBollRef.current),
      addOverlayLine((b) => b.boll_lower, CHART_TOKENS.bollBand, showBollRef.current, true),
    ].filter((s): s is ISeriesApi<"Line"> => s !== null);

    // 3. Candlesticks added LAST so K-line bodies & wicks always render ON TOP of MA/BOLL lines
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
    candleSeriesRef.current = candleSeries;

    chart.timeScale().fitContent();

    let rangeTimerId: number | null = null;
    let lastFrom = "";
    let lastTo = "";
    chart.timeScale().subscribeVisibleTimeRangeChange((range) => {
      if (!range || !rangeCbRef.current) return;
      const fromStr = typeof range.from === "string" ? range.from : "";
      const toStr = typeof range.to === "string" ? range.to : "";
      if (!fromStr || !toStr || (fromStr === lastFrom && toStr === lastTo)) return;
      lastFrom = fromStr;
      lastTo = toStr;
      if (rangeTimerId !== null) {
        window.clearTimeout(rangeTimerId);
      }
      rangeTimerId = window.setTimeout(() => {
        rangeTimerId = null;
        rangeCbRef.current?.(fromStr, toStr);
      }, 90);
    });

    let hoverRafId: number | null = null;
    let pendingHoverDate: string | null = null;
    let lastCommittedHoverDate: string | null = null;
    chart.subscribeCrosshairMove((param) => {
      const nextDate = param && typeof param.time === "string" ? param.time : null;
      if (nextDate === lastCommittedHoverDate && hoverRafId === null) return;
      pendingHoverDate = nextDate;
      if (hoverRafId !== null) return;
      hoverRafId = window.requestAnimationFrame(() => {
        hoverRafId = null;
        if (pendingHoverDate !== lastCommittedHoverDate) {
          lastCommittedHoverDate = pendingHoverDate;
          setHoveredDate(pendingHoverDate);
        }
      });
    });

    let resizeRafId: number | null = null;
    let pendingWidth = 0;
    const ro =
      typeof ResizeObserver !== "undefined"
        ? new ResizeObserver((entries) => {
            for (const entry of entries) {
              const w = Math.floor(entry.contentRect.width);
              if (w > 0) pendingWidth = w;
            }
            if (pendingWidth <= 0 || resizeRafId !== null) return;
            resizeRafId = window.requestAnimationFrame(() => {
              resizeRafId = null;
              if (pendingWidth > 0) {
                chart.applyOptions({ width: pendingWidth });
              }
            });
          })
        : null;
    ro?.observe(el);

    return () => {
      if (rangeTimerId !== null) window.clearTimeout(rangeTimerId);
      if (hoverRafId !== null) window.cancelAnimationFrame(hoverRafId);
      if (resizeRafId !== null) window.cancelAnimationFrame(resizeRafId);
      ro?.disconnect();
      candleSeriesRef.current = null;
      priceLineRefs.current = [];
      maSeriesRef.current = [];
      bollSeriesRef.current = [];
      chart.remove();
    };
  }, [bars, height]);

  useEffect(() => {
    const series = candleSeriesRef.current;
    if (!series) return;
    for (const line of priceLineRefs.current) {
      series.removePriceLine(line);
    }
    priceLineRefs.current = [];
    for (const marker of priceLines) {
      if (!Number.isFinite(marker.price) || marker.price <= 0) continue;
      priceLineRefs.current.push(
        series.createPriceLine({
          price: marker.price,
          color: marker.color,
          lineWidth: 1,
          lineStyle: marker.dashed === false ? LineStyle.Solid : LineStyle.Dashed,
          axisLabelVisible: true,
          title: marker.title,
        })
      );
    }
  }, [bars, priceLines]);

  useEffect(() => {
    for (const s of maSeriesRef.current) {
      s.applyOptions({ visible: showMA });
    }
  }, [showMA]);

  useEffect(() => {
    for (const s of bollSeriesRef.current) {
      s.applyOptions({ visible: showBoll });
    }
  }, [showBoll]);

  const activeBar =
    (hoveredDate ? barByDate.get(hoveredDate) : null) ??
    (bars.length > 0 ? bars[bars.length - 1] : null);
  const legendItems: Array<{ label: string; value: number | null | undefined; color: string }> = [];
  if (showMA && activeBar) {
    legendItems.push(
      { label: "MA5", value: activeBar.ma5, color: CHART_TOKENS.ma5 },
      { label: "MA10", value: activeBar.ma10, color: CHART_TOKENS.ma10 },
      { label: "MA20", value: activeBar.ma20, color: CHART_TOKENS.ma20 },
      { label: "MA60", value: activeBar.ma60, color: CHART_TOKENS.ma60 }
    );
  }
  if (showBoll && activeBar) {
    legendItems.push(
      { label: "BOLL上", value: activeBar.boll_upper, color: CHART_TOKENS.bollBand },
      { label: "BOLL中", value: activeBar.boll_mid, color: CHART_TOKENS.ma20 },
      { label: "BOLL下", value: activeBar.boll_lower, color: CHART_TOKENS.bollBand }
    );
  }

  return (
    <div className="relative w-full overflow-hidden rounded-lg border border-slate-200 bg-white">
      {legendItems.length > 0 && (
        <div className="pointer-events-none absolute left-3 top-2 z-10 flex flex-wrap items-center gap-x-3 gap-y-1 rounded bg-white/85 px-2 py-0.5 font-mono text-[11px] backdrop-blur-[1px]">
          {activeBar && (
            <span className="text-slate-400">{activeBar.trade_date}</span>
          )}
          {legendItems.map((it) => (
            <span key={it.label} className="inline-flex items-center gap-1">
              <span
                className="inline-block h-1.5 w-3 rounded-full"
                style={{ backgroundColor: it.color }}
              />
              <span style={{ color: it.color }} className="font-semibold">
                {it.label}
              </span>
              <span className="text-slate-600">
                {it.value != null ? it.value.toFixed(2) : "-"}
              </span>
            </span>
          ))}
        </div>
      )}
      <div
        ref={containerRef}
        data-testid="candlestick-chart"
        className="w-full"
        style={{ height }}
      />
    </div>
  );
};
