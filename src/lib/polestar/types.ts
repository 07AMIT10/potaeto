/**
 * Domain types for Polestar, the user's life-goals layer.
 *
 * The core speaks snake_case; `PolestarApi` normalizes wire rows into these
 * camelCase shapes. Keep this module free of React and fetch so components,
 * pages, and tests can share it.
 */

export type GoalHorizon =
  | 'life'
  | '10y'
  | '5y'
  | '3y'
  | '1y'
  | 'quarter'
  | 'custom';

export type GoalStatus = 'active' | 'paused' | 'achieved' | 'abandoned';

export type MilestoneStatus = 'pending' | 'done' | 'missed' | 'cancelled';

export type ProgressSource = 'voice' | 'chat' | 'manual' | 'derived';

export interface Goal {
  id: string;
  userId: string;
  title: string;
  why: string;
  horizon: GoalHorizon;
  status: GoalStatus;
  startDate: string | null;
  targetDate: string | null;
  achievedAt: string | null;
  parentId: string | null;
  color: string | null;
  icon: string | null;
  createdAt: string | null;
  updatedAt: string | null;
}

export interface Milestone {
  id: string;
  goalId: string;
  userId: string;
  title: string;
  dueDate: string | null;
  status: MilestoneStatus;
  weight: number;
  completedAt: string | null;
  createdAt: string | null;
  updatedAt: string | null;
}

export interface ProgressEvent {
  id: string;
  goalId: string;
  userId: string;
  milestoneId: string | null;
  occurredOn: string;
  delta: number;
  metric: string | null;
  note: string;
  noteId: string | null;
  source: ProgressSource;
  createdAt: string | null;
}

export interface GoalSummary extends Goal {
  progressPct: number;
  milestoneTotal: number;
  milestoneDone: number;
  eventCount: number;
  lastEventOn: string | null;
  daysRemaining: number | null;
  nextMilestone: Milestone | null;
}

export interface GoalDetail {
  goal: Goal;
  milestones: Milestone[];
  events: ProgressEvent[];
  summary: GoalSummary;
}

export interface Timeline {
  goals: GoalSummary[];
  milestones: Milestone[];
  events: ProgressEvent[];
}

/** Compact row used by the home/North Star card. */
export interface NorthStarGoal {
  id: string;
  title: string;
  progressPct: number;
  nextMilestone: Milestone | null;
  targetDate: string | null;
}

export interface PolestarSummary {
  activeGoals: number;
  milestonesDue7d: number;
  events7d: number;
  goals: NorthStarGoal[];
}

export interface GoalInput {
  title: string;
  why?: string;
  horizon?: GoalHorizon;
  startDate?: string | null;
  targetDate?: string | null;
  parentId?: string | null;
  color?: string | null;
  icon?: string | null;
}

export interface GoalPatch {
  title?: string;
  why?: string;
  horizon?: GoalHorizon;
  status?: GoalStatus;
  startDate?: string | null;
  targetDate?: string | null;
  parentId?: string | null;
  color?: string | null;
  icon?: string | null;
}

export interface MilestoneInput {
  title: string;
  dueDate?: string | null;
  weight?: number;
}

export interface MilestonePatch {
  title?: string;
  dueDate?: string | null;
  weight?: number;
  status?: MilestoneStatus;
}

export interface ProgressInput {
  note: string;
  occurredOn?: string | null;
  milestoneId?: string | null;
  delta?: number;
  metric?: string | null;
  source?: ProgressSource;
}

export interface ListGoalsParams {
  status?: GoalStatus | 'all';
  horizon?: GoalHorizon;
  includeAchieved?: boolean;
  limit?: number;
  offset?: number;
}
