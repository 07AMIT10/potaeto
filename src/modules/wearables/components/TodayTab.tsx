'use client';

import { useMemo, useState } from 'react';
import dynamic from 'next/dynamic';
import {
  addDaysISO,
  browserOffsetMinutesForDate,
  deltaVsMedian,
  finiteNumber,
  formatCompactNumber,
  formatDayTitle,
  formatFloorsElevation,
  formatMinutes,
  formatSteps,
  HOURLY_CAPS,
  INTENSITY_COLORS,
  medianOf,
  MetricTile,
  offsetMinutesFromTzName,
  pad2,
  parseWallMs,
  personalMedian,
  quartilesOf,
  ringPct,
  SkeletonBars,
  sleepChipInfo,
  todayLocalISO,
  TREND_METRICS,
  TREND_RANGES,
  wallDayStartMs,
  type DailyState,
  type HourlyStream,
  type SeriesState,
  type TrendRange,
  type TrendState,
} from './helpers';
import type { WearableDailyRollup, WearableTrendMetric } from '@/modules/wearables/lib/types';

// Lazy trend chart (uPlot), same pattern as the shell: keeps the plotting
// library out of the initial route bundle and reserves the chart height.
const TrendChart = dynamic(
  () => import('./TrendChart').then((m) => m.TrendChart),
  {
    ssr: false,
    loading: () => (
      <div
        role="status"
        className="flex min-h-[180px] items-center justify-center rounded-lg border border-dashed border-[var(--card-border)] text-xs text-[var(--muted)]"
      >
        Loading chart…
      </div>
    ),
  },
);

export interface TodayTabProps {
  selectedDate: string;
  onSelectDate: (isoDate: string) => void;
  dailyState: DailyState;
  latestDay: WearableDailyRollup | null;
  seriesState: SeriesState;
  hrSeriesState: SeriesState;
  hourlyStream: HourlyStream;
  onHourlyStreamChange: (stream: HourlyStream) => void;
  onRetryDaily: () => void;
  onRetrySeries: () => void;
  trendState: TrendState;
  metric: WearableTrendMetric;
  range: TrendRange;
  onMetricChange: (metric: WearableTrendMetric) => void;
  onRangeChange: (range: TrendRange) => void;
}

/** Circular % -of-personal-baseline ring. Null renders a dashed track + em dash. */
function ScoreRing({
  label,
  pct,
  color,
  detail,
}: {
  label: string;
  pct: number | null;
  color: string;
  detail: string;
}) {
  const clamped = pct == null ? null : Math.max(0, Math.min(100, Math.round(pct)));
  const r = 26;
  const c = 2 * Math.PI * r;
  const dash = clamped == null ? 0 : (clamped / 100) * c;
  return (
    <div className="flex flex-col items-center gap-1 text-center tabular-nums">
      <svg
        width="68"
        height="68"
        viewBox="0 0 68 68"
        role="progressbar"
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={clamped ?? undefined}
        aria-valuetext={
          clamped == null ? `${label}: no data` : `${label}: ${clamped}% of your typical`
        }
        aria-label={`${label} vs your typical`}
        className="motion-reduce:[&_*]:transition-none"
      >
        <circle
          cx="34"
          cy="34"
          r={r}
          fill="none"
          strokeWidth="6"
          stroke="rgba(128,128,128,0.25)"
          strokeDasharray={clamped == null ? '4 5' : undefined}
        />
        {clamped != null && (
          <circle
            cx="34"
            cy="34"
            r={r}
            fill="none"
            strokeWidth="6"
            strokeLinecap="round"
            stroke={color}
            strokeDasharray={`${dash} ${c}`}
            transform="rotate(-90 34 34)"
            style={{ transition: 'stroke-dasharray 0.6s ease' }}
          />
        )}
        <text
          x="34"
          y="38"
          textAnchor="middle"
          fontSize="15"
          fontWeight="700"
          fill="currentColor"
          className="tabular-nums"
        >
          {clamped == null ? '—' : `${clamped}%`}
        </text>
      </svg>
      <span className="text-xs font-medium text-[var(--foreground)]">{label}</span>
      <span className="text-[10px] leading-tight text-[var(--muted)]">{detail}</span>
    </div>
  );
}

function QualityGateBanner({ day }: { day: WearableDailyRollup }) {
  const validity = (day.sleep_validity ?? '').toLowerCase();
  const lowCoverage = day.coverage_pct != null && day.coverage_pct < 70;
  const lowTier = day.quality_tier === 'low';
  const partialSleep = validity === 'partial' || validity === 'invalid';
  if (!lowCoverage && !lowTier && !partialSleep) return null;
  const parts: string[] = [];
  if (lowCoverage) {
    parts.push(
      `Partial day${
        day.worn_min != null
          ? ` · worn ${formatMinutes(day.worn_min)} (${Math.round(day.coverage_pct ?? 0)}%)`
          : ''
      }`,
    );
  }
  if (lowTier) parts.push(`Low quality${day.quality_tier ? ` (${day.quality_tier})` : ''}`);
  if (partialSleep && day.sleep_tst_min != null) parts.push('Sleep is estimated');
  if (partialSleep && day.sleep_tst_min == null) {
    parts.push(validity === 'invalid' ? 'Invalid sleep night' : 'Partial sleep night');
  }
  return (
    <p
      role="status"
      className="rounded-xl border border-amber-500/40 bg-amber-500/10 px-3 py-1.5 text-[11px] leading-snug text-amber-800 dark:text-amber-300"
    >
      {parts.join(' · ')} · estimates may vary
    </p>
  );
}

