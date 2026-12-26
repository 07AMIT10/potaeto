/**
 * Typed Polestar API on top of `CoreClient`.
 *
 * Every call reuses the client's base URL and `credentials: 'include'` so the
 * paired-device cookie authenticates the request. Wire rows are snake_case and
 * are normalized here into the camelCase shapes in `./types`.
 */

import { CoreClient, CoreError } from '@/lib/core/client';
import type {
  Goal,
  GoalDetail,
  GoalHorizon,
  GoalPatch,
  GoalStatus,
  GoalSummary,
  ListGoalsParams,
  Milestone,
  MilestoneInput,
  MilestonePatch,
  MilestoneStatus,
  NorthStarGoal,
  PolestarSummary,
  ProgressEvent,
  ProgressInput,
  ProgressSource,
  Timeline,
} from './types';

type Wire = Record<string, unknown>;

const HORIZONS: readonly GoalHorizon[] = [
  'life',
  '10y',
  '5y',
  '3y',
  '1y',
  'quarter',
  'custom',
];
const GOAL_STATUSES: readonly GoalStatus[] = [
  'active',
  'paused',
  'achieved',
  'abandoned',
];
const MILESTONE_STATUSES: readonly MilestoneStatus[] = [
  'pending',
  'done',
  'missed',
  'cancelled',
];
const PROGRESS_SOURCES: readonly ProgressSource[] = [
  'voice',
  'chat',
  'manual',
  'derived',
];

