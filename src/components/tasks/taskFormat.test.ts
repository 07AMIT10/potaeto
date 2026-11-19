import { describe, expect, it } from 'vitest';
import type { TaskStep } from '@/lib/core/types';
import {
  artifactCountLabel,
  canCancelTask,
  formatTaskAge,
  formatTaskDuration,
  formatTaskUsage,
  taskDisplayName,
  taskSegment,
  taskStatusLabel,
  taskStepDuration,
} from './taskFormat';

describe('task formatting', () => {
  it('maps every task status to one truthful segment', () => {
    expect(taskSegment('paused_approval')).toBe('needs');
    expect(taskSegment('paused')).toBe('needs');
    expect(taskSegment('running')).toBe('running');
    expect(taskSegment('queued')).toBe('running');
    expect(taskSegment('completed')).toBe('done');
    expect(taskSegment('failed')).toBe('done');
    expect(taskSegment('cancelled')).toBe('done');
    expect(taskSegment('canceled')).toBe('done');
    // Unknown states stay visible as active work with their raw label.
    expect(taskSegment('mystery')).toBe('running');
  });

  it('labels statuses without claiming a finished task is live', () => {
    expect(taskStatusLabel('running')).toBe('Running');
    expect(taskStatusLabel('queued')).toBe('Queued');
    expect(taskStatusLabel('completed')).toBe('Completed');
    expect(taskStatusLabel('failed')).toBe('Failed');
    expect(taskStatusLabel('cancelled')).toBe('Cancelled');
    expect(taskStatusLabel('paused_approval')).toBe('Needs approval');
    expect(taskStatusLabel('mystery')).toBe('mystery');
    expect(taskStatusLabel('')).toBe('Unknown');
  });

  it('prefers the goal and falls back to the title', () => {
    expect(taskDisplayName({ id: 't1', title: 'Report' })).toBe('Report');
    expect(taskDisplayName({ id: 't1', title: 'Report', goal: 'Check health' })).toBe(
      'Check health'
    );
    expect(taskDisplayName({ id: 't1', title: '', goal: null })).toBe('t1');
  });

  it('formats relative age from ISO strings and epoch seconds', () => {
    const now = Date.parse('2026-11-19T12:00:00Z');
    expect(formatTaskAge('2026-11-19T11:59:30Z', now)).toBe('just now');
    expect(formatTaskAge('2026-11-19T11:55:00Z', now)).toBe('5m ago');
    expect(formatTaskAge('2026-11-19T09:00:00Z', now)).toBe('3h ago');
    expect(formatTaskAge('2026-11-17T12:00:00Z', now)).toBe('2d ago');
    // SQLite stores epoch seconds, not milliseconds.
    expect(formatTaskAge(now / 1000 - 120, now)).toBe('2m ago');
    expect(formatTaskAge(null, now)).toBeNull();
    expect(formatTaskAge('not-a-date', now)).toBeNull();
  });

  it('formats step durations from elapsed_sec or start/end timestamps', () => {
    expect(formatTaskDuration(0.4)).toBe('<1s');
    expect(formatTaskDuration(12)).toBe('12s');
    expect(formatTaskDuration(75)).toBe('1m 15s');
    expect(formatTaskDuration(3700)).toBe('1h 1m');
    expect(formatTaskDuration(null)).toBeNull();
    expect(formatTaskDuration(Number.NaN)).toBeNull();

    const step: TaskStep = {
      id: 's1',
      task_id: 't1',
      node_id: 'agent',
      status: 'completed',
      started_at: '2026-11-19T11:00:00Z',
      completed_at: '2026-11-19T11:00:05Z',
    };
    expect(taskStepDuration(step)).toBe('5s');
    expect(taskStepDuration({ ...step, elapsed_sec: 9 })).toBe('9s');
  });

  it('counts artifacts with singular and plural copy', () => {
    expect(artifactCountLabel(0)).toBe('0 artifacts');
    expect(artifactCountLabel(1)).toBe('1 artifact');
    expect(artifactCountLabel(3)).toBe('3 artifacts');
  });

  it('only offers cancel for queued and running tasks', () => {
    expect(canCancelTask('queued')).toBe(true);
    expect(canCancelTask('running')).toBe(true);
    expect(canCancelTask('paused_approval')).toBe(false);
    expect(canCancelTask('completed')).toBe(false);
    expect(canCancelTask('failed')).toBe(false);
    expect(canCancelTask('cancelled')).toBe(false);
  });

  it('formats stored usage with tokens, turns, and cost', () => {
    expect(
      formatTaskUsage({
        prompt_tokens: 1383,
        completion_tokens: 384,
        cost: 0.0012,
        turns: 2,
      })
    ).toBe('1,383 in · 384 out · 2 turns · $0.0012');
    expect(
      formatTaskUsage({ prompt_tokens: 10, completion_tokens: 20, cost: 0 })
    ).toBe('10 in · 20 out');
    expect(formatTaskUsage({})).toBeNull();
  });
});
