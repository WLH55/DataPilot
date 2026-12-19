"use client";

import { forwardRef, useEffect, useImperativeHandle, useRef, useState } from "react";
import type { ECharts, EChartsOption } from "echarts";

export interface EChartCanvasHandle {
  getPngDataUrl: () => string | null;
  resize: () => void;
}

interface EChartCanvasProps {
  option: EChartsOption;
  height?: number;
  className?: string;
}

export const EChartCanvas = forwardRef<EChartCanvasHandle, EChartCanvasProps>(
  function EChartCanvas({ option, height = 320, className = "" }, ref) {
    const containerRef = useRef<HTMLDivElement | null>(null);
    const chartRef = useRef<ECharts | null>(null);
    const latestOptionRef = useRef<EChartsOption>(option);
    const [ready, setReady] = useState(false);

    latestOptionRef.current = option;

    useImperativeHandle(
      ref,
      () => ({
        getPngDataUrl: () => {
          const instance = chartRef.current;
          if (!instance || instance.isDisposed()) {
            return null;
          }
          return instance.getDataURL({
            type: "png",
            pixelRatio: 2,
            backgroundColor: "#FFFFFF",
          });
        },
        resize: () => {
          const instance = chartRef.current;
          if (instance && !instance.isDisposed()) {
            instance.resize();
          }
        },
      }),
      [],
    );

    useEffect(() => {
      const container = containerRef.current;
      if (!container) {
        return;
      }

      let disposed = false;
      let frameId: number | null = null;
      let resizeObserver: ResizeObserver | null = null;

      async function initChart() {
        const echarts = await import("echarts");
        if (disposed || !containerRef.current) {
          return;
        }
        const instance = echarts.init(containerRef.current, undefined, {
          renderer: "canvas",
        });
        chartRef.current = instance;
        instance.setOption(latestOptionRef.current, { notMerge: true });
        setReady(true);

        if (typeof ResizeObserver !== "undefined") {
          resizeObserver = new ResizeObserver(() => {
            if (frameId !== null) {
              cancelAnimationFrame(frameId);
            }
            frameId = requestAnimationFrame(() => {
              if (!disposed && chartRef.current && !chartRef.current.isDisposed()) {
                chartRef.current.resize();
              }
            });
          });
          resizeObserver.observe(containerRef.current);
        }
      }

      void initChart();

      return () => {
        disposed = true;
        if (frameId !== null) {
          cancelAnimationFrame(frameId);
        }
        if (resizeObserver) {
          resizeObserver.disconnect();
        }
        if (chartRef.current && !chartRef.current.isDisposed()) {
          chartRef.current.dispose();
        }
        chartRef.current = null;
        setReady(false);
      };
    }, []);

    useEffect(() => {
      const instance = chartRef.current;
      if (!instance || instance.isDisposed()) {
        return;
      }
      instance.setOption(option, { notMerge: true });
    }, [option, ready]);

    return (
      <div className={`relative w-full ${className}`} style={{ height }}>
        <div ref={containerRef} className="h-full w-full" />
        {!ready ? (
          <div className="pointer-events-none absolute inset-0 flex items-center justify-center bg-[var(--bg-surface)]/80 text-xs text-[var(--text-muted)]">
            正在渲染图表...
          </div>
        ) : null}
      </div>
    );
  },
);
