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
import type { DiagnosticBarDTO } from "@/api/client";
import { CHART_TOKENS } from "@/theme/chartTokens";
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

interface OverlaySeriesRefs {
  ma5: ISeriesApi<"Line">;
  ma10: ISeriesApi<"Line">;
  ma20: ISeriesApi<"Line">;
  ma60: ISeriesApi<"Line">;
  bollUpper: ISeriesApi<"Line">;
  bollMid: ISeriesApi<"Line">;
  bollLower: ISeriesApi<"Line">;
}

interface CandlestickLegendProps {
  bars: DiagnosticBarDTO[];
  showMA: boolean;
  showBoll: boolean;
  hoverListenerRef: React.MutableRefObject<((date: string | null) => void) | null>;
}

const CandlestickLegend: React.FC<CandlestickLegendProps> = React.memo(
  ({ bars, showMA, showBoll, hoverListenerRef }) => {
    const [hoverState, setHoverState] = useState<{
      barsRef: DiagnosticBarDTO[];
      date: string | null;
    }>({ barsRef: bars, date: null });

    useEffect(() => {
      hoverListenerRef.current = (date) => {
        setHoverState({ barsRef: bars, date });
      };
      return () => {
        hoverListenerRef.current = null;
      };
    }, [bars, hoverListenerRef]);

    const barByDate = useMemo(() => {
      const map = new Map<string, DiagnosticBarDTO>();
      for (const b of bars) {
        map.set(b.trade_date, b);
      }
      return map;
    }, [bars]);

    const hoveredDate = hoverState.barsRef === bars ? hoverState.date : null;
    const activeBar =
      (hoveredDate ? barByDate.get(hoveredDate) : null) ??
      (bars.length > 0 ? bars[bars.length - 1] : null);

    if (!activeBar || (!showMA && !showBoll)) return null;

    const legendItems: Array<{ label: string; value: number | null | undefined; color: string }> =
      [];
    if (showMA) {
      legendItems.push(
        { label: "MA5", value: activeBar.ma5, color: CHART_TOKENS.ma5 },
        { label: "MA10", value: activeBar.ma10, color: CHART_TOKENS.ma10 },
        { label: "MA20", value: activeBar.ma20, color: CHART_TOKENS.ma20 },
        { label: "MA60", value: activeBar.ma60, color: CHART_TOKENS.ma60 }
      );
    }
    if (showBoll) {
      legendItems.push(
        { label: "BOLL上", value: activeBar.boll_upper, color: CHART_TOKENS.bollBand },
        { label: "BOLL中", value: activeBar.boll_mid, color: CHART_TOKENS.ma20 },
        { label: "BOLL下", value: activeBar.boll_lower, color: CHART_TOKENS.bollBand }
      );
    }

    return (
      <div className="pointer-events-none absolute left-3 top-2 z-10 flex flex-wrap items-center gap-x-3 gap-y-1 rounded bg-white/85 px-2 py-0.5 font-mono text-[11px] backdrop-blur-[1px]">
        <span className="text-slate-400">{activeBar.trade_date}</span>
        {legendItems.map((it) => (
          <span key={it.label} className="inline-flex items-center gap-1">
            <span
              className="inline-block h-1.5 w-3 rounded-full"
              style={{ backgroundColor: it.color }}
            />
            <span style={{ color: it.color }} className="font-semibold">
              {it.label}
            </span>
            <span className="text-slate-600">{it.value != null ? it.value.toFixed(2) : "-"}</span>
          </span>
        ))}
      </div>
    );
  }
);

CandlestickLegend.displayName = "CandlestickLegend";

