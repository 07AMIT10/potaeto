'use client';

import Link from 'next/link';
import {
  formatDate,
  formatDaysRemaining,
  formatProgress,
  horizonLabel,
  progressFraction,
  statusLabel,
} from '@/modules/polestar/lib/format';
import type { GoalSummary } from '@/modules/polestar/lib/types';

export interface GoalCardProps {
  goal: GoalSummary;
  /** Open the progress composer for this goal. */
  onLogProgress?: (goal: GoalSummary) => void;
}

/** One goal in the Goals tab: why, progress, next step, and timing. */
export function GoalCard({ goal, onLogProgress }: GoalCardProps) {
  const fraction = progressFraction(goal.progressPct);
  const remaining = formatDaysRemaining(goal.daysRemaining);
  const overdue = typeof goal.daysRemaining === 'number' && goal.daysRemaining < 0;
  const achieved = goal.status === 'achieved';

  return (
    <article className="card flex flex-col gap-3 p-4">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <h3 className="text-base font-semibold leading-snug text-[var(--foreground)]">
              {goal.title}
            </h3>
            <span className="rounded-full bg-potato-500/10 px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-potato-600">
              {horizonLabel(goal.horizon)}
            </span>
            <span
              className={`rounded-full px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide ${
                achieved
                  ? 'bg-emerald-500/10 text-emerald-700'
                  : goal.status === 'active'
                    ? 'bg-sky-500/10 text-sky-700'
                    : 'bg-neutral-500/10 text-[var(--muted)]'
              }`}
            >
              {statusLabel(goal.status)}
            </span>
          </div>
          {goal.why && (
            <p className="mt-1 line-clamp-2 text-xs text-[var(--muted)]">{goal.why}</p>
          )}
        </div>
        <span
          className={`shrink-0 text-xs font-medium ${
            overdue ? 'text-red-600' : 'text-[var(--muted)]'
          }`}
        >
          {remaining || formatDate(goal.targetDate)}
        </span>
      </div>

      <div>
        <div className="mb-1 flex items-center justify-between text-[11px] text-[var(--muted)]">
          <span>
            {goal.milestoneDone}/{goal.milestoneTotal} milestones
          </span>
          <span className="font-semibold text-potato-600">
            {formatProgress(goal.progressPct)}
          </span>
        </div>
        <div
          className="h-2 overflow-hidden rounded-full bg-[var(--card-border)]"
          role="progressbar"
          aria-label={`Progress for ${goal.title}`}
          aria-valuemin={0}
          aria-valuemax={100}
          aria-valuenow={Math.round(goal.progressPct)}
        >
          <div
            className="h-full rounded-full bg-potato-500 transition-all"
            style={{ width: `${fraction * 100}%` }}
          />
        </div>
      </div>

      <div className="flex flex-wrap items-end justify-between gap-2 border-t border-[var(--card-border)] pt-3">
        <div className="min-w-0 text-xs">
          <span className="text-[var(--muted)]">Next: </span>
          {goal.nextMilestone ? (
            <span className="font-medium text-[var(--foreground)]">
              {goal.nextMilestone.title}
              <span className="text-[var(--muted)]">
                {' '}
                · {formatDate(goal.nextMilestone.dueDate)}
              </span>
            </span>
          ) : (
            <span className="text-[var(--muted)]">No pending milestone</span>
          )}
        </div>
        <div className="flex items-center gap-2">
          {onLogProgress && (
            <button
              type="button"
              className="btn-secondary px-3 py-1.5 text-xs"
              onClick={() => onLogProgress(goal)}
            >
              Log progress
            </button>
          )}
          <Link
            href={`/polestar/goal?id=${encodeURIComponent(goal.id)}`}
            className="btn-primary px-3 py-1.5 text-xs"
          >
            Open detail
          </Link>
        </div>
      </div>
    </article>
  );
}
