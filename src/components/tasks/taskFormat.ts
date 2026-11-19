/**
 * Shared, dependency-free formatting for task rows and the detail timeline.
 *
 * Kept outside the components so status/segment/age rules are tested directly
 * and cannot drift between the list and the detail sheet.
 */

import type { TaskStep, TaskSummary, TaskTimestamp } from '@/lib/core/types';

export type TaskSegmentKey = 'needs' | 'running' | 'done';

const NEEDS_STATUSES = new Set([
  'paused',
  'paused_approval',
  'awaiting_approval',
  'approval_required',
  'approval',
]);

const RUNNING_STATUSES = new Set(['queued', 'running', 'starting', 'in_progress']);

const DONE_STATUSES = new Set([
  'completed',
  'complete',
  'failed',
  'error',
  'cancelled',
  'canceled',
]);

function normalizeStatus(status: string | null | undefined): string {
  return (status ?? '').trim().toLowerCase();
}

/**
 * Map a raw API status to one segment.
 *
 * Unknown states stay in `running` (visible as active work with their raw
 * label) rather than being hidden in a terminal bucket we cannot confirm.
 */
export function taskSegment(status: string | null | undefined): TaskSegmentKey {
  const normalized = normalizeStatus(status);
  if (NEEDS_STATUSES.has(normalized)) return 'needs';
  if (DONE_STATUSES.has(normalized)) return 'done';
  return 'running';
}

/** Human label for a status; unknown values are shown raw, never invented. */
export function taskStatusLabel(status: string | null | undefined): string {
  const normalized = normalizeStatus(status);
  switch (normalized) {
    case 'queued':
      return 'Queued';
    case 'running':
      return 'Running';
    case 'starting':
    case 'in_progress':
      return 'Running';
    case 'completed':
    case 'complete':
      return 'Completed';
    case 'failed':
    case 'error':
      return 'Failed';
    case 'cancelled':
    case 'canceled':
      return 'Cancelled';
    case 'paused_approval':
    case 'awaiting_approval':
    case 'approval_required':
    case 'approval':
      return 'Needs approval';
    case 'paused':
      return 'Paused';
    case 'pending':
      return 'Pending';
    case 'skipped':
      return 'Skipped';
    default:
      return (status ?? '').trim() || 'Unknown';
  }
}

/** Status chip colors are driven by the real status, never by the drawer. */
export function taskStatusChipClass(status: string | null | undefined): string {
  switch (taskSegment(status)) {
    case 'needs':
      return 'bg-amber-100 text-amber-800 dark:bg-amber-950/60 dark:text-amber-300';
    case 'done':
      switch (normalizeStatus(status)) {
        case 'completed':
        case 'complete':
          return 'bg-emerald-100 text-emerald-800 dark:bg-emerald-950/60 dark:text-emerald-300';
        case 'failed':
        case 'error':
          return 'bg-rose-100 text-rose-800 dark:bg-rose-950/60 dark:text-rose-300';
        default:
          return 'bg-black/5 text-[var(--muted)] dark:bg-white/10';
      }
    default:
      return 'bg-blue-100 text-blue-800 dark:bg-blue-950/60 dark:text-blue-300';
  }
}

/** Only genuinely live work pulses; finished/failed rows stay still. */
export function taskStatusDotClass(status: string | null | undefined): string {
  switch (taskSegment(status)) {
    case 'needs':
      return 'bg-amber-500';
    case 'done':
      switch (normalizeStatus(status)) {
        case 'completed':
        case 'complete':
          return 'bg-emerald-500';
        case 'failed':
        case 'error':
          return 'bg-rose-500';
        default:
          return 'bg-slate-400';
      }
    default:
      return 'bg-blue-500 animate-pulse';
  }
}

/** A goal is the real task; the title is only a label fallback. */
export function taskDisplayName(
  task: Pick<TaskSummary, 'id' | 'title' | 'goal'>
): string {
  const goal = task.goal?.trim();
  if (goal) return goal;
  const title = task.title?.trim();
  return title || task.id;
}

