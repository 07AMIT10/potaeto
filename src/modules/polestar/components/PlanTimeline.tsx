'use client';

import { useMemo, type ReactNode } from 'react';
import {
  formatDate,
  formatMonth,
  formatProgress,
  horizonLabel,
  milestoneStatusLabel,
  statusLabel,
  todayIso,
} from '@/modules/polestar/lib/format';
import type { GoalSummary, Milestone } from '@/modules/polestar/lib/types';

export interface PlanTimelineProps {
  goals: GoalSummary[];
  milestones: Milestone[];
  /** Injectable for deterministic tests; defaults to the UTC date. */
  today?: string;
}

interface PlanEntry {
  key: string;
  kind: 'goal' | 'milestone';
  title: string;
  date: string | null;
  subtitle: string;
  badge: string;
  done: boolean;
}

function buildEntries(
  goals: GoalSummary[],
  milestones: Milestone[],
): PlanEntry[] {
  const goalById = new Map(goals.map((goal) => [goal.id, goal]));
  const entries: PlanEntry[] = goals.map((goal) => ({
    key: `goal-${goal.id}`,
    kind: 'goal',
    title: goal.title,
    date: goal.targetDate,
    subtitle: `${horizonLabel(goal.horizon)} · ${formatProgress(goal.progressPct)}`,
    badge: statusLabel(goal.status),
    done: goal.status === 'achieved',
  }));
  for (const milestone of milestones) {
    const goal = goalById.get(milestone.goalId);
    entries.push({
      key: `milestone-${milestone.id}`,
      kind: 'milestone',
      title: milestone.title,
      date: milestone.dueDate,
      subtitle: goal ? goal.title : 'Goal',
      badge: milestoneStatusLabel(milestone.status),
      done: milestone.status === 'done',
    });
  }
  return entries.sort((left, right) => {
    if (left.date === null && right.date === null) return 0;
    if (left.date === null) return 1;
    if (right.date === null) return -1;
    return left.date.localeCompare(right.date);
  });
}

/** Plan tab: goals and milestones in date order, with a today marker. */
export function PlanTimeline({ goals, milestones, today = todayIso() }: PlanTimelineProps) {
  const entries = useMemo(() => buildEntries(goals, milestones), [goals, milestones]);

  const rows: ReactNode[] = [];
  let currentMonth = '';
  let markerPlaced = false;
  const marker = (
    <li
      key="today-marker"
      aria-label="Today marker"
      className="relative -ml-px flex items-center gap-2 border-l-2 border-potato-500 py-2 pl-5"
    >
      <span
        className="absolute -left-[7px] h-3 w-3 rounded-full bg-potato-500 ring-4 ring-[var(--card)]"
        aria-hidden
      />
      <span className="rounded-full bg-potato-500 px-2 py-0.5 text-[10px] font-bold uppercase tracking-wide text-white">
        Today
      </span>
      <span className="text-xs text-[var(--muted)]">{formatDate(today)}</span>
    </li>
  );

  for (const entry of entries) {
    if (!markerPlaced && entry.date !== null && entry.date >= today) {
      rows.push(marker);
      markerPlaced = true;
    }
    const monthKey = entry.date ? entry.date.slice(0, 7) : 'undated';
    if (monthKey !== currentMonth) {
      rows.push(
        <li
          key={`month-${monthKey}`}
          className="relative -ml-px border-l-2 border-transparent pb-1 pl-5 pt-4 text-[11px] font-semibold uppercase tracking-wide text-[var(--muted)]"
        >
          <span
            className="absolute -left-[5px] top-[22px] h-2 w-2 rounded-full bg-[var(--card-border)]"
            aria-hidden
          />
          {monthKey === 'undated' ? 'No date' : formatMonth(monthKey)}
        </li>,
      );
      currentMonth = monthKey;
    }
    rows.push(
      <li key={entry.key} className="relative -ml-px border-l-2 border-[var(--card-border)] py-2 pl-5">
        <span
          className={`absolute -left-[6px] top-4 h-2.5 w-2.5 rounded-full ring-4 ring-[var(--card)] ${
            entry.done ? 'bg-emerald-500' : entry.kind === 'goal' ? 'bg-potato-500' : 'bg-sky-500'
          }`}
          aria-hidden
        />
        <div className="flex flex-wrap items-baseline justify-between gap-2">
          <span
            className={`text-sm font-medium ${
              entry.done
                ? 'text-[var(--muted)] line-through'
                : 'text-[var(--foreground)]'
            }`}
          >
            {entry.title}
          </span>
          <span className="text-[11px] text-[var(--muted)]">
            {entry.date ? formatDate(entry.date) : 'Undated'}
          </span>
        </div>
        <div className="mt-0.5 flex flex-wrap items-center gap-1.5 text-[11px] text-[var(--muted)]">
          <span>{entry.subtitle}</span>
          <span aria-hidden>·</span>
          <span className="rounded-full bg-[var(--card-border)] px-2 py-0.5 font-medium">
            {entry.badge}
          </span>
        </div>
      </li>,
    );
  }
  if (!markerPlaced) rows.push(marker);

  return (
    <section aria-label="Plan timeline">
      {entries.length === 0 && (
        <p className="mb-2 text-sm text-[var(--muted)]">
          No goals or milestones yet. Add a goal to give the plan a direction.
        </p>
      )}
      <ol className="space-y-0">{rows}</ol>
    </section>
  );
}
