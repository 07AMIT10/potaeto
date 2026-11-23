'use client';

import type { MovementTrendWeek } from '@/lib/movement/types';
import { dayLabel } from './SessionCard';

export interface WeekStripProps {
  weeks: MovementTrendWeek[];
  loading?: boolean;
}

const SLOTS = 12;

/**
 * A twelve-week consistency strip: one bar per Monday-anchored week, scaled to
 * the busiest week in the window. Empty weeks are shown as a baseline, never as
 * a number the archive did not record.
 */
export function WeekStrip({ weeks, loading = false }: WeekStripProps) {
  if (loading) {
    return (
      <section className="card min-w-0 p-4" aria-busy="true">
        <h2 className="text-sm font-semibold text-[var(--foreground)]">Last 12 weeks</h2>
        <div className="mt-3 grid h-16 grid-cols-12 items-end gap-1" aria-hidden>
          {Array.from({ length: SLOTS }, (_, index) => (
            <span
              key={index}
              className="h-1/3 animate-pulse rounded-sm bg-[var(--card-border)]"
            />
          ))}
        </div>
        <span className="sr-only">Loading weekly movement…</span>
      </section>
    );
  }

  if (weeks.length === 0) {
    return (
      <section className="card min-w-0 p-4">
        <h2 className="text-sm font-semibold text-[var(--foreground)]">Last 12 weeks</h2>
        <p className="mt-2 text-xs text-[var(--muted)]">No weekly history yet.</p>
      </section>
    );
  }

  const recent = weeks.slice(-SLOTS);
  const padding = SLOTS - recent.length;
  const longest = Math.max(...recent.map((week) => week.movingS), 1);

  return (
    <section className="card min-w-0 overflow-hidden p-4">
      <h2 className="text-sm font-semibold text-[var(--foreground)]">Last 12 weeks</h2>
      <ul className="mt-3 grid h-16 grid-cols-12 items-end gap-1" aria-label="Weekly moving time">
        {Array.from({ length: padding }, (_, index) => (
          <li key={`pad-${index}`} className="h-full" aria-hidden />
        ))}
        {recent.map((week) => {
          const minutes = Math.round(week.movingS / 60);
          const height = week.movingS > 0 ? Math.max((week.movingS / longest) * 100, 8) : 4;
          return (
            <li key={week.startDate || `${week.sessions}-${week.movingS}`} className="flex h-full items-end">
              <span
                className={`w-full rounded-sm ${
                  week.movingS > 0 ? 'bg-potato-500' : 'bg-[var(--card-border)]'
                }`}
                style={{ height: `${height}%` }}
                title={
                  week.startDate
                    ? `Week of ${dayLabel(week.startDate)}: ${minutes} min`
                    : `${minutes} min`
                }
                aria-label={
                  week.startDate
                    ? `Week of ${dayLabel(week.startDate)}: ${minutes} min`
                    : `${minutes} min`
                }
                role="img"
              />
            </li>
          );
        })}
      </ul>
    </section>
  );
}
