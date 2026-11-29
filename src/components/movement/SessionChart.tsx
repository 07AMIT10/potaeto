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

export type SessionChartMetric = 'speed' | 'elevation';

export interface SessionChartProps {
  samples: MovementSample[];
  cursorIndex: number | null;
  onCursor: (index: number | null) => void;
  /** Which recorded series to plot; defaults to speed. */
  metric?: SessionChartMetric;
}

/**
 * One recorded series (speed or elevation) for a session, x in elapsed
 * seconds. The toggle in `SessionDetail` chooses which series is plotted.
 *
 * The `/samples` route applies the pipeline's fixed 21 s centred smoother to
 * the stored speeds before serializing, so the speed plot uses that smoothed
 * series; raw per-second pace is never plotted. The cursor is 1:1 with the
 * decimated samples so the map marker can use the same index.
 */
export function SessionChart({
  samples,
  cursorIndex,
  onCursor,
  metric = 'speed',
}: SessionChartProps) {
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
    const isElevation = metric === 'elevation';
    const scale = isElevation ? 'ele' : 'speed';
    const values = isElevation
      ? points.map((sample) => sample.eleM)
      : points.map((sample) =>
          sample.speedMps === null ? null : sample.speedMps * 3.6,
        );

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
        ...(isElevation ? { ele: { auto: true } } : { speed: { auto: true } }),
      },
      axes: [
        {
          stroke: COLOR_MUTED,
          grid: { stroke: 'rgba(138, 128, 120, 0.18)' },
          ticks: { stroke: 'rgba(138, 128, 120, 0.3)' },
          values: (_self, values) => values.map((value) => duration(value)),
        },
        {
          scale,
          side: isElevation ? 1 : 3,
          stroke: COLOR_MUTED,
          grid: { stroke: 'rgba(138, 128, 120, 0.18)' },
          ticks: { stroke: 'rgba(138, 128, 120, 0.3)' },
          size: isElevation ? 56 : 60,
          values: (_self, values) =>
            values.map((value) =>
              isElevation ? `${value.toFixed(0)} m` : `${value.toFixed(0)} km/h`,
            ),
        },
      ],
      series: [
        {},
        {
          label: isElevation ? 'Elevation' : 'Speed',
          scale,
          stroke: isElevation ? COLOR_ELEVATION : COLOR_SPEED,
          width: isElevation ? 1.5 : 2,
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

    const nextPlot = new uPlot(options, [xs, values] as uPlot.AlignedData, target);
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
    // `points` is derived from `samples`; `startMs` moves with it. Changing the
    // metric rebuilds the single-series plot with its own axis.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [samples, metric]);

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
    <section
      className="card min-w-0 overflow-hidden p-4"
      aria-label={metric === 'elevation' ? 'Elevation' : 'Speed'}
    >
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <h2 className="text-sm font-semibold text-[var(--foreground)]">
          {metric === 'elevation' ? 'Elevation' : 'Speed'}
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