/** One-night sleep bar: onset->wake span, solid TST portion, WASO remainder, midpoint diamond. */
function SleepTimelineBar({ day }: { day: WearableDailyRollup }) {
  const onsetMs = parseWallMs(day.sleep_onset_local);
  const wakeMs = parseWallMs(day.sleep_wake_local);
  const midMs = parseWallMs(day.sleep_midpoint_local);
  if (onsetMs == null || wakeMs == null || wakeMs <= onsetMs) return null;
  const span = wakeMs - onsetMs;
  const tstShare =
    day.sleep_tst_min != null
      ? Math.max(0, Math.min(1, (day.sleep_tst_min * 60_000) / span))
      : 0;
  const midPct =
    midMs != null ? Math.max(0, Math.min(100, ((midMs - onsetMs) / span) * 100)) : null;
  const onsetTime = day.sleep_onset_local ? day.sleep_onset_local.slice(11, 16) : '';
  const wakeTime = day.sleep_wake_local ? day.sleep_wake_local.slice(11, 16) : '';
  return (
    <div className="space-y-1">
      <div
        className="relative h-3.5 rounded-full bg-indigo-400/20 border border-indigo-400/30"
        aria-hidden="true"
      >
        <div
          className="absolute inset-y-0 left-0 rounded-full bg-indigo-500"
          style={{ width: `${tstShare * 100}%` }}
        />
        {midPct != null && (
          <span
            className="absolute top-1/2 -translate-y-1/2 -translate-x-1/2 text-indigo-600 dark:text-indigo-300 text-[10px] leading-none"
            style={{ left: `${midPct}%` }}
          >
            ◆
          </span>
        )}
      </div>
      <div className="flex justify-between text-[10px] text-[var(--muted)]">
        <span>Onset {onsetTime}</span>
        <span>
          {day.waso_min != null ? `WASO ${formatMinutes(day.waso_min)}` : 'solid bar = time asleep'}
          {midPct != null ? ' · ◆ midpoint' : ''}
        </span>
        <span>Wake {wakeTime}</span>
      </div>
    </div>
  );
}

function IntensityStack({ day }: { day: WearableDailyRollup | null }) {
  const segments: Array<{ name: string; value: number | null | undefined }> = [
    { name: 'Sedentary', value: day?.sedentary_min },
    { name: 'Light', value: day?.light_min },
    { name: 'Moderate', value: day?.body?.moderate_min },
    { name: 'Vigorous', value: day?.body?.vigorous_min },
  ];
  const total = segments.reduce((sum, s) => sum + (s.value ?? 0), 0);
  return (
    <div className="space-y-1.5">
      <div
        className="flex h-3.5 w-full overflow-hidden rounded-full border border-[var(--card-border)]"
        aria-hidden="true"
      >
        {segments.map((seg, i) =>
          seg.value == null ? (
            <div
              key={seg.name}
              className="h-full flex-1 bg-black/10 dark:bg-white/10"
              style={{
                backgroundImage:
                  'repeating-linear-gradient(45deg, rgba(128,128,128,0.35) 0 3px, transparent 3px 6px)',
              }}
            />
          ) : (
            <div
              key={seg.name}
              className="h-full"
              style={{
                width: total > 0 ? `${(seg.value / total) * 100}%` : '0%',
                backgroundColor: INTENSITY_COLORS[i],
              }}
            />
          ),
        )}
      </div>
      <p className="text-[11px] text-[var(--muted)]">
        {segments
          .map(
            (seg) =>
              `${seg.name} ${seg.value != null ? formatMinutes(seg.value) : 'Not recorded'}`,
          )
          .join(' · ')}
      </p>
    </div>
  );
}

function Sparkline({
  label,
  days,
  get,
  color,
}: {
  label: string;
  days: WearableDailyRollup[];
  get: (d: WearableDailyRollup) => number | null | undefined;
  color: string;
}) {
  const values = days.map(get);
  const present = values.filter((v): v is number => v != null && Number.isFinite(v));
  if (present.length < 2) return null;
  const min = Math.min(...present);
  const max = Math.max(...present);
  const range = max - min || 1;
  const w = 260;
  const h = 36;
  const stepX = values.length > 1 ? w / (values.length - 1) : w;
  let path = '';
  values.forEach((v, i) => {
    if (v == null || !Number.isFinite(v)) return;
    const x = i * stepX;
    const y = h - 4 - ((v - min) / range) * (h - 8);
    path += `${path === '' || values[i - 1] == null ? 'M' : 'L'}${x.toFixed(1)},${y.toFixed(1)} `;
  });
  return (
    <svg
      viewBox={`0 0 ${w} ${h}`}
      className="h-9 w-full"
      role="img"
      aria-label={`${label} trend sparkline`}
      preserveAspectRatio="none"
    >
      <path d={path.trim()} fill="none" stroke={color} strokeWidth="1.8" />
    </svg>
  );
}