function isRecord(value: unknown): value is Wire {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function wire(value: unknown): Wire {
  return isRecord(value) ? value : {};
}

function oneOf<T extends string>(value: unknown, choices: readonly T[], fallback: T): T {
  return typeof value === 'string' && (choices as readonly string[]).includes(value)
    ? (value as T)
    : fallback;
}

function str(value: unknown): string | null {
  return typeof value === 'string' && value.trim() ? value : null;
}

function text(value: unknown, fallback = ''): string {
  return typeof value === 'string' ? value : fallback;
}

function num(value: unknown, fallback = 0): number {
  const parsed = typeof value === 'string' ? Number(value) : value;
  return typeof parsed === 'number' && Number.isFinite(parsed) ? parsed : fallback;
}

function integer(value: unknown, fallback = 0): number {
  return Math.trunc(num(value, fallback));
}

function listOf<T>(value: unknown, key: string, normalize: (raw: unknown) => T): T[] {
  const rows = Array.isArray(value) ? value : isRecord(value) && Array.isArray(value[key]) ? value[key] : [];
  return rows.map(normalize);
}

export function normalizeMilestone(raw: unknown): Milestone {
  const row = wire(raw);
  return {
    id: str(row.id) ?? '',
    goalId: str(row.goal_id) ?? '',
    userId: str(row.user_id) ?? '',
    title: text(row.title, 'Untitled milestone'),
    dueDate: str(row.due_date),
    status: oneOf(row.status, MILESTONE_STATUSES, 'pending'),
    weight: num(row.weight, 1),
    completedAt: str(row.completed_at),
    createdAt: str(row.created_at),
    updatedAt: str(row.updated_at),
  };
}

export function normalizeProgressEvent(raw: unknown): ProgressEvent {
  const row = wire(raw);
  return {
    id: str(row.id) ?? '',
    goalId: str(row.goal_id) ?? '',
    userId: str(row.user_id) ?? '',
    milestoneId: str(row.milestone_id),
    occurredOn: text(row.occurred_on),
    delta: num(row.delta, 1),
    metric: str(row.metric),
    note: text(row.note),
    noteId: str(row.note_id),
    source: oneOf(row.source, PROGRESS_SOURCES, 'manual'),
    createdAt: str(row.created_at),
  };
}

export function normalizeGoal(raw: unknown): Goal {
  const row = wire(raw);
  return {
    id: str(row.id) ?? '',
    userId: str(row.user_id) ?? '',
    title: text(row.title, 'Untitled goal'),
    why: text(row.why),
    horizon: oneOf(row.horizon, HORIZONS, '1y'),
    status: oneOf(row.status, GOAL_STATUSES, 'active'),
    startDate: str(row.start_date),
    targetDate: str(row.target_date),
    achievedAt: str(row.achieved_at),
    parentId: str(row.parent_id),
    color: str(row.color),
    icon: str(row.icon),
    createdAt: str(row.created_at),
    updatedAt: str(row.updated_at),
  };
}

export function normalizeGoalSummary(raw: unknown): GoalSummary {
  const row = wire(raw);
  return {
    ...normalizeGoal(row),
    progressPct: num(row.progress_pct),
    milestoneTotal: integer(row.milestone_total),
    milestoneDone: integer(row.milestone_done),
    eventCount: integer(row.event_count),
    lastEventOn: str(row.last_event_on),
    daysRemaining:
      row.days_remaining === null || row.days_remaining === undefined
        ? null
        : integer(row.days_remaining),
    nextMilestone: row.next_milestone ? normalizeMilestone(row.next_milestone) : null,
  };
}

export function normalizeNorthStar(raw: unknown): NorthStarGoal {
  const row = wire(raw);
  return {
    id: str(row.id) ?? '',
    title: text(row.title, 'Untitled goal'),
    progressPct: num(row.progress_pct),
    nextMilestone: row.next_milestone ? normalizeMilestone(row.next_milestone) : null,
    targetDate: str(row.target_date),
  };
}

interface GoalBody {
  [key: string]: unknown;
}

function goalBody(input: GoalPatch | (GoalPatch & { title: string })): GoalBody {
  const body: GoalBody = {};
  if (input.title !== undefined) body.title = input.title;
  if (input.why !== undefined) body.why = input.why;
  if (input.horizon !== undefined) body.horizon = input.horizon;
  if (input.status !== undefined) body.status = input.status;
  if (input.startDate !== undefined) body.start_date = input.startDate;
  if (input.targetDate !== undefined) body.target_date = input.targetDate;
  if (input.parentId !== undefined) body.parent_id = input.parentId;
  if (input.color !== undefined) body.color = input.color;
  if (input.icon !== undefined) body.icon = input.icon;
  return body;
}

function milestoneBody(input: MilestonePatch | MilestoneInput): Wire {
  const body: Wire = {};
  if (input.title !== undefined) body.title = input.title;
  if (input.dueDate !== undefined) body.due_date = input.dueDate;
  if (input.weight !== undefined) body.weight = input.weight;
  if ('status' in input && input.status !== undefined) body.status = input.status;
  return body;
}

function progressBody(input: ProgressInput): Wire {
  const body: Wire = { note: input.note };
  if (input.occurredOn !== undefined) body.occurred_on = input.occurredOn;
  if (input.milestoneId !== undefined) body.milestone_id = input.milestoneId;
  if (input.delta !== undefined) body.delta = input.delta;
  if (input.metric !== undefined) body.metric = input.metric;
  if (input.source !== undefined) body.source = input.source;
  return body;
}

async function errorMessage(response: Response, fallback: string): Promise<string> {
  try {
    const body = (await response.json()) as { detail?: unknown };
    if (typeof body.detail === 'string' && body.detail.trim()) {
      return body.detail;
    }
  } catch {
    // Not JSON: keep the status-based fallback.
  }
  return fallback;
}

async function requestJson<T>(
  client: CoreClient,
  path: string,
  init?: RequestInit,
): Promise<T> {
  const response = await client.fetch(path, init);
  if (!response.ok) {
    throw new CoreError(
      await errorMessage(response, `${path} failed (${response.status})`),
      response.status,
    );
  }
  return (await response.json()) as T;
}

async function deleteRow(client: CoreClient, path: string): Promise<void> {
  const response = await client.fetch(path, { method: 'DELETE' });
  if (!response.ok) {
    throw new CoreError(
      await errorMessage(response, `${path} failed (${response.status})`),
      response.status,
    );
  }
}

export class PolestarApi {
  constructor(private readonly client: CoreClient) {}

  getClient(): CoreClient {
    return this.client;
  }

  /** List goals with derived progress, soonest target first. */
  async listGoals(params: ListGoalsParams = {}): Promise<GoalSummary[]> {
    const query = new URLSearchParams();
    if (params.status) query.set('status', params.status);
    if (params.horizon) query.set('horizon', params.horizon);
    if (params.includeAchieved) query.set('include_achieved', 'true');
    query.set('limit', String(params.limit ?? 100));
    query.set('offset', String(params.offset ?? 0));
    const raw = await requestJson<unknown>(
      this.client,
      `/v1/polestar/goals?${query.toString()}`,
    );
    return listOf(raw, 'goals', normalizeGoalSummary);
  }

  /** Create a goal; the server defaults a missing horizon to one year. */
  async createGoal(input: GoalPatch & { title: string }): Promise<Goal> {
    const raw = await requestJson<unknown>(this.client, '/v1/polestar/goals', {
      method: 'POST',
      body: JSON.stringify(goalBody(input)),
    });
    return normalizeGoal(raw);
  }

  /** Goal detail with milestones, recent events, and the summary block. */
  async getGoal(goalId: string): Promise<GoalDetail> {
    const raw = await requestJson<unknown>(
      this.client,
      `/v1/polestar/goals/${encodeURIComponent(goalId)}`,
    );
    const body = wire(raw);
    const summaryRow = body.summary ? wire(body.summary) : {};
    return {
      goal: normalizeGoal(body.goal ?? raw),
      milestones: listOf(body.milestones, 'milestones', normalizeMilestone),
      events: listOf(body.events, 'events', normalizeProgressEvent),
      summary: normalizeGoalSummary({ ...summaryRow, ...wire(body.goal) }),
    };
  }

  /** Patch the supplied fields only. */
  async updateGoal(goalId: string, patch: GoalPatch): Promise<Goal> {
    const raw = await requestJson<unknown>(
      this.client,
      `/v1/polestar/goals/${encodeURIComponent(goalId)}`,
      {
        method: 'PATCH',
        body: JSON.stringify(goalBody(patch)),
      },
    );
    return normalizeGoal(raw);
  }

  async deleteGoal(goalId: string): Promise<void> {
    await deleteRow(this.client, `/v1/polestar/goals/${encodeURIComponent(goalId)}`);
  }

  /** Add a weighted milestone to a goal. */
  async addMilestone(goalId: string, input: MilestoneInput): Promise<Milestone> {
    const raw = await requestJson<unknown>(
      this.client,
      `/v1/polestar/goals/${encodeURIComponent(goalId)}/milestones`,
      {
        method: 'POST',
        body: JSON.stringify(milestoneBody(input)),
      },
    );
    return normalizeMilestone(raw);
  }

  /** Patch title, due date, weight, or status. */
  async updateMilestone(
    milestoneId: string,
    patch: MilestonePatch,
  ): Promise<Milestone> {
    const raw = await requestJson<unknown>(
      this.client,
      `/v1/polestar/milestones/${encodeURIComponent(milestoneId)}`,
      {
        method: 'PATCH',
        body: JSON.stringify(milestoneBody(patch)),
      },
    );
    return normalizeMilestone(raw);
  }

  /** Mark a milestone done (the core keeps the first completion instant). */
  async completeMilestone(milestoneId: string): Promise<Milestone> {
    const raw = await requestJson<unknown>(
      this.client,
      `/v1/polestar/milestones/${encodeURIComponent(milestoneId)}/complete`,
      { method: 'POST' },
    );
    return normalizeMilestone(raw);
  }

  async deleteMilestone(milestoneId: string): Promise<void> {
    await deleteRow(
      this.client,
      `/v1/polestar/milestones/${encodeURIComponent(milestoneId)}`,
    );
  }

  /** Append a progress event in the user's own words. */
  async logProgress(goalId: string, input: ProgressInput): Promise<ProgressEvent> {
    const raw = await requestJson<unknown>(
      this.client,
      `/v1/polestar/goals/${encodeURIComponent(goalId)}/progress`,
      {
        method: 'POST',
        body: JSON.stringify(progressBody(input)),
      },
    );
    return normalizeProgressEvent(raw);
  }

  /** A goal's ledger, newest first. */
  async listProgress(
    goalId: string,
    params: { limit?: number; offset?: number } = {},
  ): Promise<ProgressEvent[]> {
    const query = new URLSearchParams();
    query.set('limit', String(params.limit ?? 50));
    query.set('offset', String(params.offset ?? 0));
    const raw = await requestJson<unknown>(
      this.client,
      `/v1/polestar/goals/${encodeURIComponent(goalId)}/progress?${query.toString()}`,
    );
    return listOf(raw, 'events', normalizeProgressEvent);
  }

  async deleteProgress(eventId: string): Promise<void> {
    await deleteRow(this.client, `/v1/polestar/progress/${encodeURIComponent(eventId)}`);
  }

  /** Everything the Plan and Journey tabs need in one request. */
  async getTimeline(includeAchieved = false): Promise<Timeline> {
    const query = new URLSearchParams();
    if (includeAchieved) query.set('include_achieved', 'true');
    const suffix = query.toString() ? `?${query.toString()}` : '';
    const raw = await requestJson<unknown>(
      this.client,
      `/v1/polestar/timeline${suffix}`,
    );
    const body = wire(raw);
    return {
      goals: listOf(body.goals, 'goals', normalizeGoalSummary),
      milestones: listOf(body.milestones, 'milestones', normalizeMilestone),
      events: listOf(body.events, 'events', normalizeProgressEvent),
    };
  }

  /** Compact North Star payload for the home card. */
  async getSummary(): Promise<PolestarSummary> {
    const raw = wire(
      await requestJson<unknown>(this.client, '/v1/polestar/summary'),
    );
    return {
      activeGoals: integer(raw.active_goals),
      milestonesDue7d: integer(raw.milestones_due_7d),
      events7d: integer(raw.events_7d),
      goals: listOf(raw.goals, 'goals', normalizeNorthStar),
    };
  }
}
