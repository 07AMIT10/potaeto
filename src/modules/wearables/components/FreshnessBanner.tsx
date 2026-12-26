'use client';

import { memo, useEffect, useState } from 'react';
import { agoSuffix } from '@/modules/wearables/lib/format';

export type FreshnessKind = 'fresh' | 'stale' | 'very-stale' | 'unknown';

export interface FreshnessBannerProps {
  lastSeenValues: Array<string | null>;
  inventoryUpdatedValues: string[];
  dailyComputedAt: string | null | undefined;
  batteryPct?: number | null;
  configStatusLabel?: string | null;
  onRefresh: () => void;
}

function parseInstantMs(value: string | null | undefined): number | null {
  if (!value) return null;
  const parsed = Date.parse(value);
  return Number.isFinite(parsed) ? parsed : null;
}

/** Local 30s tick owned by the banner so the shell does not re-render. */
function useNowMs(intervalMs = 30_000): number {
  const [nowMs, setNowMs] = useState(() => Date.now());
  useEffect(() => {
    const timer = setInterval(() => setNowMs(Date.now()), intervalMs);
    return () => clearInterval(timer);
  }, [intervalMs]);
  return nowMs;
}

export const FreshnessBanner = memo(function FreshnessBanner({
  lastSeenValues,
  inventoryUpdatedValues,
  dailyComputedAt,
  batteryPct,
  configStatusLabel,
  onRefresh,
}: FreshnessBannerProps) {
  const nowMs = useNowMs(30_000);
  const candidates = [
    ...lastSeenValues.map((v) => parseInstantMs(v)),
    ...inventoryUpdatedValues.map((v) => parseInstantMs(v)),
    parseInstantMs(dailyComputedAt),
  ].filter((v): v is number => v !== null);
  const latestMs = candidates.length > 0 ? Math.max(...candidates) : null;

  let kind: FreshnessKind = 'unknown';
  let headline = 'No sync recorded yet.';
  let hint = 'Pair the watch and complete a first sync — freshness will appear here.';
  if (latestMs !== null) {
    const ageMs = Math.max(0, nowMs - latestMs);
    const suffix = agoSuffix(latestMs, nowMs);
    if (ageMs <= 6 * 3_600_000) {
      kind = 'fresh';
      headline = `Synced ${suffix}`;
      hint = '';
    } else if (ageMs <= 24 * 3_600_000) {
      kind = 'stale';
      headline = `Last synced ${suffix} — may be stale`;
      hint =
        'The watch may be off-wrist or out of range. Keep it nearby with Wi-Fi on, or tap SYNC NOW on the watch.';
    } else {
      kind = 'very-stale';
      headline = `Not synced since ${new Date(latestMs).toLocaleDateString()} (${suffix})`;
      hint =
        'The watch may be off, discharged, or out of range. Put it on charge nearby, then sync from the watch app.';
    }
  }

  const dotClass =
    kind === 'fresh'
      ? 'bg-emerald-500'
      : kind === 'stale'
        ? 'bg-amber-500'
        : kind === 'very-stale'
          ? 'bg-red-500'
          : 'bg-[var(--muted)]';

  return (
    <section data-testid="freshness-banner" data-freshness={kind} aria-label="Watch sync freshness">
      <div className="flex items-center justify-between gap-2 rounded-xl border border-[var(--card-border)] bg-[var(--card)] px-3 py-1.5">
        <div className="flex min-w-0 items-center gap-1.5 overflow-hidden">
          <span className={`h-2 w-2 shrink-0 rounded-full ${dotClass}`} aria-hidden="true" />
          <p className="truncate text-xs font-semibold text-[var(--foreground)]">{headline}</p>
          {batteryPct != null && (
            <span className="shrink-0 whitespace-nowrap text-[11px] text-[var(--muted)]">
              · {batteryPct}%
            </span>
          )}
          {configStatusLabel && (
            <span className="hidden truncate text-[11px] text-[var(--muted)] md:inline">
              · {configStatusLabel}
            </span>
          )}
        </div>
        <button
          type="button"
          onClick={onRefresh}
          aria-label="Refresh wearables data"
          className="inline-flex h-[44px] min-w-[44px] shrink-0 items-center justify-center rounded-lg px-2 text-xs font-medium text-[var(--muted)] hover:bg-black/5 hover:text-[var(--foreground)] dark:hover:bg-white/5"
        >
          <span aria-hidden="true" className="mr-1 text-sm leading-none">
            ↻
          </span>
          <span className="hidden sm:inline">Refresh</span>
        </button>
      </div>
      {hint && <p className="mt-1 text-[11px] text-[var(--muted)]">{hint}</p>}
    </section>
  );
});