function HourlyChart({
  day,
  accelState,
  hrState,
  stream,
  onStreamChange,
  onRetry,
}: {
  day: WearableDailyRollup;
  accelState: SeriesState;
  hrState: SeriesState;
  stream: HourlyStream;
  onStreamChange: (s: HourlyStream) => void;
  onRetry: () => void;
}) {
  const [scrub, setScrub] = useState<string | null>(null);
  const activeState = stream === 'acc_mag' ? accelState : hrState;
  const offsetMinutes =
    offsetMinutesFromTzName(day.tz_name) ?? browserOffsetMinutesForDate(day.date);
  const onsetWallMs = parseWallMs(day.sleep_onset_local);
  const wakeWallMs = parseWallMs(day.sleep_wake_local);
  const dayStartMs = wallDayStartMs(day.date);

  // The /series endpoint returns bucket MEANS (3600s for accel already
  // hourly; 300s for HR, averaged here into hours), so the legend's "hourly
  // mean" wording matches the computation.
  const pointsByHour = new Map<number, { sum: number; n: number }>();
  if (activeState.status === 'ready') {
    for (const point of activeState.points) {
      const shiftedIndex = Math.floor((point.t_ms + offsetMinutes * 60_000) / 3_600_000);
      const hour = ((shiftedIndex % 24) + 24) % 24;
      const agg = pointsByHour.get(hour) ?? { sum: 0, n: 0 };
      agg.sum += point.value;
      agg.n += 1;
      pointsByHour.set(hour, agg);
    }
  }
  const hourMean = (hour: number): number | undefined => {
    const agg = pointsByHour.get(hour);
    return agg ? agg.sum / agg.n : undefined;
  };
  const { cap, legend, unit } = HOURLY_CAPS[stream];
  const onsetTime = day.sleep_onset_local ? day.sleep_onset_local.slice(11, 16) : null;
  const wakeTime = day.sleep_wake_local ? day.sleep_wake_local.slice(11, 16) : null;
  const summaryText =
    `Day timeline for ${day.date}: ` +
    (onsetTime && wakeTime
      ? `sleep from ${onsetTime} to ${wakeTime}. `
      : 'no scored sleep window. ') +
    (activeState.status === 'ready'
      ? `Movement recorded in ${pointsByHour.size} of 24 hours.`
      : 'Hourly movement is unavailable for this day.');

  return (
    <div className="space-y-2">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="text-xs font-medium text-[var(--foreground)]">Hourly</p>
        <div role="group" aria-label="Hourly stream" className="flex gap-1">
          {(
            [
              { id: 'acc_mag', label: 'Accel' },
              { id: 'hr_bpm', label: 'HR' },
            ] as const
          ).map((opt) => (
            <button
              key={opt.id}
              type="button"
              aria-pressed={stream === opt.id}
              onClick={() => onStreamChange(opt.id)}
              className={`px-2.5 py-1 rounded-full text-[11px] font-medium border ${
                stream === opt.id
                  ? 'bg-potato-500 text-white border-potato-500'
                  : 'bg-[var(--card)] border-[var(--card-border)] text-[var(--foreground)]'
              }`}
            >
              {opt.label}
            </button>
          ))}
        </div>
      </div>
      <p className="sr-only">{summaryText}</p>
      <p aria-live="polite" className="text-[11px] text-[var(--muted)] min-h-[1rem]">
        {scrub ?? ''}
      </p>
      {activeState.status === 'loading' && (
        <p role="status" className="text-xs text-[var(--muted)]">
          {stream === 'acc_mag' ? 'Loading hourly movement…' : 'Loading hourly heart rate…'}
        </p>
      )}
      <div data-testid="day-timeline" className="space-y-1">
        <div className="grid grid-cols-[repeat(24,minmax(0,1fr))] gap-0.5" aria-hidden="true">
          {Array.from({ length: 24 }).map((_, hour) => {
            const cellStart = dayStartMs + hour * 3_600_000;
            const cellEnd = cellStart + 3_600_000;
            const isSleep =
              onsetWallMs !== null &&
              wakeWallMs !== null &&
              cellStart < wakeWallMs &&
              cellEnd > onsetWallMs;
            const meanValue = hourMean(hour);
            const hasData = activeState.status === 'ready' && meanValue !== undefined;
            const barHeight =
              hasData && meanValue != null
                ? Math.max(6, Math.round((Math.min(meanValue, cap) / cap) * 100))
                : 0;
            const readout = `${pad2(hour)}:00${isSleep ? ' · sleep' : ''}${
              activeState.status === 'ready'
                ? hasData
                  ? ` · ${meanValue!.toFixed(1)} ${unit}`
                  : ' · no data'
                : ''
            }`;
            return (
              <div
                key={hour}
                title={readout}
                onMouseEnter={() => setScrub(readout)}
                onClick={() => setScrub(readout)}
                className={`relative h-14 rounded-sm border border-[var(--card-border)] ${
                  isSleep ? 'bg-indigo-400/25' : ''
                } ${activeState.status === 'ready' && !hasData ? 'bg-black/5 dark:bg-white/5' : ''}`}
                style={
                  activeState.status === 'ready' && !hasData
                    ? {
                        backgroundImage:
                          'repeating-linear-gradient(45deg, rgba(128,128,128,0.18) 0 4px, transparent 4px 8px)',
                      }
                    : undefined
                }
              >
                {barHeight > 0 && (
                  <div
                    className={`absolute bottom-0 left-[15%] right-[15%] rounded-t ${
                      stream === 'acc_mag' ? 'bg-potato-500' : 'bg-red-400'
                    }`}
                    style={{ height: `${barHeight}%` }}
                  />
                )}
              </div>
            );
          })}
        </div>
        <div className="flex justify-between text-[10px] text-[var(--muted)]" aria-hidden="true">
          <span>00</span>
          <span>06</span>
          <span>12</span>
          <span>18</span>
          <span>24</span>
        </div>
      </div>
      <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px] text-[var(--muted)]">
        <span className="inline-flex items-center gap-1.5">
          <span className="inline-block h-2.5 w-2.5 rounded-sm bg-indigo-400/40 border border-[var(--card-border)]" />
          Sleep
        </span>
        <span className="inline-flex items-center gap-1.5">
          <span
            className={`inline-block h-2.5 w-2.5 rounded-sm ${
              stream === 'acc_mag' ? 'bg-potato-500' : 'bg-red-400'
            }`}
          />
          {legend}
        </span>
        <span className="inline-flex items-center gap-1.5">
          <span className="inline-block h-2.5 w-2.5 rounded-sm bg-black/10 dark:bg-white/10 border border-dashed border-[var(--card-border)]" />
          No data
        </span>
      </div>
      {activeState.status === 'ready' && pointsByHour.size === 0 && (
        <p className="text-[11px] text-[var(--muted)]">
          No hourly movement recorded for this day — showing the sleep window only.
        </p>
      )}
      {(activeState.status === 'error' || activeState.status === 'unavailable') && (
        <div className="flex flex-wrap items-center gap-2 text-[11px] text-[var(--muted)]">
          <p>
            Hourly movement unavailable
            {activeState.message ? ` (${activeState.message})` : ''} — showing the sleep window only.
          </p>
          {activeState.status === 'error' && (
            <button type="button" onClick={onRetry} className="btn-secondary text-[11px] px-2 py-1">
              Retry hourly movement
            </button>
          )}
        </div>
      )}
    </div>
  );
}

