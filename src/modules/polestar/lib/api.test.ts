import { afterEach, describe, expect, it, vi } from 'vitest';
import { CoreClient, CoreError } from '@/lib/core/client';
import { PolestarApi } from './api';

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

function client(): CoreClient {
  return new CoreClient({ baseUrl: 'http://core' });
}

function fetchMock(body: unknown, status = 200) {
  const mock = vi.fn().mockResolvedValue(jsonResponse(body, status));
  vi.stubGlobal('fetch', mock);
  return mock;
}

function fetchOnce(response: Response) {
  const mock = vi.fn().mockResolvedValue(response);
  vi.stubGlobal('fetch', mock);
  return mock;
}

function goalWire(overrides: Record<string, unknown> = {}) {
  return {
    id: 'goal_1',
    user_id: 'u1',
    title: 'Ship the example project',
    why: 'It makes the workflow real.',
    horizon: 'quarter',
    status: 'active',
    start_date: '2026-11-01',
    target_date: '2026-12-01',
    achieved_at: null,
    parent_id: null,
    color: null,
    icon: null,
    created_at: '2026-11-01T00:00:00+00:00',
    updated_at: '2026-11-01T00:00:00+00:00',
    progress_pct: 50,
    milestone_total: 3,
    milestone_done: 2,
    event_count: 4,
    last_event_on: '2026-11-20',
    days_remaining: 8,
    next_milestone: {
      id: 'ms_1',
      goal_id: 'goal_1',
      user_id: 'u1',
      title: 'Draft the plan',
      due_date: '2026-11-25',
      status: 'pending',
      weight: 1,
      completed_at: null,
      created_at: '2026-11-01T00:00:00+00:00',
      updated_at: '2026-11-01T00:00:00+00:00',
    },
    ...overrides,
  };
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('PolestarApi goals', () => {
  it('lists goals with filters and normalizes progress fields', async () => {
    const mock = fetchMock({ goals: [goalWire()], count: 1 });
    const api = new PolestarApi(client());

    const goals = await api.listGoals({
      status: 'active',
      horizon: '1y',
      includeAchieved: true,
      limit: 10,
      offset: 5,
    });

    expect(mock.mock.calls[0][0]).toBe(
      'http://core/v1/polestar/goals?status=active&horizon=1y&include_achieved=true&limit=10&offset=5',
    );
    expect(goals).toHaveLength(1);
    expect(goals[0]).toMatchObject({
      id: 'goal_1',
      targetDate: '2026-12-01',
      progressPct: 50,
      milestoneTotal: 3,
      milestoneDone: 2,
      eventCount: 4,
      daysRemaining: 8,
    });
    expect(goals[0].nextMilestone).toMatchObject({
      id: 'ms_1',
      goalId: 'goal_1',
      dueDate: '2026-11-25',
    });
  });

  it('creates a goal with snake_case fields', async () => {
    const mock = fetchMock(goalWire({ status: 'active' }), 201);
    const api = new PolestarApi(client());

    const goal = await api.createGoal({
      title: 'Ship the example project',
      why: 'Because it matters.',
      horizon: '1y',
      targetDate: '2026-12-01',
      parentId: 'goal_parent',
    });

    const init = mock.mock.calls[0][1] as RequestInit;
    expect(init.method).toBe('POST');
    expect(JSON.parse(String(init.body))).toEqual({
      title: 'Ship the example project',
      why: 'Because it matters.',
      horizon: '1y',
      target_date: '2026-12-01',
      parent_id: 'goal_parent',
    });
    expect(goal.id).toBe('goal_1');
  });

  it('normalizes a goal detail with milestones and events', async () => {
    fetchMock({
      goal: goalWire(),
      milestones: [
        {
          id: 'ms_1',
          goal_id: 'goal_1',
          user_id: 'u1',
          title: 'Draft the plan',
          due_date: '2026-11-25',
          status: 'done',
          weight: 2,
          completed_at: '2026-11-20T00:00:00+00:00',
          created_at: null,
          updated_at: null,
        },
      ],
      events: [
        {
          id: 'pev_1',
          goal_id: 'goal_1',
          user_id: 'u1',
          milestone_id: 'ms_1',
          occurred_on: '2026-11-20',
          delta: 2,
          metric: 'pages',
          note: 'Wrote two pages.',
          note_id: null,
          source: 'voice',
          created_at: null,
        },
      ],
      summary: goalWire(),
    });
    const api = new PolestarApi(client());

    const detail = await api.getGoal('goal_1');

    expect(detail.goal.title).toBe('Ship the example project');
    expect(detail.milestones[0]).toMatchObject({ id: 'ms_1', weight: 2, status: 'done' });
    expect(detail.events[0]).toMatchObject({
      id: 'pev_1',
      note: 'Wrote two pages.',
      metric: 'pages',
      source: 'voice',
    });
    expect(detail.summary.progressPct).toBe(50);
    expect(detail.summary.nextMilestone?.title).toBe('Draft the plan');
  });

  it('patches only the supplied fields', async () => {
    const mock = fetchMock(goalWire({ status: 'paused' }));
    const api = new PolestarApi(client());

    await api.updateGoal('goal_1', { status: 'paused' });

    const init = mock.mock.calls[0][1] as RequestInit;
    expect(init.method).toBe('PATCH');
    expect(JSON.parse(String(init.body))).toEqual({ status: 'paused' });
  });

  it('deletes goals and milestones', async () => {
    const mock = fetchOnce(new Response(null, { status: 204 }));
    const api = new PolestarApi(client());

    await expect(api.deleteGoal('goal_1')).resolves.toBeUndefined();
    expect(mock.mock.calls[0][0]).toBe('http://core/v1/polestar/goals/goal_1');
  });

  it('turns a 404 into a CoreError', async () => {
    fetchOnce(
      jsonResponse({ detail: 'not found' }, 404),
    );
    const api = new PolestarApi(client());

    await expect(api.getGoal('goal_missing')).rejects.toMatchObject({
      name: 'CoreError',
      status: 404,
      message: 'not found',
    });
    await expect(api.getGoal('goal_missing')).rejects.toBeInstanceOf(CoreError);
  });
});

describe('PolestarApi milestones and progress', () => {
  it('adds a weighted milestone', async () => {
    const mock = fetchMock(
      {
        id: 'ms_2',
        goal_id: 'goal_1',
        user_id: 'u1',
        title: 'Draft the plan',
        due_date: '2026-11-25',
        status: 'pending',
        weight: 2,
        completed_at: null,
        created_at: null,
        updated_at: null,
      },
      201,
    );
    const api = new PolestarApi(client());

    const milestone = await api.addMilestone('goal_1', {
      title: 'Draft the plan',
      dueDate: '2026-11-25',
      weight: 2,
    });

    const init = mock.mock.calls[0][1] as RequestInit;
    expect(init.method).toBe('POST');
    expect(JSON.parse(String(init.body))).toEqual({
      title: 'Draft the plan',
      due_date: '2026-11-25',
      weight: 2,
    });
    expect(milestone.weight).toBe(2);
  });

  it('completes a milestone with POST and no body', async () => {
    const mock = fetchMock({
      id: 'ms_2',
      goal_id: 'goal_1',
      user_id: 'u1',
      title: 'Draft the plan',
      due_date: null,
      status: 'done',
      weight: 1,
      completed_at: '2026-11-20T00:00:00+00:00',
      created_at: null,
      updated_at: null,
    });
    const api = new PolestarApi(client());

    const milestone = await api.completeMilestone('ms_2');

    const init = mock.mock.calls[0][1] as RequestInit;
    expect(mock.mock.calls[0][0]).toBe(
      'http://core/v1/polestar/milestones/ms_2/complete',
    );
    expect(init.method).toBe('POST');
    expect(milestone.status).toBe('done');
  });

  it('logs progress with the user note and metric', async () => {
    const mock = fetchMock(
      {
        id: 'pev_1',
        goal_id: 'goal_1',
        user_id: 'u1',
        milestone_id: 'ms_1',
        occurred_on: '2026-11-20',
        delta: 2,
        metric: 'pages',
        note: 'Wrote two pages.',
        note_id: null,
        source: 'manual',
        created_at: null,
      },
      201,
    );
    const api = new PolestarApi(client());

    const event = await api.logProgress('goal_1', {
      note: 'Wrote two pages.',
      occurredOn: '2026-11-20',
      milestoneId: 'ms_1',
      delta: 2,
      metric: 'pages',
    });

    const init = mock.mock.calls[0][1] as RequestInit;
    expect(JSON.parse(String(init.body))).toEqual({
      note: 'Wrote two pages.',
      occurred_on: '2026-11-20',
      milestone_id: 'ms_1',
      delta: 2,
      metric: 'pages',
    });
    expect(event.note).toBe('Wrote two pages.');
  });

  it('lists progress newest first and deletes one event', async () => {
    fetchMock({
      events: [
        {
          id: 'pev_1',
          goal_id: 'goal_1',
          user_id: 'u1',
          milestone_id: null,
          occurred_on: '2026-11-20',
          delta: 1,
          metric: null,
          note: 'One.',
          note_id: null,
          source: 'chat',
          created_at: null,
        },
      ],
      count: 1,
    });
    const api = new PolestarApi(client());

    const events = await api.listProgress('goal_1', { limit: 5 });
    expect(events[0].source).toBe('chat');

    const mock = fetchOnce(new Response(null, { status: 204 }));
    vi.stubGlobal('fetch', mock);
    await api.deleteProgress('pev_1');
    expect(mock.mock.calls[0][0]).toBe(
      'http://core/v1/polestar/progress/pev_1',
    );
  });
});

describe('PolestarApi timelines and summary', () => {
  it('normalizes the Plan/Journey timeline', async () => {
    const mock = fetchMock({
      goals: [goalWire()],
      milestones: [
        {
          id: 'ms_1',
          goal_id: 'goal_1',
          user_id: 'u1',
          title: 'Draft the plan',
          due_date: '2026-11-25',
          status: 'pending',
          weight: 1,
          completed_at: null,
          created_at: null,
          updated_at: null,
        },
      ],
      events: [
        {
          id: 'pev_1',
          goal_id: 'goal_1',
          user_id: 'u1',
          milestone_id: null,
          occurred_on: '2026-11-20',
          delta: 1,
          metric: null,
          note: 'One.',
          note_id: null,
          source: 'manual',
          created_at: null,
        },
      ],
    });
    const api = new PolestarApi(client());

    const timeline = await api.getTimeline(true);

    expect(mock.mock.calls[0][0]).toBe(
      'http://core/v1/polestar/timeline?include_achieved=true',
    );
    expect(timeline.goals[0].id).toBe('goal_1');
    expect(timeline.milestones[0].id).toBe('ms_1');
    expect(timeline.events[0].id).toBe('pev_1');
  });

  it('normalizes the compact North Star summary', async () => {
    fetchMock({
      active_goals: 2,
      milestones_due_7d: 1,
      events_7d: 3,
      goals: [
        {
          id: 'goal_1',
          title: 'Ship the example project',
          progress_pct: 50,
          next_milestone: {
            id: 'ms_1',
            goal_id: 'goal_1',
            user_id: 'u1',
            title: 'Draft the plan',
            due_date: '2026-11-25',
            status: 'pending',
            weight: 1,
            completed_at: null,
            created_at: null,
            updated_at: null,
          },
          target_date: '2026-12-01',
        },
      ],
    });
    const api = new PolestarApi(client());

    const summary = await api.getSummary();

    expect(summary).toMatchObject({
      activeGoals: 2,
      milestonesDue7d: 1,
      events7d: 3,
    });
    expect(summary.goals[0].nextMilestone?.title).toBe('Draft the plan');
  });
});
