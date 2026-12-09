import React, { useEffect, useRef } from "react";
import * as echarts from "echarts/core";
import { BarChart, HeatmapChart, LineChart } from "echarts/charts";
import {
  GridComponent,
  LegendComponent,
  MarkLineComponent,
  TooltipComponent,
  VisualMapComponent,
} from "echarts/components";
import { CanvasRenderer } from "echarts/renderers";
import type { EChartsCoreOption } from "echarts/core";

echarts.use([
  LineChart,
  BarChart,
  HeatmapChart,
  GridComponent,
  TooltipComponent,
  LegendComponent,
  MarkLineComponent,
  VisualMapComponent,
  CanvasRenderer,
]);

interface StatChartProps {
  option: EChartsCoreOption;
  height?: number;
  testId?: string;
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

export const StatChart: React.FC<StatChartProps> = ({
  option,
  height = 260,
  testId = "stat-chart",
}) => {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const instanceRef = useRef<echarts.ECharts | null>(null);

  useEffect(() => {
    const el = containerRef.current;
    if (!el || !canRenderCanvas()) return;

    const chart = echarts.init(el);
    instanceRef.current = chart;
    chart.setOption(option, true);

    const ro =
      typeof ResizeObserver !== "undefined"
        ? new ResizeObserver(() => {
            chart.resize();
          })
        : null;
    ro?.observe(el);

    return () => {
      ro?.disconnect();
      chart.dispose();
      instanceRef.current = null;
    };
  }, [option]);

  return (
    <div
      ref={containerRef}
      data-testid={testId}
      className="w-full rounded-lg border border-slate-200 bg-white"
      style={{ height }}
    />
  );
};
