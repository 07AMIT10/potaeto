'use client';

import { useId, useMemo, type Ref } from 'react';
import { distance, localDate } from '@/modules/movement/lib/format';
import type { MovementSession, MovementTrendWeek } from '@/modules/movement/lib/types';
import { dayLabel } from './SessionCard';

export interface WeekStripProps {
  weeks: MovementTrendWeek[];
  loading?: boolean;
  /** Loaded sessions provide a cheap client-side distance total for each week. */
  sessions?: MovementSession[];
  selectedWeek?: string | null;
  onSelectWeek?: (startDate: string | null) => void;
  sectionRef?: Ref<HTMLElement>;
  barListRef?: Ref<HTMLUListElement>;
}

const SLOTS = 12;

function mondayStart(date: string): string | null {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(date)) return null;
  const parsed = new Date(`${date}T00:00:00Z`);
  if (!Number.isFinite(parsed.getTime())) return null;
  const daysSinceMonday = (parsed.getUTCDay() + 6) % 7;
  parsed.setUTCDate(parsed.getUTCDate() - daysSinceMonday);
  return parsed.toISOString().slice(0, 10);
}

function movingMinutes(seconds: number): number {
  return Math.round(seconds / 60);
}

/**
 * A twelve-week consistency strip. Bars are native buttons: selecting one
 * filters the archive to that local Monday–Sunday window, and selecting it
 * again clears the week filter.
 */
export function WeekStrip({
  weeks,
  loading = false,
  sessions = [],
  selectedWeek = null,
  onSelectWeek,
  sectionRef,
  barListRef,
}: WeekStripProps) {
  const headingId = useId();
  const loadedDistance = useMemo(() => {
    const totals = new Map<string, number>();
    for (const session of sessions) {
      const date = localDate(session.startedAt, session.tzOffsetMin);
      const start = mondayStart(date);
      if (!start || !Number.isFinite(session.distanceM) || session.distanceM < 0) continue;
      totals.set(start, (totals.get(start) ?? 0) + session.distanceM);
    }
    return totals;
  }, [sessions]);

  const recent = weeks.slice(-SLOTS);
  const padding = SLOTS - recent.length;
  const longest = Math.max(...recent.map((week) => week.movingS), 1);

  return (
    <section
      ref={sectionRef}
      className="card min-w-0 overflow-hidden p-4 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-4 focus-visible:outline-potato-500"
      aria-labelledby={headingId}
      tabIndex={sectionRef ? -1 : undefined}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 id={headingId} className="text-sm font-semibold text-[var(--foreground)]">
          Last 12 weeks
        </h2>
        {selectedWeek && onSelectWeek && (
          <button
            type="button"
            className="btn-ghost min-h-11 px-3 py-2 text-xs"
            onClick={() => onSelectWeek(null)}
          >
            All weeks
          </button>
        )}
      </div>

      {loading ? (
        <div className="mt-3" aria-busy="true">
          <div className="grid h-16 grid-cols-12 items-end gap-1" aria-hidden>
            {Array.from({ length: SLOTS }, (_, index) => (
              <span
                key={index}
                className="h-1/3 animate-pulse rounded-sm bg-[var(--card-border)] motion-reduce:animate-none"
              />
            ))}
          </div>
          <span className="sr-only">Loading weekly movement…</span>
        </div>
      ) : recent.length === 0 ? (
        <p className="mt-2 text-xs text-[var(--muted)]">No weekly history yet.</p>
      ) : (
        <ul
          ref={barListRef}
          className="mt-3 grid h-16 grid-cols-12 items-end gap-1 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-4 focus-visible:outline-potato-500"
          aria-label="Weekly moving time"
          tabIndex={barListRef ? -1 : undefined}
        >
          {Array.from({ length: padding }, (_, index) => (
            <li key={`pad-${index}`} className="h-full" aria-hidden />
          ))}
          {recent.map((week) => {
            const minutes = movingMinutes(week.movingS);
            const weekDistance = loadedDistance.get(week.startDate) ?? week.distanceM;
            const height = week.movingS > 0 ? Math.max((week.movingS / longest) * 100, 8) : 4;
            const selected = selectedWeek === week.startDate;
            const period = week.startDate ? `Week of ${dayLabel(week.startDate)}` : 'Week';
            const label = `${period}: ${minutes} min moving time, ${distance(weekDistance)}`;
            return (
              <li
                key={week.startDate || `${week.sessions}-${week.movingS}`}
                className="flex h-full items-end"
              >
                <button
                  type="button"
                  className="flex h-full w-full min-w-0 items-end rounded-sm focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-potato-500 disabled:cursor-default"
                  disabled={!onSelectWeek}
                  aria-pressed={selected}
                  title={label}
                  aria-label={label}
                  onClick={() => onSelectWeek?.(selected ? null : week.startDate)}
                >
                  <span
                    aria-hidden="true"
                    className={`w-full rounded-sm transition-colors ${
                      week.movingS > 0 ? 'bg-potato-500' : 'bg-[var(--card-border)]'
                    } ${selected ? 'ring-2 ring-potato-300 ring-offset-2 ring-offset-[var(--card)]' : ''}`}
                    style={{ height: `${height}%` }}
                  />
                </button>
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}