function WeekStrip({
  days,
  selectedDate,
  onSelectDate,
}: {
  days: WearableDailyRollup[];
  selectedDate: string;
  onSelectDate: (isoDate: string) => void;
}) {
  const byDate = new Map(days.map((d) => [d.date, d]));
  const dates = Array.from({ length: 7 }).map((_, i) => addDaysISO(selectedDate, i - 6));
  const useSteps = dates.some((date) => byDate.get(date)?.steps_delta != null);
  const values = dates.map((date) => {
    const row = byDate.get(date);
    if (!row) return null;
    return useSteps ? row.steps_delta : (row.activity_min ?? row.active_min);
  });
  const present = values.filter((v): v is number => v !== null);
  const maxValue = present.length > 0 ? Math.max(...present) : 0;
  const summary =
    `Last 7 days ${useSteps ? 'steps' : 'active minutes'}: ` +
    dates
      .map(
        (date, i) =>
          `${formatDayTitle(date)} ${values[i] !== null ? Math.round(values[i]!) : 'no data'}`,
      )
      .join(', ') +
    '.';

  return (
    <div className="space-y-1.5">
      <p className="sr-only">{summary}</p>
      <div className="grid grid-cols-7 gap-1.5">
        {dates.map((date, i) => {
          const value = values[i];
          const height =
            value !== null && maxValue > 0
              ? Math.max(10, Math.round((value / maxValue) * 100))
              : 0;
          const isSelected = date === selectedDate;
          const label = `${formatDayTitle(date)}: ${
            value !== null
              ? `${Math.round(value).toLocaleString()} ${useSteps ? 'steps' : 'active min'}`
              : 'no data'
          }`;
          return (
            <button
              key={date}
              type="button"
              onClick={() => onSelectDate(date)}
              aria-label={label}
              aria-current={isSelected ? 'date' : undefined}
              className={`flex min-h-[44px] flex-col items-center justify-end gap-0.5 rounded-md border bg-black/5 dark:bg-white/5 px-0.5 pb-1 pt-1 ${
                isSelected ? 'border-potato-500' : 'border-[var(--card-border)]'
              } ${value === null ? 'border-dashed' : ''}`}
            >
              <span className="flex h-8 w-full items-end" aria-hidden="true">
                {height > 0 && (
                  <span
                    className="block w-full rounded-b-md bg-potato-500/80"
                    style={{ height: `${height}%` }}
                  />
                )}
              </span>
              <span className="text-[10px] leading-none text-[var(--muted)]">
                {formatDayTitle(date).split(' ')[0]}
              </span>
              {isSelected && value !== null && (
                <span className="text-[10px] font-semibold leading-none text-[var(--foreground)]">
                  {useSteps ? Math.round(value).toLocaleString() : `${Math.round(value)}m`}
                </span>
              )}
            </button>
          );
        })}
      </div>
      <p className="text-[11px] text-[var(--muted)]">
        Last 7 days · {useSteps ? 'steps' : 'active minutes'}
      </p>
    </div>
  );
}

type TrendFocusPoint = { date: string; value: number | null; avg7: number | null };

function trendAxisFormatter(metricDef: { id: WearableTrendMetric; format: (v: number) => string }) {
  switch (metricDef.id) {
    case 'sleep_tst_min':
    case 'activity_min':
      return (v: number) => (v >= 60 ? `${Math.round(v / 60)}h` : `${Math.round(v)}m`);
    case 'steps_delta':
      return (v: number) => (v >= 1000 ? `${(v / 1000).toFixed(1)}k` : `${Math.round(v)}`);
    default:
      return metricDef.format;
  }
}

