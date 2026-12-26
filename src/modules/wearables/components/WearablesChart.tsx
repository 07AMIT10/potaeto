'use client';

import { useEffect, useRef, useState, type KeyboardEvent } from 'react';
import uPlot from 'uplot';
import 'uplot/dist/uPlot.min.css';
import type { WearableSessionAnalysis } from '@/modules/wearables/lib/types';

/** Mirrors the server `/series` default cap; never hand uPlot more points. */
export const WEARABLES_CHART_MAX_POINTS = 2000;
const CHART_HEIGHT = 220;

type MetricTab = 'ppg' | 'hr' | 'motion' | 'pressure';

const SERIES_META: Record<MetricTab, { label: string; color: string; unit: string }> = {
  ppg: { label: 'Filtered Optical PPG', color: '#ed751a', unit: 'adc' },
  hr: { label: 'Hardware HR', color: '#ef4444', unit: 'bpm' },
  motion: { label: 'Accel Magnitude', color: '#2f8f83', unit: 'm/s²' },
  pressure: { label: 'Barometric Pressure', color: '#0ea5e9', unit: 'hPa' },
};

// HR-first order (P0 overhaul): heart rate is the primary signal users
// check; PPG (raw optical waveform) is demoted to last. The fallback below
// picks the first tab in this order with >=2 points, so sessions that only
// recorded PPG still land there.
const TAB_ORDER: MetricTab[] = ['hr', 'motion', 'pressure', 'ppg'];

type SeriesPoint = [number, number];

function seriesOrEmpty(value: unknown): SeriesPoint[] {
  return Array.isArray(value) ? (value as SeriesPoint[]) : [];
}

