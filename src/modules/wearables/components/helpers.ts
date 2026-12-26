'use client';

import { Component, createElement, useEffect, useState, type ReactNode } from 'react';
import { formatMinutes, medianOf, pad2 } from '@/modules/wearables/lib/format';
import type {
  WearableAudioClip,
  WearableCommand,
  WearableDailyRollup,
  WearableSeriesPoint,
  WearableSession,
  WearableSessionAnalysis,
  WearableTrendMetric,
  WearableTrendPoint,
  WearablesOverview,
} from '@/modules/wearables/lib/types';

// Re-export the pure lib formatters/statistics so tabs can import everything
// from this module.
export {
  agoSuffix,
  deltaVsMedian,
  formatDayTitle,
  formatMinutes,
  formatSteps,
  inSuffix,
  medianOf,
  pad2,
  quartilesOf,
  sleepChipInfo,
  sleepChipLabel,
} from '@/modules/wearables/lib/format';
export type { DeltaVsMedian, SleepChipInfo } from '@/modules/wearables/lib/format';

export const HAPTIC_PATTERNS = [
  { id: 'ack_short', label: 'Ack Pulse' },
  { id: 'attention', label: 'Attention' },
  { id: 'confirm_prompt', label: 'Confirm' },
  { id: 'urgent', label: 'Urgent' },
] as const;

export type AnalysisState =
  | { status: 'idle' }
  | { status: 'loading'; sessionId: string }
  // POST /analyze returned 202: a background compute is running. The stub is
  // never stored as data; `previousData` (same session only) stays visible.
  | { status: 'pending'; sessionId: string; previousData: WearableSessionAnalysis | null }
  | { status: 'ready'; sessionId: string; data: WearableSessionAnalysis }
  | { status: 'error'; sessionId: string; message: string };

/** Poll GET /analysis after a 202 stub: ~2s cadence, bounded to ~60s. */
export const ANALYSIS_POLL_INTERVAL_MS = 2_000;
export const ANALYSIS_POLL_MAX_ATTEMPTS = 30;

export function abortError(): Error {
  const err = new Error('Aborted');
  err.name = 'AbortError';
  return err;
}

export function sleepWithAbort(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal.aborted) {
      reject(abortError());
      return;
    }
    const onAbort = () => {
      clearTimeout(timer);
      reject(abortError());
    };
    const timer = setTimeout(() => {
      signal.removeEventListener('abort', onAbort);
      resolve();
    }, ms);
    signal.addEventListener('abort', onAbort, { once: true });
  });
}

/**
 * Local error boundary for the uPlot chart section (the app has no shared
 * boundary pattern): a chart render failure degrades to a message instead
 * of crashing the whole shell. Keyed by session in the shell so switching
 * sessions resets it.
 */
export class ChartErrorBoundary extends Component<{ children: ReactNode }, { hasError: boolean }> {
  state = { hasError: false };

  static getDerivedStateFromError(): { hasError: boolean } {
    return { hasError: true };
  }

  componentDidCatch(): void {
    // Fallback UI below is the handling; keep console quiet in prod paths.
  }

  render(): ReactNode {
    if (this.state.hasError) {
      return createElement(
        'div',
        {
          role: 'alert',
          className:
            'rounded-lg border border-dashed border-[var(--card-border)] py-8 text-center text-xs text-[var(--muted)]',
        },
        'Chart unavailable for this session.',
      );
    }
    return this.props.children;
  }
}

export interface DailyState {
  status: 'loading' | 'ready' | 'error';
  days: WearableDailyRollup[];
  message: string | null;
}

export interface SeriesState {
  status: 'loading' | 'ready' | 'error' | 'unavailable';
  points: WearableSeriesPoint[];
  message: string | null;
}

export type WearablesTabId = 'today' | 'sessions' | 'notes' | 'watch';

export type FreshnessKind = 'fresh' | 'stale' | 'very-stale' | 'unknown';

export function errorMessage(err: unknown, fallback: string): string {
  return err instanceof Error ? err.message : fallback;
}

export function isAbortError(err: unknown): boolean {
  return err instanceof Error && err.name === 'AbortError';
}

// 0 disables periodic sync, so show it as a mode rather than "0m".
export function formatSyncInterval(minutes: number): string {
  return minutes === 0 ? 'Manual' : `${minutes}m`;
}