function TrendsSection({
  trendState,
  metric,
  range,
  onMetricChange,
  onRangeChange,
}: {
  trendState: TrendState;
  metric: WearableTrendMetric;
  range: TrendRange;
  onMetricChange: (m: WearableTrendMetric) => void;
  onRangeChange: (r: TrendRange) => void;
}) {
  const rangeDef = TREND_RANGES.find((r) => r.id === range) ?? TREND_RANGES[1];
  const metricDef = TREND_METRICS.find((m) => m.id === metric) ?? TREND_METRICS[0];
  // Focus state is tagged with the selection/points it came from, so a
  // metric/range switch or refetch drops the stale readout without an effect.
  const [focus, setFocus] = useState<{
    metric: WearableTrendMetric;
    range: TrendRange;
    points: TrendState['points'];
    point: TrendFocusPoint;
  } | null>(null);
  const focusedPoint =
    focus && focus.metric === metric && focus.range === range && focus.points === trendState.points
      ? focus.point
      : null;
  const sliced = useMemo(
    () => trendState.points.slice(-rangeDef.days),
    [trendState.points, rangeDef.days],
  );
  const band = useMemo(() => quartilesOf(sliced.map((p) => p.value)), [sliced]);
  const formatValue = useMemo(() => trendAxisFormatter(metricDef), [metricDef]);

  const valid = sliced.filter((p) => p.value != null);
  const latest = valid.length > 0 ? valid[valid.length - 1].value : null;
  const last7 = valid.slice(-7).map((p) => p.value ?? 0);
  const avg7 = last7.length > 0 ? last7.reduce((a, b) => a + b, 0) / last7.length : null;

  return (
    <section className="card p-4 space-y-3" aria-label="Trends">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="font-semibold text-sm text-[var(--foreground)]">Trends</h2>
        <div role="group" aria-label="Trend range" className="flex gap-1">
          {TREND_RANGES.map((r) => (
            <button
              key={r.id}
              type="button"
              aria-pressed={range === r.id}
              onClick={() => onRangeChange(r.id)}
              className={`px-2.5 py-1 rounded-full text-[11px] font-medium border ${
                range === r.id
                  ? 'bg-potato-500 text-white border-potato-500'
                  : 'bg-[var(--card)] border-[var(--card-border)] text-[var(--foreground)]'
              }`}
            >
              {r.label}
            </button>
          ))}
        </div>
      </div>
      <div
        role="group"
        aria-label="Trend metric"
        className="flex flex-nowrap gap-1 overflow-x-auto pb-0.5"
      >
        {TREND_METRICS.map((m) => (
          <button
            key={m.id}
            type="button"
            aria-pressed={metric === m.id}
            onClick={() => onMetricChange(m.id)}
            className={`shrink-0 whitespace-nowrap px-2.5 py-1 rounded-full text-[11px] font-medium border ${
              metric === m.id
                ? 'bg-potato-500 text-white border-potato-500'
                : 'bg-[var(--card)] border-[var(--card-border)] text-[var(--foreground)]'
            }`}
          >
            {m.label}
          </button>
        ))}
      </div>
      {trendState.status === 'loading' ? (
        <p role="status" className="text-xs text-[var(--muted)]">
          Loading trends…
        </p>
      ) : trendState.status === 'error' ? (
        <p role="alert" className="text-xs text-red-500">
          Trends unavailable — try another range or metric.
        </p>
      ) : valid.length < 2 ? (
        <div className="rounded-lg border border-dashed border-[var(--card-border)] py-8 text-center text-xs text-[var(--muted)]">
          Not enough trend data yet — need at least 2 recorded days.
          <span className="block mt-1">
            {valid.length} of {rangeDef.days} days recorded
          </span>
        </div>
      ) : (
        <>
          <p className="text-xs text-[var(--muted)]" aria-live="polite">
            {focusedPoint ? (
              <>
                <span className="font-semibold text-[var(--foreground)] tabular-nums">
                  {focusedPoint.value != null ? metricDef.format(focusedPoint.value) : '—'}
                </span>
                {focusedPoint.avg7 != null &&
                  ` · 7-day average ${metricDef.format(focusedPoint.avg7)}`}
                {` · ${formatDayTitle(focusedPoint.date)}`}
              </>
            ) : (
              <>
                <span className="font-semibold text-[var(--foreground)] tabular-nums">
                  {latest != null ? metricDef.format(latest) : '—'}
                </span>
                {avg7 != null && ` · 7-day average ${metricDef.format(avg7)}`}
                {band && ` · Usual ${metricDef.format(band.q1)}–${metricDef.format(band.q3)}`}
                {` · ${valid.length} of ${rangeDef.days} days recorded`}
              </>
            )}
          </p>
          <TrendChart
            points={sliced}
            label={metricDef.label}
            band={band}
            formatValue={formatValue}
            onFocusPoint={(point) => {
              if (!point) {
                setFocus(null);
                return;
              }
              setFocus({
                metric,
                range,
                points: trendState.points,
                point,
              });
            }}
          />
          <div
            className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-[var(--muted)]"
            aria-label="Trend chart key"
          >
            <span className="font-medium text-potato-500">— Value</span>
            <span className="font-medium text-violet-400">-- 7d avg</span>
            <span className="inline-flex items-center gap-1.5">
              <span
                aria-hidden="true"
                className="inline-block h-2.5 w-3 rounded-sm border border-potato-500/30 bg-potato-500/15"
              />
              <span>Usual</span>
            </span>
          </div>
        </>
      )}
    </section>
  );
}

