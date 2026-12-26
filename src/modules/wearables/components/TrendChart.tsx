'use client';

import { useEffect, useRef } from 'react';
import uPlot from 'uplot';
import 'uplot/dist/uPlot.min.css';
import type { WearableTrendPoint } from '@/modules/wearables/lib/types';

const CHART_HEIGHT = 180;

export interface TrendChartProps {
  points: WearableTrendPoint[];
  label: string;
  /** Band (usual range) drawn from the window's median-of-halves quartiles. */
  band: { q1: number; q3: number } | null;
  /** Optional Y-axis tick formatter (e.g. "4h", "1.2k", "62 bpm"). */
  formatValue?: (v: number) => string;
  /** Called on scrub/hover/touch cursor move with the focused point (null on leave). */
  onFocusPoint?: (point: { date: string; value: number | null; avg7: number | null } | null) => void;
}

/**
 * Trailing 7-calendar-day mean. A window needs >=4 valid days, otherwise
 * the mean is null there (the line breaks rather than guessing).
 */
export function trailing7dMean(points: WearableTrendPoint[]): Array<number | null> {
  return points.map((point) => {
    const end = Date.parse(`${point.date}T00:00:00Z`);
    const window = points.filter((p) => {
      const t = Date.parse(`${p.date}T00:00:00Z`);
      return Number.isFinite(t) && t <= end && t > end - 7 * 86_400_000 && p.value != null;
    });
    if (window.length < 4) return null;
    return window.reduce((sum, p) => sum + (p.value ?? 0), 0) / window.length;
  });
}

export function TrendChart({
  points,
  label,
  band,
  formatValue,
  onFocusPoint,
}: TrendChartProps) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const onFocusPointRef = useRef(onFocusPoint);
  onFocusPointRef.current = onFocusPoint;

  const nonNull = points.filter((p) => p.value != null);
  const xs = points.map((p) => Date.parse(`${p.date}T00:00:00Z`) / 1000);
  const ys = points.map((p) => p.value);
  const meanYs = trailing7dMean(points);
  const bandUpper = band ? points.map(() => band.q3) : points.map(() => null);
  const bandLower = band ? points.map(() => band.q1) : points.map(() => null);

  useEffect(() => {
    const el = containerRef.current;
    if (!el || nonNull.length < 2) return;
    const width = el.clientWidth > 0 ? el.clientWidth : 340;
    const plot = new uPlot(
      {
        width,
        height: CHART_HEIGHT,
        legend: { show: false },
        scales: { x: { time: true }, y: { auto: true } },
        axes: [
          {
            stroke: '#8a8078',
            grid: { stroke: 'rgba(138, 128, 120, 0.16)' },
            values: (_u, splits) =>
              splits.map((ts) =>
                new Date(ts * 1000).toLocaleDateString(undefined, {
                  month: 'short',
                  day: 'numeric',
                  timeZone: 'UTC',
                }),
              ),
          },
          {
            stroke: '#8a8078',
            grid: { stroke: 'rgba(138, 128, 120, 0.16)' },
            size: 46,
            values: (_u, splits) =>
              splits.map((v) => (formatValue ? formatValue(v) : Math.round(v).toString())),
          },
        ],
        series: [
          {},
          // Usual-range band: upper edge carries the fill down to the
          // lower edge series; both edges are gap-free constants.
          {
            label: 'Usual range',
            stroke: 'rgba(237,117,26,0)',
            fill: 'rgba(237,117,26,0.14)',
            width: 1,
          },
          { label: '', stroke: 'rgba(237,117,26,0)', width: 1 },
          { label, stroke: '#ed751a', width: 2, points: { show: true, size: 4 }, spanGaps: false },
          {
            label: '7-day average',
            stroke: '#a78bfa',
            width: 1.5,
            spanGaps: false,
            dash: [4, 3],
          },
        ],
        cursor: { show: true },
        hooks: {
          setCursor: [
            (u) => {
              const callback = onFocusPointRef.current;
              if (!callback) return;
              const idx = u.cursor.idx;
              if (idx == null) {
                callback(null);
                return;
              }
              const point = points[idx];
              callback(
                point
                  ? { date: point.date, value: point.value, avg7: meanYs[idx] ?? null }
                  : null,
              );
            },
          ],
        },
      },
      [xs, bandUpper, bandLower, ys, meanYs],
      el,
    );

    let observer: ResizeObserver | null = null;
    if (typeof ResizeObserver === 'function') {
      observer = new ResizeObserver((entries) => {
        const entryWidth = entries?.[0]?.contentRect?.width;
        const nextWidth = entryWidth && entryWidth > 0 ? entryWidth : el.clientWidth;
        if (nextWidth > 0) {
          plot.setSize({ width: nextWidth, height: CHART_HEIGHT });
        }
      });
      observer.observe(el);
    }

    return () => {
      observer?.disconnect();
      plot.destroy();
    };
    // Points/label/band change together per metric/range selection.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [points, label, band, formatValue]);

  if (nonNull.length < 2) {
    return (
      <div className="rounded-lg border border-dashed border-[var(--card-border)] py-8 text-center text-xs text-[var(--muted)]">
        Not enough trend data yet — need at least 2 recorded days.
      </div>
    );
  }

  return (
    <div>
      <div ref={containerRef} aria-hidden="true" className="w-full min-h-[180px]" />
      <p className="sr-only">
        Trend chart for {label}: {nonNull.length} recorded days
        {band ? `, usual range ${band.q1.toFixed(1)} to ${band.q3.toFixed(1)}` : ''}. Gaps are
        shown as breaks, never filled with zero.
      </p>
    </div>
  );
}
