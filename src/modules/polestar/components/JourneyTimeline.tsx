'use client';

import { useMemo } from 'react';
import {
  formatDate,
  formatDelta,
  sourceLabel,
} from '@/modules/polestar/lib/format';
import type { GoalSummary, ProgressEvent } from '@/modules/polestar/lib/types';

export interface JourneyTimelineProps {
  events: ProgressEvent[];
  goals: GoalSummary[];
}

/** Journey tab: what actually happened, newest first. */
export function JourneyTimeline({ events, goals }: JourneyTimelineProps) {
  const titleByGoal = useMemo(
    () => new Map(goals.map((goal) => [goal.id, goal.title])),
    [goals],
  );
  const ordered = useMemo(
    () =>
      [...events].sort((left, right) => {
        const byDate = right.occurredOn.localeCompare(left.occurredOn);
        return byDate !== 0 ? byDate : right.id.localeCompare(left.id);
      }),
    [events],
  );

  if (ordered.length === 0) {
    return (
      <section aria-label="Journey timeline" className="card p-6 text-center">
        <p className="text-sm text-[var(--muted)]">
          No progress logged yet. A small honest entry is enough to start the
          journey.
        </p>
      </section>
    );
  }

  return (
    <section aria-label="Journey timeline">
      <ol className="relative space-y-3 border-l-2 border-[var(--card-border)] pl-5">
        {ordered.map((event) => (
          <li key={event.id} className="relative">
            <span
              className="absolute -left-[26px] top-3 h-2.5 w-2.5 rounded-full bg-potato-500 ring-4 ring-[var(--card)]"
              aria-hidden
            />
            <article className="card p-3">
              <div className="flex flex-wrap items-baseline justify-between gap-2">
                <span className="text-xs font-semibold text-potato-600">
                  {titleByGoal.get(event.goalId) ?? 'Goal'}
                </span>
                <span className="text-[11px] text-[var(--muted)]">
                  {formatDate(event.occurredOn)}
                </span>
              </div>
              <p className="mt-1 text-sm text-[var(--foreground)]">{event.note}</p>
              <div className="mt-1.5 flex flex-wrap items-center gap-2 text-[11px] text-[var(--muted)]">
                {(event.metric || event.delta !== 1) && (
                  <span className="rounded-full bg-[var(--card-border)] px-2 py-0.5">
                    {formatDelta(event.delta, event.metric)}
                  </span>
                )}
                <span>{sourceLabel(event.source)}</span>
              </div>
            </article>
          </li>
        ))}
      </ol>
    </section>
  );
}
