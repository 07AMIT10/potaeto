import type {
  GoalSummary,
  Milestone,
  ProgressEvent,
} from '@/modules/polestar/lib/types';

/** Neutral builders shared by the Polestar component tests. */
export function makeMilestone(overrides: Partial<Milestone> = {}): Milestone {
  return {
    id: 'ms_1',
    goalId: 'goal_1',
    userId: 'user-one',
    title: 'Draft the plan',
    dueDate: '2026-11-25',
    status: 'pending',
    weight: 1,
    completedAt: null,
    createdAt: '2026-11-01T00:00:00+00:00',
    updatedAt: '2026-11-01T00:00:00+00:00',
    ...overrides,
  };
}

export function makeGoal(overrides: Partial<GoalSummary> = {}): GoalSummary {
  return {
    id: 'goal_1',
    userId: 'user-one',
    title: 'Ship the example project',
    why: 'It makes the workflow real.',
    horizon: '1y',
    status: 'active',
    startDate: '2026-11-01',
    targetDate: '2026-12-01',
    achievedAt: null,
    parentId: null,
    color: null,
    icon: null,
    createdAt: '2026-11-01T00:00:00+00:00',
    updatedAt: '2026-11-01T00:00:00+00:00',
    progressPct: 50,
    milestoneTotal: 2,
    milestoneDone: 1,
    eventCount: 1,
    lastEventOn: '2026-11-20',
    daysRemaining: 3,
    nextMilestone: makeMilestone(),
    ...overrides,
  };
}

export function makeEvent(overrides: Partial<ProgressEvent> = {}): ProgressEvent {
  return {
    id: 'pev_1',
    goalId: 'goal_1',
    userId: 'user-one',
    milestoneId: null,
    occurredOn: '2026-11-20',
    delta: 2,
    metric: 'pages',
    note: 'Wrote two pages.',
    noteId: null,
    source: 'manual',
    createdAt: '2026-11-20T00:00:00+00:00',
    ...overrides,
  };
}
