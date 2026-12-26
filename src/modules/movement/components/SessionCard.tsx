'use client';

import Link from 'next/link';
import { useId, useState, type MouseEvent, type ReactNode } from 'react';
import { distance, duration, localDate, pace } from '@/modules/movement/lib/format';
import type { MovementKind, MovementSession, MovementSource } from '@/modules/movement/lib/types';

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

const SOURCE_LABELS: Record<MovementSource, string> = {
  auto: 'Automatic',
  tap: 'Tap to start',
  manual: 'Manual',
  import: 'Imported',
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

function localTime(iso: string, offsetMinutes: number): string {
  const timestamp = Date.parse(iso);
  if (!Number.isFinite(timestamp)) return '—';
  const offset = Number.isFinite(offsetMinutes) ? offsetMinutes : 0;
  const local = new Date(timestamp + offset * 60_000);
  const pad = (value: number): string => String(value).padStart(2, '0');
  return `${pad(local.getUTCHours())}:${pad(local.getUTCMinutes())}`;
}

function finite(value: number | null): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

export interface SessionCardProps {
  session: MovementSession;
  /** The owner's name for the resolved place, when the core labelled one. */
  placeName?: string | null;
  /** Optional extra controls rendered under the card link (restore, dismiss). */
  actions?: ReactNode;
}

/**
 * One archived session. The main card area links to the detail page; the
 * separate disclosure reveals attributes without following that link.
 */
export function SessionCard({ session, placeName, actions }: SessionCardProps) {
  const [expanded, setExpanded] = useState(false);
  const statsId = useId();
  const date = localDate(session.startedAt, session.tzOffsetMin);
  const time = localTime(session.startedAt, session.tzOffsetMin);
  const title = placeName || session.routeLabel || 'Unnamed place';
  const href = `/movement/session?id=${encodeURIComponent(session.id)}`;
  const confidence = finite(session.confidence);
  const steps = finite(session.steps);
  const cadence = finite(session.cadenceSpm);

  const stats: Array<{ label: string; value: ReactNode }> = [
    { label: 'Moving time', value: duration(session.movingS) },
    { label: 'Elapsed', value: duration(session.durationS) },
    { label: 'Pace', value: pace(session.avgPaceSecKm) },
    { label: 'Ascent', value: `${session.ascentM} m` },
    { label: 'Steps', value: steps === null ? '—' : steps.toLocaleString('en-US') },
    {
      label: 'Cadence',
      value: cadence === null ? '—' : `${Math.round(cadence)} steps/min`,
    },
    { label: 'Source', value: SOURCE_LABELS[session.source] },
    { label: 'Confidence', value: confidence === null ? '—' : `${Math.round(confidence * 100)}%` },
    {
      label: 'Local time',
      value: <time dateTime={session.startedAt}>{time}</time>,
    },
  ];

  function toggleExpanded(event: MouseEvent<HTMLButtonElement>): void {
    event.preventDefault();
    event.stopPropagation();
    setExpanded((current) => !current);
  }

  return (
    <article className="card min-w-0 p-4 transition-[transform,box-shadow] duration-200 hover:-translate-y-0.5 hover:shadow-md active:translate-y-0 active:scale-[0.99] focus-within:ring-2 focus-within:ring-potato-400/70 motion-reduce:transition-none motion-reduce:hover:translate-y-0 motion-reduce:active:translate-y-0 motion-reduce:active:scale-100">
      <div className="flex min-w-0 items-start gap-2">
        <Link
          href={href}
          className="flex min-h-11 min-w-0 flex-1 flex-col gap-3 rounded-xl focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-4 focus-visible:outline-potato-500"
        >
          <div className="flex min-w-0 items-start justify-between gap-2">
            <div className="min-w-0">
              <p className="flex flex-wrap items-center gap-1.5 text-[11px] font-semibold uppercase tracking-wide text-[var(--muted)]">
                <span className="rounded-full bg-potato-500/10 px-2 py-0.5 text-potato-600">
                  {KIND_LABELS[session.kind]}
                </span>
                <time dateTime={date}>{dayLabel(date)}</time>
                <span aria-hidden>·</span>
                <time dateTime={session.startedAt}>{time}</time>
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

        <button
          type="button"
          className="flex min-h-11 min-w-11 shrink-0 items-center justify-center rounded-xl text-[var(--muted)] transition-colors hover:bg-potato-500/10 hover:text-potato-600 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-potato-500"
          aria-expanded={expanded}
          aria-controls={statsId}
          aria-label={`${expanded ? 'Hide' : 'Show'} details for ${title}`}
          onClick={toggleExpanded}
        >
          <svg
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            strokeWidth="2"
            strokeLinecap="round"
            strokeLinejoin="round"
            className={`h-5 w-5 transition-transform duration-200 motion-reduce:transition-none ${expanded ? 'rotate-180' : ''}`}
            aria-hidden="true"
          >
            <path d="m6 9 6 6 6-6" />
          </svg>
        </button>
      </div>

      <div
        id={statsId}
        hidden={!expanded}
        className={`mt-3 rounded-xl bg-black/[0.03] p-3 dark:bg-white/[0.03] ${
          expanded ? 'grid grid-cols-2 gap-2 sm:grid-cols-3' : ''
        }`}
      >
        <dl className="col-span-2 grid grid-cols-2 gap-2 sm:col-span-3 sm:grid-cols-3">
          {stats.map((stat) => (
            <div key={stat.label} className="min-w-0">
              <dt className="text-[10px] uppercase tracking-wide text-[var(--muted)]">
                {stat.label}
              </dt>
              <dd className="mt-0.5 break-words text-xs font-semibold text-[var(--foreground)]">
                {stat.value}
              </dd>
            </div>
          ))}
        </dl>
      </div>

      {actions && <div className="mt-3 flex flex-wrap gap-2">{actions}</div>}
    </article>
  );
}
