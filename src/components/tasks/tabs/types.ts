/**
 * Shared types for the Executive Center tab components.
 *
 * `TaskWorkflowDrawer` owns all fetching and state; the tab components are
 * presentational and receive explicit props so they stay easy to test and
 * cannot issue their own core calls.
 */

export type TabKey = 'vitals' | 'workflows' | 'dag' | 'swarms' | 'crons';

export interface ExecutionState {
  status: 'idle' | 'running' | 'completed' | 'failed' | 'cancelled';
  summary?: string;
  timestamp?: string;
  data?: Record<string, unknown>;
  error?: string;
}
