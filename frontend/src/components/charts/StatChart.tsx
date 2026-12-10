import React, { useEffect, useRef } from "react";
import * as echarts from "echarts/core";
import { BarChart, LineChart } from "echarts/charts";
import {
  GridComponent,
  LegendComponent,
  MarkLineComponent,
  TooltipComponent,
} from "echarts/components";
import { CanvasRenderer } from "echarts/renderers";
import type { EChartsCoreOption } from "echarts/core";
import { canRenderCanvas } from "./canvasUtils";

echarts.use([
  LineChart,
  BarChart,
  GridComponent,
  TooltipComponent,
  LegendComponent,
  MarkLineComponent,
  CanvasRenderer,
]);

interface StatChartProps {
  option: EChartsCoreOption;
  height?: number;
  testId?: string;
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

    let rafId: number | null = null;
    const ro =
      typeof ResizeObserver !== "undefined"
        ? new ResizeObserver(() => {
            if (rafId !== null) return;
            rafId = window.requestAnimationFrame(() => {
              rafId = null;
              chart.resize();
            });
          })
        : null;
    ro?.observe(el);

    return () => {
      if (rafId !== null) {
        window.cancelAnimationFrame(rafId);
      }
      ro?.disconnect();
      chart.dispose();
      instanceRef.current = null;
    };
  }, []);

  useEffect(() => {
    if (instanceRef.current) {
      instanceRef.current.setOption(option, { notMerge: true });
    }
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
