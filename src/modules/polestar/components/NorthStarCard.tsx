'use client';

import Link from 'next/link';
import {
  formatDate,
  formatDaysRemaining,
  formatProgress,
  progressFraction,
} from '@/modules/polestar/lib/format';
import type { GoalSummary } from '@/modules/polestar/lib/types';

export interface NorthStarCardProps {
  goals: GoalSummary[];
}

/** Home/page header card: the one to three goals that matter right now. */
export function NorthStarCard({ goals }: NorthStarCardProps) {
  const top = goals.filter((goal) => goal.status === 'active').slice(0, 3);

  return (
    <section
      aria-label="North Star goals"
      className="card overflow-hidden p-4 sm:p-5"
    >
      <div className="flex items-center justify-between gap-3">
        <div>
          <h2 className="text-sm font-bold tracking-tight text-[var(--foreground)]">
            North Star
          </h2>
          <p className="text-xs text-[var(--muted)]">
            The goals setting your direction.
          </p>
        </div>
        <span aria-hidden className="text-2xl">
          ✦
        </span>
      </div>

      {top.length === 0 ? (
        <p className="mt-3 text-sm text-[var(--muted)]">
          No active goals yet. Create one and the plan starts moving.
        </p>
      ) : (
        <ul className="mt-3 space-y-3">
          {top.map((goal) => {
            const remaining = formatDaysRemaining(goal.daysRemaining);
            return (
              <li key={goal.id}>
                <Link
                  href={`/polestar/goal?id=${encodeURIComponent(goal.id)}`}
                  className="group block"
                >
                  <div className="flex flex-wrap items-baseline justify-between gap-2">
                    <span className="text-sm font-semibold text-[var(--foreground)] group-hover:text-potato-600">
                      {goal.title}
                    </span>
                    <span className="text-xs font-semibold text-potato-600">
                      {formatProgress(goal.progressPct)}
                    </span>
                  </div>
                  <div className="mt-1 h-1.5 overflow-hidden rounded-full bg-[var(--card-border)]">
                    <div
                      className="h-full rounded-full bg-potato-500"
                      style={{ width: `${progressFraction(goal.progressPct) * 100}%` }}
                    />
                  </div>
                  <div className="mt-1 flex flex-wrap justify-between gap-2 text-[11px] text-[var(--muted)]">
                    <span className="truncate">
                      {goal.nextMilestone
                        ? `Next: ${goal.nextMilestone.title} · ${formatDate(goal.nextMilestone.dueDate)}`
                        : 'No pending milestone'}
                    </span>
                    {remaining && <span>{remaining}</span>}
                  </div>
                </Link>
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}