export function WearablesChart({ analysis }: { analysis: WearableSessionAnalysis }) {
  // Defensive: a pending/stale payload may arrive without `series` (or with
  // individual series missing). Never dereference it blindly — render the
  // empty state instead of crashing the whole shell.
  const series = (analysis?.series ?? {}) as Partial<WearableSessionAnalysis['series']>;
  const ppgFiltered = seriesOrEmpty(series.ppg_filtered);
  const hrBpm = seriesOrEmpty(series.hr_bpm);
  const accMag = seriesOrEmpty(series.acc_mag);
  const pressure = seriesOrEmpty(series.pressure);
  const markers = Array.isArray(series.markers) ? series.markers : [];
  const containerRef = useRef<HTMLDivElement | null>(null);
  const tabRefs = useRef<Partial<Record<MetricTab, HTMLButtonElement | null>>>({});
  const [plot, setPlot] = useState<uPlot | null>(null);
  const [readout, setReadout] = useState<string | null>(null);
  // `null` means "no explicit choice yet"; the effective tab is derived below
  // so a tab selected for one session cannot hide the next session's data.
  const [tab, setTab] = useState<MetricTab | null>(null);

  const counts: Record<MetricTab, number> = {
    ppg: ppgFiltered.length,
    hr: hrBpm.length,
    motion: accMag.length,
    pressure: pressure.length,
  };
  const fallbackTab = TAB_ORDER.find((id) => counts[id] >= 2) ?? 'pressure';
  const effectiveTab: MetricTab = tab && counts[tab] >= 2 ? tab : fallbackTab;

  const rawActiveData =
    effectiveTab === 'ppg'
      ? ppgFiltered
      : effectiveTab === 'hr'
        ? hrBpm
        : effectiveTab === 'motion'
          ? accMag
          : pressure;
  const activeData = rawActiveData.slice(0, WEARABLES_CHART_MAX_POINTS);
  const truncated = rawActiveData.length > activeData.length;
  const meta = SERIES_META[effectiveTab];

  useEffect(() => {
    const el = containerRef.current;
    if (!el || activeData.length < 2) return;

    const xs = activeData.map((p) => p[0]);
    const ys = activeData.map((p) => p[1]);
    const width = el.clientWidth > 0 ? el.clientWidth : 340;

    const nextPlot = new uPlot(
      {
        width,
        height: CHART_HEIGHT,
        legend: { show: false },
        scales: { x: { time: false }, y: { auto: true } },
        axes: [
          {
            stroke: '#8a8078',
            grid: { stroke: 'rgba(138, 128, 120, 0.16)' },
            values: (_u, vals) => vals.map((v) => `${v.toFixed(1)}s`),
          },
          {
            stroke: '#8a8078',
            grid: { stroke: 'rgba(138, 128, 120, 0.16)' },
            size: 62,
            values: (_u, vals) => vals.map((v) => `${v.toFixed(1)}`),
          },
        ],
        series: [
          {},
          {
            label: meta.label,
            stroke: meta.color,
            width: 2,
          },
        ],
        cursor: { show: true },
        hooks: {
          // Crosshair readout: uPlot's setCursor hook reports the nearest
          // point index; surface it as text instead of relying on the
          // (hidden) uPlot legend.
          setCursor: [
            (u) => {
              const idx = u.cursor.idx;
              if (idx == null || idx < 0 || idx >= xs.length) {
                setReadout(null);
                return;
              }
              const yVal = ys[idx];
              setReadout(
                `${meta.label}: ${xs[idx].toFixed(1)}s · ${
                  yVal == null ? 'no data' : `${yVal.toFixed(1)} ${meta.unit}`
                }`,
              );
            },
          ],
        },
      },
      [xs, ys],
      el,
    );
    setPlot(nextPlot);

    return () => {
      nextPlot.destroy();
      setPlot(null);
      setReadout(null);
    };
    // `activeData` is derived from the analysis payload; meta moves with it.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [analysis, effectiveTab]);

  // rAF-throttled resize, mirroring Movement's SessionChart: a burst of
  // ResizeObserver callbacks collapses into one setSize per frame.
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

  function handleTabKeyDown(event: KeyboardEvent<HTMLButtonElement>, index: number) {
    const enabled = TAB_ORDER.map((id) => ({
      id,
      count:
        id === 'ppg'
          ? ppgFiltered.length
          : id === 'hr'
            ? hrBpm.length
            : id === 'motion'
              ? accMag.length
              : pressure.length,
    })).filter((entry) => entry.count >= 2);
    if (enabled.length === 0) return;
    const current = enabled.findIndex((entry) => entry.id === effectiveTab);
    let nextIndex: number | null = null;
    if (event.key === 'ArrowRight') nextIndex = (current + 1) % enabled.length;
    else if (event.key === 'ArrowLeft')
      nextIndex = (current - 1 + enabled.length) % enabled.length;
    else if (event.key === 'Home') nextIndex = 0;
    else if (event.key === 'End') nextIndex = enabled.length - 1;
    else return;
    event.preventDefault();
    void index;
    const nextTab = enabled[nextIndex]?.id;
    if (!nextTab) return;
    setTab(nextTab);
    tabRefs.current[nextTab]?.focus();
  }

  const availableTabs: Array<{ id: MetricTab; count: number }> = TAB_ORDER.map((id) => ({
    id,
    count:
      id === 'ppg'
        ? ppgFiltered.length
        : id === 'hr'
          ? hrBpm.length
          : id === 'motion'
            ? accMag.length
            : pressure.length,
  }));

  const rangeText =
    activeData.length >= 2
      ? `${activeData[0][0].toFixed(1)}s to ${activeData[activeData.length - 1][0].toFixed(1)}s`
      : 'no recorded range';
  let minValue: number | null = null;
  let maxValue: number | null = null;
  for (const point of activeData) {
    if (minValue === null || point[1] < minValue) minValue = point[1];
    if (maxValue === null || point[1] > maxValue) maxValue = point[1];
  }
  const dataSummary =
    activeData.length >= 2 && minValue !== null && maxValue !== null
      ? `${meta.label}: ${activeData.length} points, ${rangeText}, minimum ${minValue.toFixed(1)} ${meta.unit}, maximum ${maxValue.toFixed(1)} ${meta.unit}.`
      : `${meta.label}: fewer than 2 points recorded.`;

  return (
    <section
      role="region"
      aria-label={`Session signal chart: ${meta.label}, ${rangeText}`}
      className="space-y-3"
    >
      <div role="tablist" aria-label="Signal series" className="flex flex-wrap gap-1.5">
        {availableTabs.map((item, index) => {
          const itemMeta = SERIES_META[item.id];
          const active = effectiveTab === item.id;
          return (
            <button
              key={item.id}
              ref={(el) => {
                tabRefs.current[item.id] = el;
              }}
              id={`wearables-chart-tab-${item.id}`}
              type="button"
              role="tab"
              aria-selected={active}
              aria-controls="wearables-chart-panel"
              tabIndex={active ? 0 : -1}
              disabled={item.count < 2}
              onClick={() => setTab(item.id)}
              onKeyDown={(e) => handleTabKeyDown(e, index)}
              className={`px-2.5 py-1 rounded-lg text-xs font-medium border transition-colors ${
                active
                  ? 'bg-potato-500 text-white border-potato-500'
                  : 'bg-[var(--card)] text-[var(--foreground)] border-[var(--card-border)] disabled:opacity-40'
              }`}
            >
              {itemMeta.label} ({item.count})
            </button>
          );
        })}
      </div>

      <div
        id="wearables-chart-panel"
        role="tabpanel"
        aria-labelledby={`wearables-chart-tab-${effectiveTab}`}
        tabIndex={0}
      >
        <p className="sr-only">{dataSummary}</p>
        {activeData.length >= 2 ? (
          <div ref={containerRef} aria-hidden="true" className="w-full min-h-[220px]" />
        ) : (
          <div className="rounded-lg border border-dashed border-[var(--card-border)] py-8 text-center text-xs text-[var(--muted)]">
            Fewer than 2 points recorded for {SERIES_META[effectiveTab].label}.
          </div>
        )}
      </div>
      <p role="status" aria-live="polite" className="text-[11px] text-[var(--muted)] min-h-[1rem]">
        {readout ?? `Cursor: ${meta.label} — move along the chart for the nearest reading.`}
      </p>
      {truncated && (
        <p className="text-[11px] text-[var(--muted)]">
          Showing the first {WEARABLES_CHART_MAX_POINTS} of {rawActiveData.length} points.
        </p>
      )}

      {markers.length > 0 && (
        <div className="text-xs text-[var(--muted)] flex flex-wrap gap-2">
          <span className="font-medium text-[var(--foreground)]">Event markers:</span>
          {markers.map((m, i) => (
            <span
              key={i}
              className="px-2 py-0.5 rounded bg-sky-500/10 text-sky-600 dark:text-sky-300 border border-sky-500/20"
            >
              #{m.seq} @ {m.t_s}s
            </span>
          ))}
        </div>
      )}
    </section>
  );
}
