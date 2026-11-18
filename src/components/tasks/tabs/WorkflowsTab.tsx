'use client';

import type { WorkflowInfo } from '@/lib/core/types';
import type { ExecutionState } from './types';

export interface WorkflowsTabProps {
  workflows: WorkflowInfo[];
  states: Record<string, ExecutionState>;
  loading: boolean;
  error: string | null;
  onExecute: (id: string) => void;
  onCancel: (id: string) => void;
}

export function WorkflowsTab({
  workflows,
  states,
  loading,
  error,
  onExecute,
  onCancel,
}: WorkflowsTabProps) {
  return (
    <div className="space-y-4 animate-fade-in" data-testid="workflows-tab-content">
      <div className="text-xs text-[var(--muted)]">
        Execute autonomous executive pipelines on demand. Each workflow runs with durable audit logging.
      </div>

      {error && (
        <div
          role="alert"
          data-testid="workflows-error"
          className="card p-3 text-xs border border-rose-300 dark:border-rose-900 bg-rose-500/10 text-rose-700 dark:text-rose-300"
        >
          ⚠️ {error}
        </div>
      )}

      {loading && (
        <div className="card p-4 text-center text-xs text-[var(--muted)]">
          Loading workflow catalog…
        </div>
      )}

      {!loading && !error && workflows.length === 0 && (
        <div
          className="card p-4 text-center text-xs text-[var(--muted)]"
          data-testid="workflows-empty"
        >
          No workflows are registered on the core.
        </div>
      )}

      <div className="space-y-3">
        {workflows.map((wf) => {
          const state = states[wf.id] || { status: 'idle' };
          const isRunning = state.status === 'running';

          return (
            <div
              key={wf.id}
              className="card p-4 space-y-3 border border-[var(--card-border)] hover:border-potato-400/50 transition-colors"
              data-testid={`workflow-card-${wf.id}`}
            >
              <div className="flex items-start justify-between gap-3">
                <div className="flex items-start gap-3">
                  <span className="text-2xl shrink-0 p-2 rounded-xl bg-potato-500/10">
                    {wf.icon}
                  </span>
                  <div>
                    <h4 className="font-semibold text-sm text-[var(--foreground)]">
                      {wf.name}
                    </h4>
                    <p className="text-xs text-[var(--muted)] mt-0.5">
                      {wf.description}
                    </p>
                  </div>
                </div>

                <button
                  type="button"
                  data-testid={`workflow-btn-${wf.id}`}
                  disabled={isRunning}
                  onClick={() => onExecute(wf.id)}
                  className="btn-primary text-xs px-3.5 py-1.5 shrink-0"
                >
                  {isRunning ? (
                    <>
                      <svg
                        className="w-3.5 h-3.5 animate-spin"
                        fill="none"
                        stroke="currentColor"
                        viewBox="0 0 24 24"
                      >
                        <path
                          strokeLinecap="round"
                          strokeLinejoin="round"
                          strokeWidth={2}
                          d="M4 4v5h.582m15.356 2A8.001 8.001 0 004.582 9m0 0H9m11 11v-5h-.581m0 0a8.003 8.003 0 01-15.357-2m15.357 2H15"
                        />
                      </svg>
                      Running...
                    </>
                  ) : (
                    'Execute'
                  )}
                </button>
              </div>

              {isRunning && (
                <button
                  type="button"
                  data-testid={`workflow-cancel-${wf.id}`}
                  onClick={() => onCancel(wf.id)}
                  className="text-xs px-3 py-1 rounded-lg border border-[var(--card-border)] text-[var(--muted)] hover:text-[var(--foreground)]"
                >
                  Cancel
                </button>
              )}

              {/* Real-time execution status feedback */}
              {state.status === 'completed' && (
                <div
                  className="p-3 rounded-xl bg-emerald-500/10 border border-emerald-500/20 text-xs space-y-1 animate-fade-in"
                  data-testid={`workflow-result-${wf.id}`}
                >
                  <div className="flex items-center justify-between text-emerald-800 dark:text-emerald-300 font-semibold">
                    <span className="flex items-center gap-1">
                      ✓ Completed
                    </span>
                    {state.timestamp && (
                      <span className="text-[10px] font-mono text-[var(--muted)]">
                        {new Date(state.timestamp).toLocaleTimeString()}
                      </span>
                    )}
                  </div>
                  {state.summary && (
                    <p className="text-[var(--foreground)] text-xs mt-1">
                      {state.summary}
                    </p>
                  )}
                  {state.data && (
                    <pre
                      data-testid={`workflow-data-${wf.id}`}
                      className="text-[11px] font-mono bg-black/5 dark:bg-black/30 p-2 rounded overflow-x-auto whitespace-pre-wrap break-words"
                    >
                      {JSON.stringify(state.data, null, 2)}
                    </pre>
                  )}
                </div>
              )}

              {state.status === 'cancelled' && (
                <div
                  className="p-3 rounded-xl bg-amber-500/10 border border-amber-500/20 text-xs space-y-1 text-amber-800 dark:text-amber-300 animate-fade-in"
                  data-testid={`workflow-cancelled-${wf.id}`}
                >
                  <div className="font-semibold">Cancelled</div>
                  <p>{state.error || 'Cancelled by user.'}</p>
                </div>
              )}

              {state.status === 'failed' && (
                <div
                  className="p-3 rounded-xl bg-rose-500/10 border border-rose-500/20 text-xs space-y-1 text-rose-700 dark:text-rose-300 animate-fade-in"
                  data-testid={`workflow-error-${wf.id}`}
                >
                  <div className="font-semibold">⚠️ Execution Failed</div>
                  <p>{state.error || 'Unknown error during execution.'}</p>
                </div>
              )}
            </div>
          );
        })}
      </div>
    </div>
  );
}
