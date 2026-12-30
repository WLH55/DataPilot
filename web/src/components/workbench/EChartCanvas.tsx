import { forwardRef, useEffect, useImperativeHandle, useRef } from "react";
import * as echarts from "echarts/core";
import type { ECharts, EChartsCoreOption } from "echarts/core";
import { BarChart, LineChart, PieChart, ScatterChart } from "echarts/charts";
import {
  DataZoomComponent,
  GridComponent,
  LegendComponent,
  TitleComponent,
  TooltipComponent,
} from "echarts/components";
import { CanvasRenderer } from "echarts/renderers";

echarts.use([
  BarChart,
  LineChart,
  PieChart,
  ScatterChart,
  GridComponent,
  TooltipComponent,
  LegendComponent,
  TitleComponent,
  DataZoomComponent,
  CanvasRenderer,
]);

export interface EChartCanvasHandle {
  exportPng: (filename: string) => void;
}

interface EChartCanvasProps {
  option: EChartsCoreOption;
  height?: number;
}

export const EChartCanvas = forwardRef<EChartCanvasHandle, EChartCanvasProps>(
  function EChartCanvas({ option, height = 320 }, ref) {
    const containerRef = useRef<HTMLDivElement | null>(null);
    const chartRef = useRef<ECharts | null>(null);

    useImperativeHandle(
      ref,
      () => ({
        exportPng(filename: string) {
          const instance = chartRef.current;
          if (!instance) return;
          const dataUrl = instance.getDataURL({
            type: "png",
            pixelRatio: 2,
            backgroundColor: "#ffffff",
          });
          const anchor = document.createElement("a");
          anchor.href = dataUrl;
          anchor.download = filename.endsWith(".png") ? filename : `${filename}.png`;
          document.body.appendChild(anchor);
          anchor.click();
          document.body.removeChild(anchor);
        },
      }),
      [],
    );

    useEffect(() => {
      const el = containerRef.current;
      if (!el) return;
      const chart = echarts.init(el, undefined, { renderer: "canvas" });
      chartRef.current = chart;

      const ro = new ResizeObserver(() => {
        chart.resize();
      });
      ro.observe(el);

      return () => {
        ro.disconnect();
        chart.dispose();
        chartRef.current = null;
      };
    }, []);

    useEffect(() => {
      chartRef.current?.setOption(option, { notMerge: true });
    }, [option]);

    return <div ref={containerRef} style={{ height }} className="w-full" />;
  },
);
