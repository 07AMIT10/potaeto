'use client';

import Link from 'next/link';
import { distance, duration, localDate } from '@/modules/movement/lib/format';
import type { MovementSession } from '@/modules/movement/lib/types';
import { dayLabel } from './SessionCard';

export interface UnsureInboxProps {
  sessions: MovementSession[];
  /** Place names keyed by `placeId`. */
  placeNames: Record<string, string>;
  busyId?: string | null;
  onKeep: (id: string) => void | Promise<void>;
  onDismiss: (id: string) => void | Promise<void>;
}

/**
 * Auto-detected sessions the pipeline was not confident about. They are real
 * rows but never count in totals until the owner keeps them.
 */
export function UnsureInbox({
  sessions,
  placeNames,
  busyId = null,
  onKeep,
  onDismiss,
}: UnsureInboxProps) {
  return (
    <section className="flex flex-col gap-3" aria-label="Unsure movement sessions">
      <div>
        <h2 className="text-sm font-semibold text-[var(--foreground)]">Unsure</h2>
        <p className="mt-1 text-xs text-[var(--muted)]">
          Po recorded these automatically but is not confident. They never count
          in totals until you keep them.
        </p>
      </div>

      <ul className="flex flex-col gap-3">
        {sessions.map((session) => {
          const date = localDate(session.startedAt, session.tzOffsetMin);
          const title =
            (session.placeId ? placeNames[session.placeId] : null) ||
            session.routeLabel ||
            'Unnamed place';
          const href = `/movement/session?id=${encodeURIComponent(session.id)}`;
          const busy = busyId === session.id;

          return (
            <li key={session.id}>
              <article className="card min-w-0 p-4">
                <Link
                  href={href}
                  className="flex min-h-11 flex-col gap-2 rounded-xl transition-opacity hover:opacity-80"
                >
                  <p className="flex flex-wrap items-center gap-1.5 text-[11px] font-semibold uppercase tracking-wide text-[var(--muted)]">
                    <span className="rounded-full bg-amber-500/10 px-2 py-0.5 text-amber-700">
                      Unsure
                    </span>
                    <time dateTime={date}>{dayLabel(date)}</time>
                  </p>
                  <h3 className="truncate text-sm font-semibold text-[var(--foreground)]">
                    {title}
                  </h3>
                  <p className="text-xs text-[var(--muted)]">
                    {distance(session.distanceM)} &middot; {duration(session.durationS)}
                  </p>
                </Link>

                <div className="mt-3 flex flex-wrap gap-2">
                  <button
                    type="button"
                    className="btn-primary min-h-11 px-4 py-2 text-xs"
                    aria-label={`Keep session ${session.id}`}
                    disabled={busy}
                    onClick={() => void onKeep(session.id)}
                  >
                    Keep it
                  </button>
                  <button
                    type="button"
                    className="btn-secondary min-h-11 px-4 py-2 text-xs"
                    aria-label={`Dismiss session ${session.id}`}
                    disabled={busy}
                    onClick={() => void onDismiss(session.id)}
                  >
                    Dismiss
                  </button>
                </div>
              </article>
            </li>
          );
        })}
      </ul>
    </section>
  );
}