export function TodayTab({
  selectedDate,
  onSelectDate,
  dailyState,
  latestDay,
  seriesState,
  hrSeriesState,
  hourlyStream,
  onHourlyStreamChange,
  onRetryDaily,
  onRetrySeries,
  trendState,
  metric,
  range,
  onMetricChange,
  onRangeChange,
}: TodayTabProps) {
  const todayIso = todayLocalISO();
  const isToday = selectedDate === todayIso;
  const allDays = dailyState.days;

  function shiftDate(deltaDays: number) {
    const next = addDaysISO(selectedDate, deltaDays);
    if (next > todayIso) return;
    onSelectDate(next);
  }

  const sleepValue =
    latestDay?.sleep_tst_min != null ? formatMinutes(latestDay.sleep_tst_min) : 'Not recorded';
  const activityValue = (() => {
    const active = latestDay?.activity_min ?? latestDay?.active_min;
    return active != null ? formatMinutes(active) : 'Not recorded';
  })();
  const restingValue =
    latestDay?.resting_hr_bpm != null
      ? `${Math.round(latestDay.resting_hr_bpm)} bpm`
      : 'No reliable reading';
  // Pooled HRV comes ONLY from hrv_rmssd_ms; nightly HRV is a separate
  // signal (body.nightly_rmssd_ms; body.nightly_log_rmssd is its log-scale
  // counterpart, not an ms value) and must not be conflated with pooled.
  const pooledHrv = latestDay?.hrv_rmssd_ms ?? null;
  const nightlyHrv = latestDay?.body?.nightly_rmssd_ms ?? null;
  const hrvValue = pooledHrv != null ? `${pooledHrv.toFixed(1)} ms` : 'No reliable reading';
  const showHrvNoReading =
    pooledHrv == null && nightlyHrv == null && latestDay?.resting_hr_bpm != null;

  const sleepMedian = personalMedian(allDays, selectedDate, (d) => {
    const v = (d.sleep_validity ?? '').toLowerCase();
    return v === 'partial' || v === 'invalid' ? null : d.sleep_tst_min;
  });
  const stepsMedian = personalMedian(allDays, selectedDate, (d) => d.steps_delta);
  const pooledMedian = personalMedian(allDays, selectedDate, (d) => d.hrv_rmssd_ms);
  const restingMedian = personalMedian(allDays, selectedDate, (d) => d.resting_hr_bpm);
  const recoveryPct =
    pooledHrv != null && pooledMedian != null
      ? ringPct(pooledHrv, pooledMedian)
      : ringPct(latestDay?.resting_hr_bpm, restingMedian, true);
  const restingQuartiles = quartilesOf(allDays.map((d) => d.resting_hr_bpm));

  const sleepDelta =
    latestDay?.sleep_tst_min != null && sleepMedian != null
      ? deltaVsMedian(latestDay.sleep_tst_min, sleepMedian, formatMinutes)
      : null;
  const stepsDelta =
    latestDay?.steps_delta != null && stepsMedian != null
      ? deltaVsMedian(
          latestDay.steps_delta,
          stepsMedian,
          (n) => `${Math.round(n).toLocaleString()}`,
          { preferPct: true },
        )
      : null;
  const stepsProgress =
    latestDay?.steps_delta != null && stepsMedian != null && stepsMedian > 0
      ? Math.max(0, Math.min(100, (latestDay.steps_delta / stepsMedian) * 100))
      : null;

  const chip = latestDay ? sleepChipInfo(latestDay) : null;

  // 14-day sleep balance: only fully-valid nights count toward the debt
  // denominator. Partial/invalid nights are flagged but excluded — counting
  // them would understate debt against a median built from complete nights.
  const last14 = [...allDays]
    .filter((d) => d.date <= selectedDate)
    .sort((a, b) => a.date.localeCompare(b.date))
    .slice(-14);
  const validNights = last14.filter((d) => {
    const v = (d.sleep_validity ?? '').toLowerCase();
    return d.sleep_tst_min != null && v !== 'partial' && v !== 'invalid';
  });
  const validMedian = medianOf(validNights.map((d) => d.sleep_tst_min));
  const sleepBalance =
    validNights.length >= 5 && validMedian != null
      ? validNights.reduce((sum, d) => sum + (d.sleep_tst_min ?? 0) - validMedian, 0)
      : null;

  // Server emits these inside `body` (rollups.py body_extras), not top-level.
  const cadence = latestDay?.body?.cadence_steps_min ?? null;
  const longestBout = latestDay?.body?.sedentary_longest_bout_min ?? null;
  const lightConfirmedSleep =
    typeof latestDay?.body?.light_confirmed_sleep === 'boolean'
      ? latestDay.body.light_confirmed_sleep
      : null;
  const soloHrMedian = finiteNumber(latestDay?.body?.solo_hr_bpm_median);
  const soloHrMae = finiteNumber(latestDay?.body?.ppg_vs_pah_hr_mae_bpm);
  const daylightMin = finiteNumber(latestDay?.body?.daylight_min);
  const floorsEst = finiteNumber(latestDay?.body?.floors_est);
  const elevationGainM = finiteNumber(latestDay?.body?.elevation_gain_m);
  const tagEntries = useMemo(() => {
    const rawTags = latestDay?.body?.tags;
    if (!rawTags || typeof rawTags !== 'object') return [];
    return Object.entries(rawTags).filter(
      ([, tag]) =>
        tag && typeof tag === 'object' && typeof tag.count === 'number' && tag.count > 0,
    );
  }, [latestDay?.body?.tags]);

  const sleepTiles = latestDay
    ? [
        {
          label: 'Efficiency',
          value:
            latestDay.sleep_efficiency != null
              ? `${Math.round(latestDay.sleep_efficiency)}%`
              : 'Not recorded',
        },
        {
          label: 'WASO',
          value:
            latestDay.waso_min != null ? formatMinutes(latestDay.waso_min) : 'Not recorded',
        },
        {
          label: 'Awakenings',
          value: latestDay.awakenings != null ? `${latestDay.awakenings}` : 'Not recorded',
        },
      ]
    : [];

  return (
    <div className="space-y-4">
      <div className="flex items-center gap-2 rounded-xl border border-[var(--card-border)] bg-[var(--card)] px-2 py-1.5 focus-within:ring-2 focus-within:ring-potato-400/40">
        <button
          type="button"
          aria-label="Previous day"
          onClick={() => shiftDate(-1)}
          className="btn-ghost border border-[var(--card-border)] text-sm px-2.5 py-1.5 min-h-[44px] shrink-0"
        >
          ‹
        </button>
        <div className="relative flex min-w-0 flex-1 items-center justify-center rounded-lg px-2 py-1.5 text-center min-h-[44px]">
          <h2 className="truncate font-semibold text-sm text-[var(--foreground)]">
            {isToday ? `Today · ${formatDayTitle(selectedDate)}` : formatDayTitle(selectedDate)}
          </h2>
          <input
            type="date"
            aria-label="Daily summary date"
            value={selectedDate}
            max={todayIso}
            onChange={(e) => onSelectDate(e.target.value)}
            onClick={(e) => {
              const input = e.currentTarget as HTMLInputElement & {
                showPicker?: () => void;
              };
              if (typeof input.showPicker === 'function') {
                try {
                  input.showPicker();
                } catch {
                  // Some browsers require a direct user activation; the
                  // transparent overlay still opens the picker on tap.
                }
              }
            }}
            className="absolute inset-0 h-full w-full cursor-pointer opacity-0"
          />
        </div>
        <button
          type="button"
          aria-label="Next day"
          disabled={isToday}
          onClick={() => shiftDate(1)}
          className="btn-ghost border border-[var(--card-border)] text-sm px-2.5 py-1.5 min-h-[44px] shrink-0 disabled:opacity-40"
        >
          ›
        </button>
        {!isToday && (
          <button
            type="button"
            onClick={() => onSelectDate(todayIso)}
            className="shrink-0 rounded-full bg-potato-500 px-3 py-1.5 text-xs font-semibold text-white min-h-[44px] hover:bg-potato-600"
          >
            Today
          </button>
        )}
      </div>

      <div className="grid grid-cols-1 lg:grid-cols-12 gap-4">
        <div className="lg:col-span-7 space-y-4">
          {dailyState.status === 'loading' ? (
            <section className="card p-4 sm:p-5" aria-label="Today summary">
              <div aria-busy="true">
                <p role="status" className="text-sm text-[var(--muted)] mb-3">
                  Loading {isToday ? "today's" : formatDayTitle(selectedDate)} summary…
                </p>
                <SkeletonBars rows={3} rowClass="h-20" />
              </div>
            </section>
          ) : dailyState.status === 'error' ? (
            <section className="card p-4 sm:p-5" aria-label="Today summary">
              <div role="alert" className="text-sm text-red-500 space-y-2">
                <p>
                  Daily summary unavailable
                  {dailyState.message ? `: ${dailyState.message}` : ''}. Session data below is
                  unaffected.
                </p>
                <button
                  type="button"
                  onClick={onRetryDaily}
                  className="btn-secondary text-xs px-3 py-1.5"
                >
                  Retry daily summary
                </button>
              </div>
            </section>
          ) : (
            <section className="card p-4 sm:p-5 space-y-4" aria-label="Today summary">
              {latestDay && <QualityGateBanner day={latestDay} />}

              <div>
                <p className="text-[10px] uppercase tracking-wider text-[var(--muted)] text-center mb-2">
                  vs your typical (30-day median)
                </p>
                <div className="grid grid-cols-3 gap-3" aria-label="Vs your typical">
                  <ScoreRing
                    label="Sleep"
                    pct={ringPct(latestDay?.sleep_tst_min, sleepMedian)}
                    color="#6366f1"
                    detail={
                      sleepMedian != null
                        ? `Typ. ${formatMinutes(sleepMedian)}`
                        : 'Not enough history'
                    }
                  />
                  <ScoreRing
                    label="Move"
                    pct={ringPct(latestDay?.steps_delta, stepsMedian)}
                    color="#d97706"
                    detail={
                      stepsMedian != null
                        ? `Typ. ${Math.round(stepsMedian).toLocaleString()}`
                        : 'Not enough history'
                    }
                  />
                  <ScoreRing
                    label="Recovery"
                    pct={recoveryPct}
                    color="#059669"
                    detail={
                      pooledHrv != null && pooledMedian != null
                        ? `Typ. ${Math.round(pooledMedian)} ms`
                        : restingMedian != null
                          ? `Typ. ${Math.round(restingMedian)} bpm`
                          : 'Not enough history'
                    }
                  />
                </div>
              </div>

              {latestDay && latestDay.date !== selectedDate && (
                <p className="text-[11px] text-[var(--muted)]">
                  Showing {formatDayTitle(latestDay.date)} — latest summary on or before{' '}
                  {formatDayTitle(selectedDate)}.
                </p>
              )}

              <div className="space-y-4">
                <div className="space-y-2.5">
                  <span className="block text-xs text-[var(--muted)]">Sleep last night</span>
                  <div className="flex flex-wrap items-baseline gap-2">
                    <span className="font-semibold text-2xl text-[var(--foreground)] tabular-nums">
                      {sleepValue}
                    </span>
                    {latestDay && chip && (
                      <span
                        className={`align-middle text-[11px] font-medium px-1.5 py-0.5 rounded-full border ${
                          chip.label === 'scored night'
                            ? 'border-indigo-400/50 text-indigo-700 dark:text-indigo-300'
                            : chip.label === 'invalid night'
                              ? 'border-red-400/50 text-red-600 dark:text-red-400'
                              : 'border-amber-500/50 text-amber-700 dark:text-amber-300'
                        }`}
                      >
                        {chip.label}
                      </span>
                    )}
                    {lightConfirmedSleep !== null && (
                      <span
                        className={`align-middle text-[11px] font-medium px-1.5 py-0.5 rounded-full border ${
                          lightConfirmedSleep
                            ? 'border-emerald-500/40 text-emerald-700 dark:text-emerald-300'
                            : 'border-amber-500/40 text-amber-700 dark:text-amber-300'
                        }`}
                      >
                        {lightConfirmedSleep ? 'Light-confirmed' : 'Ambient lit'}
                      </span>
                    )}
                  </div>
                  {sleepDelta ? (
                    <p className="text-[11px] text-[var(--muted)]">
                      Typical {formatMinutes(sleepMedian!)} · {sleepDelta.vsUsual}
                    </p>
                  ) : latestDay?.sleep_tst_min != null ? (
                    <p className="text-[11px] text-[var(--muted)]">
                      Typical — not enough history yet
                    </p>
                  ) : null}
                  {chip && <p className="text-[11px] text-[var(--muted)]">{chip.reason}</p>}
                  {latestDay && <SleepTimelineBar day={latestDay} />}
                  {latestDay?.sleep_tst_min != null ? (
                    <dl className="grid grid-cols-3 gap-2 divide-x divide-[var(--card-border)]">
                      {sleepTiles.map((stat) => (
                        <div key={stat.label} className="space-y-0.5 px-2 first:pl-0">
                          <dt className="block text-[10px] uppercase tracking-wide text-[var(--muted)]">
                            {stat.label}
                          </dt>
                          <dd className="block font-semibold text-sm text-[var(--foreground)] tabular-nums">
                            {stat.value}
                          </dd>
                        </div>
                      ))}
                    </dl>
                  ) : latestDay ? null : (
                    <span className="block text-[11px] text-[var(--muted)]">
                      No daily summary yet.
                    </span>
                  )}
                  <p className="text-[11px] text-[var(--muted)]">
                    {sleepBalance != null
                      ? `14-day balance ${sleepBalance >= 0 ? '+' : '-'}${formatMinutes(
                          Math.abs(sleepBalance),
                        )} vs usual (${validNights.length} valid nights)`
                      : 'Not enough valid nights yet'}
                  </p>
                </div>

                <div className="border-t border-[var(--card-border)] pt-4 space-y-2.5">
                  <span className="block text-xs text-[var(--muted)]">Activity</span>
                  <span className="block font-semibold text-2xl text-[var(--foreground)] tabular-nums">
                    {latestDay?.steps_delta != null
                      ? formatSteps(latestDay.steps_delta)
                      : 'Not recorded'}
                  </span>
                  {stepsDelta && stepsMedian != null ? (
                    <p className="text-[11px] text-[var(--muted)]">
                      Typical {Math.round(stepsMedian).toLocaleString()} steps ·{' '}
                      {stepsDelta.vsUsual}
                    </p>
                  ) : null}
                  {stepsProgress != null && (
                    <div
                      role="progressbar"
                      aria-valuemin={0}
                      aria-valuemax={100}
                      aria-valuenow={Math.round(stepsProgress)}
                      aria-label="Steps vs your typical"
                      className="h-2 rounded-full bg-black/10 dark:bg-white/10 overflow-hidden"
                    >
                      <div
                        className="h-full bg-amber-500"
                        style={{ width: `${stepsProgress}%` }}
                      />
                    </div>
                  )}
                  <IntensityStack day={latestDay} />
                  <div className="grid grid-cols-1 gap-2">
                    <MetricTile label="Active" value={`Active ${activityValue}`} />
                  </div>
                  {(cadence != null || longestBout != null) && (
                    <p className="text-[11px] text-[var(--muted)]">
                      {cadence != null && `Cadence ${Math.round(cadence)} spm`}
                      {cadence != null && longestBout != null && ' · '}
                      {longestBout != null && `Longest bout ${formatMinutes(longestBout)}`}
                    </p>
                  )}
                </div>

                <div className="border-t border-[var(--card-border)] pt-4 space-y-2.5">
                  <span className="block text-xs text-[var(--muted)]">Recovery</span>
                  <span className="block font-semibold text-2xl text-[var(--foreground)] tabular-nums">
                    {restingValue}
                  </span>
                  <p className="text-[11px] text-[var(--muted)]">
                    {latestDay?.resting_hr_bpm != null && restingQuartiles
                      ? `Usual ${Math.round(restingQuartiles.q1)}–${Math.round(
                          restingQuartiles.q3,
                        )} bpm`
                      : latestDay?.resting_hr_bpm != null
                        ? 'No usual range yet'
                        : ''}
                    {latestDay?.resting_hr_n != null &&
                      latestDay.resting_hr_n > 0 &&
                      ` · Resting HR from ${latestDay.resting_hr_n} burst${
                        latestDay.resting_hr_n === 1 ? '' : 's'
                      }`}
                  </p>
                  <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
                    <MetricTile
                      label="HRV (pooled)"
                      value={`HRV (pooled) ${hrvValue}`}
                      sub="Pooled across the day/night window"
                    />
                    <MetricTile
                      label="Nightly HRV"
                      value={
                        nightlyHrv != null
                          ? `Nightly HRV ${nightlyHrv.toFixed(1)} ms`
                          : pooledHrv != null
                            ? 'Nightly HRV not recorded'
                            : 'Nightly HRV —'
                      }
                      sub="Single-night reading"
                    />
                  </div>
                  {showHrvNoReading && (
                    <p className="text-[11px] text-[var(--muted)]">No reliable reading</p>
                  )}
                  <Sparkline
                    label="Resting HR"
                    days={allDays}
                    get={(d) => d.resting_hr_bpm}
                    color="#059669"
                  />
                  <Sparkline
                    label="HRV (pooled)"
                    days={allDays}
                    get={(d) => d.hrv_rmssd_ms}
                    color="#6366f1"
                  />
                </div>
              </div>

              {latestDay && (
                <div
                  className="space-y-2 border-t border-[var(--card-border)] pt-4"
                  aria-label="Ambient and sensor summary"
                >
                  <div className="grid grid-cols-2 sm:grid-cols-3 gap-2">
                    <MetricTile
                      label="Solo HR"
                      value={
                        soloHrMedian != null
                          ? `${formatCompactNumber(soloHrMedian)} bpm`
                          : 'Not recorded'
                      }
                      sub={
                        soloHrMae != null
                          ? `±${formatCompactNumber(soloHrMae)} bpm vs PPG`
                          : undefined
                      }
                    />
                    <MetricTile
                      label="Daylight"
                      value={daylightMin != null ? formatMinutes(daylightMin) : 'Not recorded'}
                    />
                    <MetricTile
                      label="Floors / Elevation"
                      value={formatFloorsElevation(floorsEst, elevationGainM)}
                    />
                  </div>
                  {tagEntries.length > 0 && (
                    <div
                      className="flex flex-wrap items-center gap-1.5 text-[11px]"
                      aria-label="Lifestyle tags"
                    >
                      <span className="text-[var(--muted)]">Tags:</span>
                      {tagEntries.map(([label, tag]) => (
                        <span
                          key={label}
                          className="px-2 py-0.5 rounded-full border border-[var(--card-border)] bg-black/5 dark:bg-white/5 text-[var(--foreground)] font-medium"
                        >
                          {label} ×{tag.count}
                        </span>
                      ))}
                    </div>
                  )}
                </div>
              )}

              {latestDay &&
                (latestDay.coverage_pct != null ||
                  latestDay.quality_tier ||
                  latestDay.worn_min != null) && (
                  <p className="text-[11px] text-[var(--muted)]">
                    {[
                      latestDay.coverage_pct != null
                        ? `Coverage ${Math.round(latestDay.coverage_pct)}%`
                        : null,
                      latestDay.quality_tier ? `Quality ${latestDay.quality_tier}` : null,
                      latestDay.worn_min != null
                        ? `Worn ${formatMinutes(latestDay.worn_min)}`
                        : null,
                    ]
                      .filter(Boolean)
                      .join(' · ')}
                  </p>
                )}

              {!latestDay && (
                <p className="text-xs text-[var(--muted)]">
                  No daily summary for {formatDayTitle(selectedDate)} yet — summaries appear after
                  the watch syncs and nightly analysis runs.
                </p>
              )}
            </section>
          )}
        </div>

        <div className="lg:col-span-5 space-y-4">
          {dailyState.status === 'ready' && latestDay && (
            <section className="card p-4 space-y-3" aria-label="Hourly timeline">
              <HourlyChart
                day={latestDay}
                accelState={seriesState}
                hrState={hrSeriesState}
                stream={hourlyStream}
                onStreamChange={onHourlyStreamChange}
                onRetry={onRetrySeries}
              />
            </section>
          )}

          {dailyState.status === 'ready' && (
            <section className="card p-4 space-y-3" aria-label="Last 7 days">
              <WeekStrip
                days={allDays}
                selectedDate={selectedDate}
                onSelectDate={onSelectDate}
              />
            </section>
          )}

          <TrendsSection
            trendState={trendState}
            metric={metric}
            range={range}
            onMetricChange={onMetricChange}
            onRangeChange={onRangeChange}
          />
        </div>
      </div>
    </div>
  );
}