export const CandlestickChart: React.FC<CandlestickChartProps> = React.memo(
  ({
    bars,
    height = 360,
    showMA = true,
    showBoll = false,
    priceLines = EMPTY_PRICE_LINES,
    onVisibleRangeChange,
  }) => {
    const containerRef = useRef<HTMLDivElement | null>(null);
    const rangeCbRef = useRef(onVisibleRangeChange);
    const hoverListenerRef = useRef<((date: string | null) => void) | null>(null);
    const chartRef = useRef<IChartApi | null>(null);
    const volSeriesRef = useRef<ISeriesApi<"Histogram"> | null>(null);
    const candleSeriesRef = useRef<ISeriesApi<"Candlestick"> | null>(null);
    const overlayRef = useRef<OverlaySeriesRefs | null>(null);
    const priceLineRefs = useRef<IPriceLine[]>([]);
    const prevFirstBarDateRef = useRef<string>("");
    const initialHeightRef = useRef(height);
    const showMARef = useRef(showMA);
    const showBollRef = useRef(showBoll);

    useEffect(() => {
      rangeCbRef.current = onVisibleRangeChange;
    }, [onVisibleRangeChange]);

    useEffect(() => {
      showMARef.current = showMA;
      showBollRef.current = showBoll;
    }, [showMA, showBoll]);

    // 1. Create chart & series instances once per mount (height updates use applyOptions)
    useEffect(() => {
      const el = containerRef.current;
      if (!el || !canRenderCanvas()) return;

      const chart: IChartApi = createChart(el, {
        width: el.clientWidth || 720,
        height: initialHeightRef.current,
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
      chartRef.current = chart;

      const volSeries = chart.addSeries(HistogramSeries, {
        priceFormat: { type: "volume" },
        priceScaleId: "",
        lastValueVisible: false,
        priceLineVisible: false,
      });
      volSeries.priceScale().applyOptions({
        scaleMargins: { top: 0.82, bottom: 0 },
      });
      volSeriesRef.current = volSeries;

      const createLine = (color: string, visible: boolean, dashed = false) =>
        chart.addSeries(LineSeries, {
          color,
          lineWidth: 1,
          lineStyle: dashed ? LineStyle.Dashed : LineStyle.Solid,
          priceLineVisible: false,
          lastValueVisible: false,
          crosshairMarkerVisible: false,
          visible,
        });

      overlayRef.current = {
        ma5: createLine(CHART_TOKENS.ma5, showMARef.current),
        ma10: createLine(CHART_TOKENS.ma10, showMARef.current),
        ma20: createLine(CHART_TOKENS.ma20, showMARef.current),
        ma60: createLine(CHART_TOKENS.ma60, showMARef.current),
        bollUpper: createLine(CHART_TOKENS.bollBand, showBollRef.current, true),
        bollMid: createLine(CHART_TOKENS.ma20, showBollRef.current),
        bollLower: createLine(CHART_TOKENS.bollBand, showBollRef.current, true),
      };

      // Candlesticks added LAST so K-line bodies & wicks render ON TOP of MA/BOLL lines
      const candleSeries = chart.addSeries(CandlestickSeries, {
        upColor: CHART_TOKENS.up,
        downColor: CHART_TOKENS.down,
        borderVisible: false,
        wickUpColor: CHART_TOKENS.up,
        wickDownColor: CHART_TOKENS.down,
      });
      candleSeriesRef.current = candleSeries;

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
            hoverListenerRef.current?.(pendingHoverDate);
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
        chartRef.current = null;
        volSeriesRef.current = null;
        candleSeriesRef.current = null;
        overlayRef.current = null;
        priceLineRefs.current = [];
        prevFirstBarDateRef.current = "";
        chart.remove();
      };
    }, []);

    // Resize height in-place without destroying chart or resetting zoom
    useEffect(() => {
      initialHeightRef.current = height;
      chartRef.current?.applyOptions({ height });
    }, [height]);

    // 2. Single-pass bar data build & incremental push (preserves zoom/pan on live updates)
    useEffect(() => {
      const chart = chartRef.current;
      const volSeries = volSeriesRef.current;
      const candleSeries = candleSeriesRef.current;
      const overlays = overlayRef.current;
      if (!chart || !volSeries || !candleSeries || !overlays) return;

      if (bars.length === 0) {
        volSeries.setData([]);
        candleSeries.setData([]);
        overlays.ma5.setData([]);
        overlays.ma10.setData([]);
        overlays.ma20.setData([]);
        overlays.ma60.setData([]);
        overlays.bollUpper.setData([]);
        overlays.bollMid.setData([]);
        overlays.bollLower.setData([]);
        prevFirstBarDateRef.current = "";
        return;
      }

      const volData: Array<{ time: Time; value: number; color: string }> = [];
      const candleData: Array<{
        time: Time;
        open: number;
        high: number;
        low: number;
        close: number;
      }> = [];
      const ma5Data: Array<{ time: Time; value: number }> = [];
      const ma10Data: Array<{ time: Time; value: number }> = [];
      const ma20Data: Array<{ time: Time; value: number }> = [];
      const ma60Data: Array<{ time: Time; value: number }> = [];
      const bollUpperData: Array<{ time: Time; value: number }> = [];
      const bollMidData: Array<{ time: Time; value: number }> = [];
      const bollLowerData: Array<{ time: Time; value: number }> = [];

      for (let i = 0; i < bars.length; i += 1) {
        const b = bars[i];
        const time = b.trade_date as Time;
        volData.push({
          time,
          value: b.volume ?? 0,
          color: b.close >= b.open ? CHART_TOKENS.upSoft : CHART_TOKENS.downSoft,
        });
        candleData.push({
          time,
          open: b.open,
          high: b.high,
          low: b.low,
          close: b.close,
        });
        if (b.ma5 != null && Number.isFinite(b.ma5)) ma5Data.push({ time, value: b.ma5 });
        if (b.ma10 != null && Number.isFinite(b.ma10)) ma10Data.push({ time, value: b.ma10 });
        if (b.ma20 != null && Number.isFinite(b.ma20)) ma20Data.push({ time, value: b.ma20 });
        if (b.ma60 != null && Number.isFinite(b.ma60)) ma60Data.push({ time, value: b.ma60 });
        if (b.boll_upper != null && Number.isFinite(b.boll_upper)) {
          bollUpperData.push({ time, value: b.boll_upper });
        }
        if (b.boll_mid != null && Number.isFinite(b.boll_mid)) {
          bollMidData.push({ time, value: b.boll_mid });
        }
        if (b.boll_lower != null && Number.isFinite(b.boll_lower)) {
          bollLowerData.push({ time, value: b.boll_lower });
        }
      }

      volSeries.setData(volData);
      overlays.ma5.setData(ma5Data);
      overlays.ma10.setData(ma10Data);
      overlays.ma20.setData(ma20Data);
      overlays.ma60.setData(ma60Data);
      overlays.bollUpper.setData(bollUpperData);
      overlays.bollMid.setData(bollMidData);
      overlays.bollLower.setData(bollLowerData);
      candleSeries.setData(candleData);

      const firstDate = bars[0]?.trade_date ?? "";
      if (prevFirstBarDateRef.current !== firstDate) {
        prevFirstBarDateRef.current = firstDate;
        chart.timeScale().fitContent();
      }
    }, [bars]);

    // 3. Sync price line markers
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

    // 4. Toggle MA / BOLL visibility without resetting zoom
    useEffect(() => {
      const overlays = overlayRef.current;
      if (!overlays) return;
      overlays.ma5.applyOptions({ visible: showMA });
      overlays.ma10.applyOptions({ visible: showMA });
      overlays.ma20.applyOptions({ visible: showMA });
      overlays.ma60.applyOptions({ visible: showMA });
    }, [showMA]);

    useEffect(() => {
      const overlays = overlayRef.current;
      if (!overlays) return;
      overlays.bollUpper.applyOptions({ visible: showBoll });
      overlays.bollMid.applyOptions({ visible: showBoll });
      overlays.bollLower.applyOptions({ visible: showBoll });
    }, [showBoll]);

    return (
      <div className="relative w-full overflow-hidden rounded-lg border border-slate-200 bg-white">
        <CandlestickLegend
          bars={bars}
          showMA={showMA}
          showBoll={showBoll}
          hoverListenerRef={hoverListenerRef}
        />
        <div
          ref={containerRef}
          data-testid="candlestick-chart"
          className="w-full"
          style={{ height }}
        />
      </div>
    );
  }
);

CandlestickChart.displayName = "CandlestickChart";
