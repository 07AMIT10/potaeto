'use client';

import { useEffect, useRef, useState } from 'react';
import uPlot from 'uplot';
import 'uplot/dist/uPlot.min.css';
import { duration } from '@/lib/movement/format';
import type { MovementSample } from '@/lib/movement/types';

/** The core already decimates to 3 000 points; never draw more on the canvas. */
export const CHART_MAX_POINTS = 3000;
const CHART_HEIGHT = 200;
const FALLBACK_WIDTH = 320;

const COLOR_SPEED = '#ed751a';
const COLOR_ELEVATION = '#2f8f83';
const COLOR_MUTED = '#8a8078';

export interface SessionChartProps {
  samples: MovementSample[];
  cursorIndex: number | null;
  onCursor: (index: number | null) => void;
}

/**
 * Smoothed speed and elevation for one session, x in elapsed seconds.
 *
 * The `/samples` route applies the pipeline's fixed 21 s centred smoother to
 * the stored speeds before serializing, so this chart plots that smoothed
 * series; raw per-second pace is never plotted. The cursor is 1:1 with the
 * decimated samples so the map marker can use the same index.
 */
export function SessionChart({ samples, cursorIndex, onCursor }: SessionChartProps) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const [plot, setPlot] = useState<uPlot | null>(null);
  const onCursorRef = useRef(onCursor);
  useEffect(() => {
    onCursorRef.current = onCursor;
  }, [onCursor]);

  const points = samples.slice(0, CHART_MAX_POINTS);
  const startMs = points[0]?.tMs ?? 0;
  const chartable = points.length >= 2;

  useEffect(() => {
    const target = containerRef.current;
    if (!chartable || !target) return;

    const xs = points.map((sample) => (sample.tMs - startMs) / 1000);
    const speed = points.map((sample) =>
      sample.speedMps === null ? null : sample.speedMps * 3.6,
    );
    const elevation = points.map((sample) => sample.eleM);

    const width = target.clientWidth > 0 ? target.clientWidth : FALLBACK_WIDTH;
    const options: uPlot.Options = {
      width,
      height: CHART_HEIGHT,
      legend: { show: false },
      cursor: {
        drag: { x: false, y: false },
        points: { show: true, size: 6 },
      },
      scales: {
        x: { time: false },
        speed: { auto: true },
        ele: { auto: true },
      },
      axes: [
        {
          stroke: COLOR_MUTED,
          grid: { stroke: 'rgba(138, 128, 120, 0.18)' },
          ticks: { stroke: 'rgba(138, 128, 120, 0.3)' },
          values: (_self, values) => values.map((value) => duration(value)),
        },
        {
          scale: 'speed',
          side: 3,
          stroke: COLOR_MUTED,
          grid: { stroke: 'rgba(138, 128, 120, 0.18)' },
          ticks: { stroke: 'rgba(138, 128, 120, 0.3)' },
          size: 60,
          values: (_self, values) => values.map((value) => `${value.toFixed(0)} km/h`),
        },
        {
          scale: 'ele',
          side: 1,
          stroke: COLOR_MUTED,
          grid: { stroke: 'rgba(138, 128, 120, 0.08)' },
          ticks: { stroke: 'rgba(138, 128, 120, 0.3)' },
          size: 56,
          values: (_self, values) => values.map((value) => `${value.toFixed(0)} m`),
        },
      ],
      series: [
        {},
        {
          label: 'Speed',
          scale: 'speed',
          stroke: COLOR_SPEED,
          width: 2,
          spanGaps: true,
          points: { show: false },
        },
        {
          label: 'Elevation',
          scale: 'ele',
          stroke: COLOR_ELEVATION,
          width: 1.5,
          spanGaps: true,
          points: { show: false },
        },
      ],
      hooks: {
        setCursor: [
          (self) => {
            const index = self.cursor.idx;
            onCursorRef.current(
              typeof index === 'number' && index >= 0 && index < points.length
                ? index
                : null,
            );
          },
        ],
      },
    };

    const nextPlot = new uPlot(
      options,
      [xs, speed, elevation] as uPlot.AlignedData,
      target,
    );
    setPlot(nextPlot);

    // uPlot's cursor is mouse-driven, and a touch drag over a canvas otherwise
    // scrolls the page without moving the crosshair. Track the finger directly
    // so a swipe reads out the route; drag-zoom is disabled above.
    const over = nextPlot.over;
    const moveToTouch = (event: TouchEvent) => {
      const touch = event.touches[0] ?? event.changedTouches[0];
      if (!touch) return;
      const rect = over.getBoundingClientRect();
      if (rect.width <= 0 || rect.height <= 0) return;
      const left = Math.min(Math.max(touch.clientX - rect.left, 0), rect.width);
      const top = Math.min(Math.max(touch.clientY - rect.top, 0), rect.height);
      nextPlot.setCursor({ left, top });
      event.preventDefault();
    };
    over.style.touchAction = 'none';
    over.addEventListener('touchstart', moveToTouch, { passive: false });
    over.addEventListener('touchmove', moveToTouch, { passive: false });

    return () => {
      over.removeEventListener('touchstart', moveToTouch);
      over.removeEventListener('touchmove', moveToTouch);
      nextPlot.destroy();
      setPlot(null);
    };
    // `points` is derived from `samples`; `startMs` moves with it.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [samples]);

  useEffect(() => {
    if (!plot) return;
    const target = containerRef.current;
    if (!target || typeof ResizeObserver === 'undefined') return;

    let frame = 0;
    const observer = new ResizeObserver(() => {
      if (frame) cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => {
        frame = 0;
        const width = target.clientWidth;
        if (width > 0) plot.setSize({ width, height: CHART_HEIGHT });
      });
    });
    observer.observe(target);
    return () => {
      observer.disconnect();
      if (frame) cancelAnimationFrame(frame);
    };
  }, [plot]);

  const cursorSample =
    cursorIndex !== null && cursorIndex >= 0 && cursorIndex < points.length
      ? points[cursorIndex]
      : null;

  return (
    <section className="card min-w-0 overflow-hidden p-4" aria-label="Speed and elevation">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <h2 className="text-sm font-semibold text-[var(--foreground)]">
          Speed and elevation
        </h2>
        <p
          data-testid="chart-cursor"
          className="text-[11px] tabular-nums text-[var(--muted)]"
        >
          {cursorSample
            ? `At ${duration((cursorSample.tMs - startMs) / 1000)}`
            : 'Touch the chart to follow the route'}
        </p>
      </div>
      {chartable ? (
        <div
          ref={containerRef}
          data-testid="session-chart"
          className="mt-3 w-full min-w-0 overflow-hidden"
        />
      ) : (
        <p className="mt-3 text-xs text-[var(--muted)]">
          Not enough recorded samples to draw this session.
        </p>
      )}
    </section>
  );
}
