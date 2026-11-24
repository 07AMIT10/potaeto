'use client';

import Link from 'next/link';
import type { ReactNode } from 'react';
import { distance, duration, localDate, pace } from '@/lib/movement/format';
import type { MovementKind, MovementSession } from '@/lib/movement/types';

const MONTHS = [
  'Jan',
  'Feb',
  'Mar',
  'Apr',
  'May',
  'Jun',
  'Jul',
  'Aug',
  'Sep',
  'Oct',
  'Nov',
  'Dec',
];

const KIND_LABELS: Record<MovementKind, string> = {
  walk: 'Walk',
  run: 'Run',
  other: 'Activity',
};

/** `2026-11-23` → `23 Nov 2026`; an unexpected value is shown as-is. */
export function dayLabel(value: string): string {
  const parts = value.split('-');
  if (parts.length !== 3) return value;
  const year = Number(parts[0]);
  const month = Number(parts[1]);
  const day = Number(parts[2]);
  if (!year || !month || !day || month > 12) return value;
  return `${day} ${MONTHS[month - 1]} ${year}`;
}

export interface SessionCardProps {
  session: MovementSession;
  /** The owner's name for the resolved place, when the core labelled one. */
  placeName?: string | null;
  /** Optional extra controls rendered under the card link (restore, dismiss). */
  actions?: ReactNode;
}

/**
 * One archived session. The whole card links to the detail page; the place
 * label is the owner's own name, never a geocoded guess.
 */
export function SessionCard({ session, placeName, actions }: SessionCardProps) {
  const date = localDate(session.startedAt, session.tzOffsetMin);
  const title = placeName || session.routeLabel || 'Unnamed place';
  const href = `/movement/session?id=${encodeURIComponent(session.id)}`;

  return (
    <article className="card min-w-0 p-4">
      <Link
        href={href}
        className="flex min-h-11 flex-col gap-3 rounded-xl transition-opacity hover:opacity-80"
      >
        <div className="flex min-w-0 items-start justify-between gap-2">
          <div className="min-w-0">
            <p className="flex flex-wrap items-center gap-1.5 text-[11px] font-semibold uppercase tracking-wide text-[var(--muted)]">
              <span className="rounded-full bg-potato-500/10 px-2 py-0.5 text-potato-600">
                {KIND_LABELS[session.kind]}
              </span>
              <time dateTime={date}>{dayLabel(date)}</time>
            </p>
            <h3 className="mt-1 truncate text-sm font-semibold text-[var(--foreground)]">
              {title}
            </h3>
          </div>
          <span className="text-lg leading-none text-[var(--muted)]" aria-hidden>
            ›
          </span>
        </div>

        <dl className="grid grid-cols-3 gap-2 text-xs">
          <div className="min-w-0">
            <dt className="text-[10px] uppercase tracking-wide text-[var(--muted)]">
              Distance
            </dt>
            <dd className="mt-0.5 font-semibold text-[var(--foreground)]">
              {distance(session.distanceM)}
            </dd>
          </div>
          <div className="min-w-0">
            <dt className="text-[10px] uppercase tracking-wide text-[var(--muted)]">
              Elapsed
            </dt>
            <dd className="mt-0.5 font-semibold text-[var(--foreground)]">
              {duration(session.durationS)}
            </dd>
          </div>
          <div className="min-w-0">
            <dt className="text-[10px] uppercase tracking-wide text-[var(--muted)]">
              Moving pace
            </dt>
            <dd className="mt-0.5 font-semibold text-[var(--foreground)]">
              {pace(session.avgPaceSecKm)}
            </dd>
          </div>
        </dl>
      </Link>

      {actions && <div className="mt-3 flex flex-wrap gap-2">{actions}</div>}
    </article>
  );
}
