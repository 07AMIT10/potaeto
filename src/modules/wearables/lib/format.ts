/**
 * Pure formatting/statistics helpers for the wearables dashboard.
 * Kept free of React/DOM so they can be unit-tested directly.
 */
import type { WearableDailyRollup } from './types';

export function pad2(n: number): string {
  return String(n).padStart(2, '0');
}

/** Minutes -> "45m" / "7h 05m" (zero-padded minutes). Callers handle null. */
export function formatMinutes(totalMinutes: number): string {
  const rounded = Math.round(totalMinutes);
  const hours = Math.floor(rounded / 60);
  const minutes = rounded % 60;
  if (hours <= 0) return `${minutes}m`;
  return `${hours}h ${pad2(minutes)}m`;
}

export function formatDayTitle(isoDate: string): string {
  const [year, month, day] = isoDate.split('-').map(Number);
  return new Date(year, month - 1, day).toLocaleDateString(undefined, {
    weekday: 'short',
    month: 'short',
    day: 'numeric',
  });
}

/** "just now" | "12m ago" | "3h ago" | "2d ago" for a past instant. */
export function agoSuffix(instantMs: number, nowMs: number): string {
  const diffMs = Math.max(0, nowMs - instantMs);
  const minutes = Math.floor(diffMs / 60_000);
  if (minutes < 1) return 'just now';
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours}h ago`;
  return `${Math.floor(hours / 24)}d ago`;
}

/** "in <1m" | "in 5m" | "in 2h" | "in 1d" for a future instant. */
export function inSuffix(instantMs: number, nowMs: number): string {
  const diffMs = Math.max(0, instantMs - nowMs);
  const minutes = Math.round(diffMs / 60_000);
  if (minutes < 1) return 'in <1m';
  if (minutes < 60) return `in ${minutes}m`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `in ${hours}h`;
  return `in ${Math.floor(hours / 24)}d`;
}

export function formatSteps(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return 'Not recorded';
  return `${Math.round(value).toLocaleString()} steps`;
}

export type SleepChipInfo = { label: string; reason: string };

export function sleepChipInfo(day: Pick<
  WearableDailyRollup,
  'sleep_tst_min' | 'sleep_validity' | 'quality_tier' | 'coverage_pct'
>): SleepChipInfo {
  const validity = (day.sleep_validity ?? 'none').toLowerCase();
  const lowQuality =
    day.quality_tier === 'low' || (day.coverage_pct != null && day.coverage_pct < 70);
  if (day.sleep_tst_min == null) {
    if (validity === 'invalid')
      return { label: 'invalid night', reason: 'Invalid night — excluded from your typical sleep.' };
    if (validity === 'partial')
      return { label: 'estimated', reason: 'Partial night — sleep is estimated, not fully scored.' };
    return { label: 'no sleep scored', reason: 'No scored sleep window for this night.' };
  }
  if (validity === 'partial' || validity === 'invalid' || lowQuality)
    return { label: 'estimated', reason: 'Partial or low-quality night — sleep is estimated.' };
  return { label: 'scored night', reason: 'Scored from overnight data.' };
}

export function sleepChipLabel(
  day: Pick<WearableDailyRollup, 'sleep_tst_min' | 'sleep_validity' | 'quality_tier' | 'coverage_pct'>,
): string {
  return sleepChipInfo(day).label;
}

/** Median of finite values, or null when empty. */
export function medianOf(values: Array<number | null | undefined>): number | null {
  const present = values.filter((v): v is number => v != null && Number.isFinite(v));
  if (present.length === 0) return null;
  const sorted = [...present].sort((a, b) => a - b);
  const mid = Math.floor(sorted.length / 2);
  return sorted.length % 2 === 1 ? sorted[mid] : (sorted[mid - 1] + sorted[mid]) / 2;
}

/** q1/q3 (median-of-halves) for a usual-range band. */
export function quartilesOf(values: Array<number | null | undefined>): { q1: number; q3: number } | null {
  const present = values
    .filter((v): v is number => v != null && Number.isFinite(v))
    .sort((a, b) => a - b);
  if (present.length < 2) return null;
  const mid = Math.floor(present.length / 2);
  const lower = present.slice(0, mid);
  const upper = present.slice(present.length % 2 === 1 ? mid + 1 : mid);
  const q1 = medianOf(lower);
  const q3 = medianOf(upper);
  if (q1 == null || q3 == null) return null;
  return { q1, q3 };
}

export interface DeltaVsMedian {
  median: number;
  diff: number;
  pct: number | null;
  /** e.g. "+8% vs usual" / "-5m vs usual" / "at your typical". */
  vsUsual: string;
  /** Signed amount formatted with the caller's formatter. */
  diffLabel: string;
}

/**
 * Compare a value against a personal median. `formatAmount` renders the
 * absolute difference (e.g. formatMinutes for sleep); percent is used when
 * the caller passes `preferPct: true` and the median is non-zero.
 */
export function deltaVsMedian(
  value: number | null | undefined,
  median: number | null | undefined,
  formatAmount: (amount: number) => string = (n) => `${Math.round(n)}`,
  opts: { preferPct?: boolean } = {},
): DeltaVsMedian | null {
  if (value == null || median == null || !Number.isFinite(value) || !Number.isFinite(median)) return null;
  const diff = value - median;
  const pct = median !== 0 ? (diff / Math.abs(median)) * 100 : null;
  const sign = diff > 0 ? '+' : diff < 0 ? '-' : '';
  const absLabel = formatAmount(Math.abs(diff));
  let vsUsual: string;
  if (Math.abs(diff) < 0.5) vsUsual = 'at your typical';
  else if (opts.preferPct && pct != null) vsUsual = `${sign}${Math.abs(Math.round(pct))}% vs usual`;
  else vsUsual = `${sign}${absLabel} vs usual`;
  return {
    median,
    diff,
    pct,
    vsUsual,
    diffLabel: Math.abs(diff) < 0.5 ? 'at your typical' : `${sign}${absLabel}`,
  };
}