export function commandParamLabel(command: WearableCommand): string {
  const params = command.parameters ?? {};
  if (typeof params.text === 'string' && params.text) return params.text;
  if (typeof params.pattern_id === 'string' && params.pattern_id) return params.pattern_id;
  if (typeof params.sync_interval_min === 'number') {
    const sync = `Sync ${formatSyncInterval(params.sync_interval_min)}`;
    return typeof params.ppg_burst_interval_min === 'number'
      ? `${sync} · PPG ${params.ppg_burst_interval_min}m`
      : sync;
  }
  if (params.data !== undefined) return JSON.stringify(params.data);
  return JSON.stringify(params);
}

export function commandStatus(command: WearableCommand, nowMs: number): string {
  const expiresAt = Date.parse(command.expires_at);
  if (
    command.status === 'pending' &&
    Number.isFinite(expiresAt) &&
    expiresAt <= nowMs
  ) {
    return 'expired';
  }
  return command.status;
}

export function isLivePending(command: WearableCommand, nowMs: number): boolean {
  if (command.status !== 'pending') return false;
  const expiresAt = Date.parse(command.expires_at);
  return !Number.isFinite(expiresAt) || expiresAt > nowMs;
}

export function parseInstantMs(value: string | null | undefined): number | null {
  if (!value) return null;
  const parsed = Date.parse(value);
  return Number.isFinite(parsed) ? parsed : null;
}

export function todayLocalISO(date: Date = new Date()): string {
  return `${date.getFullYear()}-${pad2(date.getMonth() + 1)}-${pad2(date.getDate())}`;
}

export function isValidISODate(value: string): boolean {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value);
  if (!match) return false;
  const year = Number(match[1]);
  const month = Number(match[2]);
  const day = Number(match[3]);
  const probe = new Date(Date.UTC(year, month - 1, day));
  return (
    probe.getUTCFullYear() === year &&
    probe.getUTCMonth() === month - 1 &&
    probe.getUTCDate() === day
  );
}

export function addDaysISO(isoDate: string, deltaDays: number): string {
  const [year, month, day] = isoDate.split('-').map(Number);
  const shifted = new Date(Date.UTC(year, month - 1, day + deltaDays));
  return `${shifted.getUTCFullYear()}-${pad2(shifted.getUTCMonth() + 1)}-${pad2(shifted.getUTCDate())}`;
}

/** Parse a "UTC+05:30" / "UTC-04:00" tz_name into signed offset minutes. */
export function offsetMinutesFromTzName(tzName: string | null | undefined): number | null {
  if (!tzName) return null;
  const match = /UTC([+-])(\d{2}):(\d{2})/.exec(tzName);
  if (!match) return null;
  const sign = match[1] === '-' ? -1 : 1;
  return sign * (Number(match[2]) * 60 + Number(match[3]));
}

export function offsetSuffix(offsetMinutes: number): string {
  const sign = offsetMinutes < 0 ? '-' : '+';
  const abs = Math.abs(offsetMinutes);
  return `${sign}${pad2(Math.floor(abs / 60))}:${pad2(abs % 60)}`;
}

export function browserOffsetMinutesForDate(isoDate: string): number {
  const [year, month, day] = isoDate.split('-').map(Number);
  const probe = new Date(Date.UTC(year, month - 1, day, 12));
  return -probe.getTimezoneOffset();
}

/**
 * Parse a server local ISO string ("2026-12-09T23:12:00+05:30") into
 * wall-clock milliseconds-as-if-UTC, so hour cells of a local date can be
 * compared in the same frame without timezone conversion.
 */
export function parseWallMs(localIso: string | null | undefined): number | null {
  if (!localIso) return null;
  const match = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})(?::(\d{2}))?/.exec(localIso); // pii-scan: allow-private-ip
  if (!match) return null;
  return Date.UTC(
    Number(match[1]),
    Number(match[2]) - 1,
    Number(match[3]),
    Number(match[4]),
    Number(match[5]),
    Number(match[6] ?? 0),
  );
}

export function wallDayStartMs(isoDate: string): number {
  const [year, month, day] = isoDate.split('-').map(Number);
  return Date.UTC(year, month - 1, day);
}

/**
 * Local 30s tick. Owned by the small components that render relative times
 * (freshness banner, command rows) so the shell — and anything being typed
 * into it — does not re-render every 30s.
 */
export function useNowMs(intervalMs = 30_000): number {
  const [nowMs, setNowMs] = useState(() => Date.now());
  useEffect(() => {
    const timer = setInterval(() => setNowMs(Date.now()), intervalMs);
    return () => clearInterval(timer);
  }, [intervalMs]);
  return nowMs;
}

export function defaultDeviceId(overview: WearablesOverview): string {
  if (overview.devices.length === 0) return '';
  const wearDev =
    overview.devices.find((d) => (d.name ?? '').includes('wear')) ?? overview.devices[0];
  return wearDev.id;
}