function timestampToMillis(value: TaskTimestamp): number | null {
  if (value === null || value === undefined) return null;
  if (typeof value === 'number') {
    if (!Number.isFinite(value)) return null;
    return value < 1e12 ? value * 1000 : value;
  }
  const trimmed = value.trim();
  if (!trimmed) return null;
  // SQLite REAL values can arrive as numeric strings.
  if (/^\d+(\.\d+)?$/.test(trimmed)) {
    const numeric = Number(trimmed);
    return numeric < 1e12 ? numeric * 1000 : numeric;
  }
  const parsed = Date.parse(trimmed);
  return Number.isNaN(parsed) ? null : parsed;
}

/** Relative age used on a task row; null when the timestamp is unusable. */
export function formatTaskAge(
  value: TaskTimestamp,
  now: number = Date.now()
): string | null {
  const then = timestampToMillis(value);
  if (then === null) return null;
  const deltaSec = Math.max(0, Math.floor((now - then) / 1000));
  if (deltaSec < 45) return 'just now';
  if (deltaSec < 90) return '1m ago';
  const minutes = Math.floor(deltaSec / 60);
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours}h ago`;
  const days = Math.floor(hours / 24);
  if (days < 7) return `${days}d ago`;
  return `${Math.floor(days / 7)}w ago`;
}

/** Compact duration for a step (`<1s`, `12s`, `1m 15s`, `1h 1m`). */
export function formatTaskDuration(
  seconds: number | null | undefined
): string | null {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds)) {
    return null;
  }
  const total = Math.max(0, Math.round(seconds));
  if (total < 1) return '<1s';
  if (total < 60) return `${total}s`;
  if (total < 3600) {
    const minutes = Math.floor(total / 60);
    const rest = total % 60;
    return rest > 0 ? `${minutes}m ${rest}s` : `${minutes}m`;
  }
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  return minutes > 0 ? `${hours}h ${minutes}m` : `${hours}h`;
}

/** Step duration from the persisted `elapsed_sec` or start/finish stamps. */
export function taskStepDuration(step: TaskStep): string | null {
  if (typeof step.elapsed_sec === 'number' && Number.isFinite(step.elapsed_sec)) {
    return formatTaskDuration(step.elapsed_sec);
  }
  const started = timestampToMillis(step.started_at);
  const finished = timestampToMillis(step.completed_at);
  if (started === null || finished === null || finished < started) return null;
  return formatTaskDuration((finished - started) / 1000);
}

export function artifactCountLabel(count: number | null | undefined): string {
  const safe = Number.isFinite(count) ? Math.max(0, Math.trunc(count as number)) : 0;
  return `${safe} ${safe === 1 ? 'artifact' : 'artifacts'}`;
}

function usageNumber(value: unknown): number | null {
  if (typeof value === 'number' && Number.isFinite(value)) return value;
  if (typeof value === 'string' && value.trim() !== '') {
    const parsed = Number(value);
    return Number.isFinite(parsed) ? parsed : null;
  }
  return null;
}

/**
 * Compact `1,383 in · 384 out · 2 turns · $0.0012` from the stored usage map.
 *
 * Usage keys come straight from the agent loop (`prompt_tokens`,
 * `completion_tokens`, `cost`, `turns`); anything missing is simply omitted so
 * the line never invents a zero. Returns null when nothing is usable.
 */
export function formatTaskUsage(
  usage: Record<string, unknown> | null | undefined
): string | null {
  if (!usage) return null;
  const parts: string[] = [];

  const prompt = usageNumber(usage.prompt_tokens);
  if (prompt !== null && prompt > 0) parts.push(`${prompt.toLocaleString('en-US')} in`);

  const completion = usageNumber(usage.completion_tokens);
  if (completion !== null && completion > 0) {
    parts.push(`${completion.toLocaleString('en-US')} out`);
  }

  const turns = usageNumber(usage.turns);
  if (turns !== null && turns > 0) {
    const count = Math.trunc(turns);
    parts.push(`${count} ${count === 1 ? 'turn' : 'turns'}`);
  }

  const cost = usageNumber(usage.cost);
  if (cost !== null && cost > 0) parts.push(`$${cost.toFixed(4)}`);

  return parts.length > 0 ? parts.join(' · ') : null;
}

/** The core only accepts cancellation before a task reaches a terminal state. */
export function canCancelTask(status: string | null | undefined): boolean {
  const normalized = normalizeStatus(status);
  return normalized === 'queued' || normalized === 'running';
}

/** True while the status is genuinely in flight (drives the pulse/progress). */
export function isTaskLive(status: string | null | undefined): boolean {
  return taskSegment(status) === 'running';
}