export function SkeletonBars({ rows = 3, rowClass = 'h-10' }: { rows?: number; rowClass?: string }) {
  return createElement(
    'div',
    { 'aria-hidden': 'true', className: 'space-y-2' },
    Array.from({ length: rows }).map((_, i) =>
      createElement('div', {
        key: i,
        className: `${rowClass} rounded-lg bg-black/5 dark:bg-white/5 animate-pulse`,
      }),
    ),
  );
}

export function formatCompactNumber(value: number, decimals = 1): string {
  return String(Number(value.toFixed(decimals)));
}

export function finiteNumber(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

export function formatFloorsElevation(
  floors: number | null | undefined,
  gainM: number | null | undefined,
): string {
  const f = finiteNumber(floors);
  const g = finiteNumber(gainM);
  if (f != null && g != null) {
    return `${Math.round(f)} floors · +${formatCompactNumber(g)}m`;
  }
  if (f != null) return `${Math.round(f)} floors`;
  if (g != null) return `+${formatCompactNumber(g)}m`;
  return 'Not recorded';
}

export interface VoiceNoteChain {
  key: string;
  parts: WearableAudioClip[];
  latestMs: number;
  totalDurationMs: number;
  totalBytes: number;
  status: string | null;
  transcriptText: string;
  transcriptError: string | null;
  noteId: string | null;
}

export function clipInstantMs(clip: WearableAudioClip): number {
  if (clip.captured_utc_ms != null && Number.isFinite(clip.captured_utc_ms)) {
    return clip.captured_utc_ms;
  }
  const parsed = Date.parse(clip.created_at);
  return Number.isFinite(parsed) ? parsed : 0;
}

export function resolveChainStatus(parts: WearableAudioClip[]): string | null {
  const statuses = parts
    .map((p) => p.transcript_status)
    .filter((s): s is string => typeof s === 'string' && s.length > 0);
  if (statuses.length === 0) return null;
  if (statuses.includes('processing')) return 'processing';
  if (statuses.includes('pending')) return 'pending';
  if (statuses.includes('failed')) return 'failed';
  if (statuses.includes('done')) return 'done';
  return statuses[0];
}

export function groupVoiceNoteChains(clips: WearableAudioClip[]): VoiceNoteChain[] {
  const byKey = new Map<string, WearableAudioClip[]>();
  for (const clip of clips) {
    const key = clip.chain_id || clip.id;
    const bucket = byKey.get(key);
    if (bucket) bucket.push(clip);
    else byKey.set(key, [clip]);
  }
  const chains: VoiceNoteChain[] = [];
  for (const [key, rawParts] of byKey.entries()) {
    const parts = [...rawParts].sort((a, b) => {
      const partDiff = (a.part_index ?? 0) - (b.part_index ?? 0);
      if (partDiff !== 0) return partDiff;
      return clipInstantMs(a) - clipInstantMs(b);
    });
    const latestMs = Math.max(...parts.map(clipInstantMs));
    const totalDurationMs = parts.reduce((sum, p) => sum + p.duration_ms, 0);
    const totalBytes = parts.reduce((sum, p) => sum + p.byte_size, 0);
    const transcriptText = parts
      .map((p) => (p.transcript_text ?? '').trim())
      .filter(Boolean)
      .join(' ');
    const transcriptError =
      parts.map((p) => p.transcript_error?.trim()).find((e): e is string => Boolean(e)) ?? null;
    const noteId = parts.map((p) => p.note_id).find((id): id is string => Boolean(id)) ?? null;
    chains.push({
      key,
      parts,
      latestMs,
      totalDurationMs,
      totalBytes,
      status: resolveChainStatus(parts),
      transcriptText,
      transcriptError,
      noteId,
    });
  }
  chains.sort((a, b) => b.latestMs - a.latestMs);
  return chains;
}

export function transcriptStatusPillClass(status: string): string {
  switch (status) {
    case 'done':
      return 'border-emerald-500/40 text-emerald-700 dark:text-emerald-300 bg-emerald-500/10';
    case 'failed':
      return 'border-red-400/50 text-red-600 dark:text-red-400 bg-red-500/10';
    case 'processing':
      return 'border-sky-500/40 text-sky-700 dark:text-sky-300 bg-sky-500/10';
    default:
      return 'border-amber-500/40 text-amber-700 dark:text-amber-300 bg-amber-500/10';
  }
}

export function MetricTile({ label, value, sub }: { label: string; value: string; sub?: string }) {
  return createElement(
    'div',
    { className: 'rounded-lg bg-black/5 dark:bg-white/5 border border-[var(--card-border)] p-2.5 space-y-0.5' },
    createElement(
      'span',
      { className: 'block text-[10px] uppercase tracking-wide text-[var(--muted)]' },
      label,
    ),
    createElement(
      'span',
      { className: 'block font-semibold text-sm text-[var(--foreground)]' },
      value,
    ),
    sub
      ? createElement(
          'span',
          { className: 'block text-[11px] text-[var(--muted)]' },
          sub,
        )
      : null,
  );
}

export function ringPct(value: number | null | undefined, baseline: number | null, invert = false): number | null {
  if (value == null || baseline == null || baseline === 0 || !Number.isFinite(value)) return null;
  return invert ? (baseline / value) * 100 : (value / baseline) * 100;
}

/** Baseline median from the widened 30d fetch, excluding the selected day. */
export function personalMedian(
  days: WearableDailyRollup[],
  selectedDate: string,
  get: (d: WearableDailyRollup) => number | null | undefined,
): number | null {
  const others = days.filter((d) => d.date !== selectedDate).map(get);
  const present = others.filter((v): v is number => v != null && Number.isFinite(v));
  if (present.length < 3) return null;
  return medianOf(present);
}

export type HourlyStream = 'acc_mag' | 'hr_bpm';

// Fixed display scales (not day-max self-normalised): accel values are
// bucket means in m/s², HR bucket means in bpm. Caps are stated in the legend.
export const HOURLY_CAPS: Record<HourlyStream, { cap: number; legend: string; unit: string }> = {
  acc_mag: { cap: 20, legend: 'Movement (hourly mean accel, scale capped at 20 m/s²)', unit: 'm/s²' },
  hr_bpm: { cap: 180, legend: 'Heart rate (hourly mean HR, scale capped at 180 bpm)', unit: 'bpm' },
};

export const INTENSITY_COLORS = ['#78716c', '#68a868', '#d97706', '#dc2626'] as const;

export type TrendRange = '7D' | '30D' | '12W';
export const TREND_RANGES: Array<{ id: TrendRange; label: string; weeks: number; days: number }> = [
  { id: '7D', label: '7D', weeks: 1, days: 7 },
  { id: '30D', label: '30D', weeks: 5, days: 30 },
  { id: '12W', label: '12W', weeks: 12, days: 84 },
];
export const TREND_METRICS: Array<{
  id: WearableTrendMetric;
  label: string;
  format: (v: number) => string;
}> = [
  { id: 'sleep_tst_min', label: 'Sleep', format: formatMinutes },
  { id: 'steps_delta', label: 'Steps', format: (v) => `${Math.round(v).toLocaleString()} steps` },
  { id: 'resting_hr_bpm', label: 'Resting HR', format: (v) => `${Math.round(v)} bpm` },
  { id: 'hrv_rmssd_ms', label: 'HRV', format: (v) => `${v.toFixed(1)} ms` },
  { id: 'activity_min', label: 'Activity', format: formatMinutes },
];

export interface TrendState {
  status: 'loading' | 'ready' | 'error';
  points: WearableTrendPoint[];
}

export function humanizeProfile(profile: string): string {
  const map: Record<string, string> = {
    multimodal_exp: 'Multimodal',
    gps_imu: 'GPS + IMU',
    eco_continuous: 'Eco continuous',
    imu_50hz: 'IMU 50 Hz',
    imu_hr: 'IMU + HR',
    ppg_exp_65572: 'PPG experimental',
  };
  if (map[profile]) return map[profile];
  return profile.replace(/_/g, ' ').replace(/\b\w/g, (c) => c.toUpperCase());
}

export function sessionDurationLabel(sess: WearableSession): string | null {
  const start = Date.parse(sess.started_at);
  const end = sess.ended_at ? Date.parse(sess.ended_at) : NaN;
  if (!Number.isFinite(start) || !Number.isFinite(end) || end <= start) return null;
  return formatMinutes((end - start) / 60_000);
}

const SHORT_MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

/** Compact local timestamp, e.g. "23 Dec · 20:50" (no seconds); "—" when missing/invalid. */
export function formatShortTimestamp(isoOrMs: string | number | null | undefined): string {
  if (isoOrMs == null) return '—';
  const ms = typeof isoOrMs === 'number' ? isoOrMs : Date.parse(isoOrMs);
  if (!Number.isFinite(ms)) return '—';
  const date = new Date(ms);
  if (!Number.isFinite(date.getTime())) return '—';
  return `${date.getDate()} ${SHORT_MONTHS[date.getMonth()]} · ${pad2(date.getHours())}:${pad2(date.getMinutes())}`;
}
