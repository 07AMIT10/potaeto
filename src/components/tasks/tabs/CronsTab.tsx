'use client';

import { useEffect, useRef, useState } from 'react';
import type { CreateJobInput, JobInfo, JobRunInfo, UpdateJobPatch } from '@/lib/core/types';

export interface CronsTabProps {
  jobs: JobInfo[];
  runs: Record<string, JobRunInfo[]>;
  loading: boolean;
  error: string | null;
  onCreate: (input: CreateJobInput) => Promise<void>;
  onUpdate: (id: string, patch: UpdateJobPatch) => Promise<void>;
  onDelete: (id: string) => Promise<void>;
  onRun: (id: string) => Promise<void>;
  onLoadRuns: (id: string) => Promise<void>;
  onRefresh: () => void;
  /** Optional server-side cron preview; the drawer supplies the core call. */
  onPreview?: (schedule: string, timezone: string) => Promise<string[]>;
  /**
   * Notify the parent shell when the create/edit dialog opens or closes so a
   * nested Escape does not close the whole Executive Center.
   */
  onNestedDialogChange?: (open: boolean) => void;
}

const TEMPLATES: Record<string, { label: string; workflow: Record<string, unknown> }> = {
  noop: {
    label: 'No-op (connection test)',
    workflow: { steps: [{ type: 'noop' }] },
  },
  notify: {
    label: 'Notify',
    workflow: {
      steps: [{ type: 'notify', text: 'Scheduled reminder', channel: 'system' }],
    },
  },
  llm: {
    label: 'LLM prompt',
    workflow: {
      steps: [{ type: 'llm', prompt: "Summarize today's priorities in three bullets." }],
    },
  },
  memory_add: {
    label: 'Add memory',
    workflow: {
      steps: [{ type: 'memory_add', content: 'Scheduled note', scope: 'global' }],
    },
  },
  tool: {
    label: 'Tool call',
    workflow: {
      steps: [
        { type: 'tool', tool: 'memory_search', arguments: { query: 'recent notes' } },
      ],
    },
  },
};

const DEFAULT_TEMPLATE = 'noop';

type DialogState = { mode: 'create' } | { mode: 'edit'; job: JobInfo } | null;

function templateJson(key: string): string {
  return JSON.stringify(TEMPLATES[key]?.workflow ?? TEMPLATES[DEFAULT_TEMPLATE].workflow, null, 2);
}

function formatWhen(value: string | null | undefined): string {
  if (!value) return '—';
  const normalized = value.includes('T') ? value : `${value.replace(' ', 'T')}Z`;
  const parsed = new Date(normalized);
  if (Number.isNaN(parsed.getTime())) return value;
  return parsed.toLocaleString();
}

function statusClass(status: string | null | undefined): string {
  switch (status) {
    case 'success':
      return 'bg-emerald-500/10 text-emerald-700 dark:text-emerald-300 border-emerald-500/30';
    case 'error':
      return 'bg-rose-500/10 text-rose-700 dark:text-rose-300 border-rose-500/30';
    case 'running':
      return 'bg-blue-500/10 text-blue-700 dark:text-blue-300 border-blue-500/30';
    default:
      return 'bg-black/5 dark:bg-white/10 text-[var(--muted)] border-[var(--card-border)]';
  }
}

export function CronsTab({
  jobs,
  runs,
  loading,
  error,
  onCreate,
  onUpdate,
  onDelete,
  onRun,
  onLoadRuns,
  onRefresh,
  onPreview,
  onNestedDialogChange,
}: CronsTabProps) {
  const [expandedJobId, setExpandedJobId] = useState<string | null>(null);
  const [historyErrors, setHistoryErrors] = useState<Record<string, string | null>>({});
  const [dialog, setDialog] = useState<DialogState>(null);
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null);
  const [pendingJobId, setPendingJobId] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);

  const dialogRootRef = useRef<HTMLDivElement | null>(null);
  const nameInputRef = useRef<HTMLInputElement | null>(null);
  const restoreFocusRef = useRef<HTMLElement | null>(null);

  const [name, setName] = useState('');
  const [schedule, setSchedule] = useState('0 8 * * *');
  const [timezone, setTimezone] = useState('UTC');
  const [template, setTemplate] = useState(DEFAULT_TEMPLATE);
  const [workflowText, setWorkflowText] = useState(templateJson(DEFAULT_TEMPLATE));
  const [formError, setFormError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [preview, setPreview] = useState<string[] | null>(null);
  const [previewError, setPreviewError] = useState<string | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);

  // Let the drawer know a nested dialog owns Escape/focus while it is open.
  useEffect(() => {
    onNestedDialogChange?.(dialog !== null);
  }, [dialog, onNestedDialogChange]);

  useEffect(() => () => onNestedDialogChange?.(false), [onNestedDialogChange]);

  // Move focus into the dialog and restore it to the trigger when closed.
  useEffect(() => {
    if (!dialog) {
      const target = restoreFocusRef.current;
      restoreFocusRef.current = null;
      target?.focus?.();
      return;
    }
    nameInputRef.current?.focus();
  }, [dialog]);

  const handleDialogKeyDown = (event: React.KeyboardEvent<HTMLDivElement>) => {
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      closeDialog();
      return;
    }
    if (event.key !== 'Tab') return;

    const root = dialogRootRef.current;
    if (!root) return;
    const focusable = Array.from(
      root.querySelectorAll<HTMLElement>(
        'button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), a[href], [tabindex]:not([tabindex="-1"])'
      )
    );
    if (focusable.length === 0) return;
    const first = focusable[0];
    const last = focusable[focusable.length - 1];
    const active = document.activeElement;
    if (event.shiftKey && active === first) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && active === last) {
      event.preventDefault();
      first.focus();
    }
  };

  const openCreate = () => {
    restoreFocusRef.current = document.activeElement as HTMLElement | null;
    setDialog({ mode: 'create' });
    setName('');
    setSchedule('0 8 * * *');
    setTimezone('UTC');
    setTemplate(DEFAULT_TEMPLATE);
    setWorkflowText(templateJson(DEFAULT_TEMPLATE));
    setFormError(null);
    setPreview(null);
    setPreviewError(null);
  };

  const openEdit = (job: JobInfo) => {
    restoreFocusRef.current = document.activeElement as HTMLElement | null;
    setDialog({ mode: 'edit', job });
    setName(job.name);
    setSchedule(job.schedule ?? '');
    setTimezone(job.timezone ?? 'UTC');
    setTemplate('custom');
    setWorkflowText(JSON.stringify(job.workflow ?? {}, null, 2));
    setFormError(null);
    setPreview(null);
    setPreviewError(null);
  };

  const closeDialog = () => {
    setDialog(null);
    setFormError(null);
    setPreview(null);
    setPreviewError(null);
  };

  const handleTemplateChange = (key: string) => {
    setTemplate(key);
    if (TEMPLATES[key]) {
      setWorkflowText(templateJson(key));
    }
  };

  const handlePreview = async () => {
    if (!onPreview) return;
    setPreviewLoading(true);
    setPreviewError(null);
    try {
      setPreview(await onPreview(schedule.trim(), timezone.trim()));
    } catch (err) {
      setPreview(null);
      setPreviewError(err instanceof Error ? err.message : 'Could not preview this schedule');
    } finally {
      setPreviewLoading(false);
    }
  };

  const handleSubmit = async (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!dialog) return;
    if (!name.trim()) {
      setFormError('Name is required.');
      return;
    }
    if (!schedule.trim()) {
      setFormError('A 5-field cron schedule is required.');
      return;
    }
    let workflow: Record<string, unknown>;
    try {
      const parsed: unknown = JSON.parse(workflowText);
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
        throw new Error('the workflow must be a JSON object');
      }
      workflow = parsed as Record<string, unknown>;
    } catch (err) {
      setFormError(
        `Workflow JSON is invalid: ${err instanceof Error ? err.message : 'parse error'}`
      );
      return;
    }

    setSaving(true);
    setFormError(null);
    try {
      if (dialog.mode === 'create') {
        await onCreate({
          name: name.trim(),
          schedule: schedule.trim(),
          timezone: timezone.trim() || 'UTC',
          workflow,
          enabled: true,
        });
      } else {
        await onUpdate(dialog.job.id, {
          name: name.trim(),
          schedule: schedule.trim(),
          timezone: timezone.trim() || 'UTC',
          workflow,
        });
      }
      closeDialog();
    } catch (err) {
      setFormError(err instanceof Error ? err.message : 'Saving the job failed');
    } finally {
      setSaving(false);
    }
  };

  /**
   * Enter in the form must never create a job with whatever schedule happens
   * to be in the input. Only an explicit submit control saves; text fields
   * and selects swallow Enter so the user can finish editing first.
   */
  const handleFormKeyDown = (event: React.KeyboardEvent<HTMLFormElement>) => {
    if (event.key !== 'Enter') return;
    const target = event.target as HTMLElement | null;
    if (!target) return;
    // Let the workflow editor insert newlines normally.
    if (target instanceof HTMLTextAreaElement) return;
    // The explicit Save/Create control owns submission.
    if (target instanceof HTMLButtonElement) return;
    if (target instanceof HTMLInputElement || target instanceof HTMLSelectElement) {
      event.preventDefault();
    }
  };

  const handleToggle = async (job: JobInfo) => {
    setActionError(null);
    setPendingJobId(job.id);
    try {
      await onUpdate(job.id, { enabled: !job.enabled });
    } catch (err) {
      setActionError(err instanceof Error ? err.message : 'Could not update the job');
    } finally {
      setPendingJobId(null);
    }
  };

  const handleRun = async (job: JobInfo) => {
    setActionError(null);
    setPendingJobId(job.id);
    try {
      await onRun(job.id);
      if (expandedJobId === job.id) {
        await onLoadRuns(job.id);
      }
    } catch (err) {
      setActionError(err instanceof Error ? err.message : 'Could not start the job');
    } finally {
      setPendingJobId(null);
    }
  };

  const handleToggleHistory = async (job: JobInfo) => {
    if (expandedJobId === job.id) {
      setExpandedJobId(null);
      return;
    }
    setExpandedJobId(job.id);
    setActionError(null);
    setHistoryErrors((prev) => ({ ...prev, [job.id]: null }));
    try {
      await onLoadRuns(job.id);
      setHistoryErrors((prev) => ({ ...prev, [job.id]: null }));
    } catch (err) {
      const message = err instanceof Error ? err.message : 'Could not load run history';
      setActionError(message);
      setHistoryErrors((prev) => ({ ...prev, [job.id]: message }));
    }
  };

  const handleDelete = async (job: JobInfo) => {
    setActionError(null);
    setPendingJobId(job.id);
    try {
      await onDelete(job.id);
      setConfirmDeleteId(null);
      if (expandedJobId === job.id) setExpandedJobId(null);
    } catch (err) {
      setActionError(err instanceof Error ? err.message : 'Could not delete the job');
    } finally {
      setPendingJobId(null);
    }
  };

  return (
    <div className="space-y-4 animate-fade-in" data-testid="crons-tab-content">
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-2">
        <div>
          <h3 className="text-sm font-bold text-[var(--foreground)] flex items-center gap-2">
            <span>⏰</span> Crons &amp; Timers
          </h3>
          <p className="text-xs text-[var(--muted)]">
            Scheduled workflows run on the core with durable run history.
          </p>
        </div>
        <div className="flex items-center gap-2">
          <button
            type="button"
            data-testid="crons-refresh-btn"
            onClick={onRefresh}
            disabled={loading}
            className="text-xs text-potato-600 dark:text-potato-400 hover:underline"
          >
            {loading ? 'Refreshing…' : 'Refresh'}
          </button>
          <button
            type="button"
            onClick={openCreate}
            className="btn-primary text-xs px-3 py-1.5"
          >
            New job
          </button>
        </div>
      </div>

      {error && (
        <div
          role="alert"
          data-testid="crons-error"
          className="card p-3 text-xs border border-rose-300 dark:border-rose-900 bg-rose-500/10 text-rose-700 dark:text-rose-300"
        >
          ⚠️ {error}
        </div>
      )}

      {actionError && (
        <div
          role="alert"
          data-testid="crons-action-error"
          className="card p-3 text-xs border border-rose-300 dark:border-rose-900 bg-rose-500/10 text-rose-700 dark:text-rose-300"
        >
          ⚠️ {actionError}
        </div>
      )}

      {loading && jobs.length === 0 && (
        <div className="card p-4 text-center text-xs text-[var(--muted)]">
          Loading scheduled jobs…
        </div>
      )}

      {!loading && !error && jobs.length === 0 && (
        <div className="card p-5 text-center space-y-3" data-testid="crons-empty">
          <p className="text-sm font-medium text-[var(--foreground)]">No scheduled jobs</p>
          <p className="text-xs text-[var(--muted)]">
            Create a cron job to run a workflow on a schedule.
          </p>
          <button type="button" onClick={openCreate} className="btn-primary text-xs px-3 py-1.5">
            Create job
          </button>
        </div>
      )}

      <div className="space-y-3 max-h-[60dvh] overflow-y-auto overscroll-contain">
        {jobs.map((job) => {
          const isExpanded = expandedJobId === job.id;
          const jobRuns = runs[job.id];
          const historyError = historyErrors[job.id];
          const isPending = pendingJobId === job.id;
          const isPendingDelete = confirmDeleteId === job.id;

          return (
            <article
              key={job.id}
              data-testid={`job-${job.id}`}
              aria-busy={isPending}
              className="card p-3.5 space-y-2.5 border border-[var(--card-border)]"
            >
              <div className="flex items-start justify-between gap-3">
                <div className="min-w-0">
                  <div className="flex flex-wrap items-center gap-2">
                    <h4 className="font-semibold text-sm text-[var(--foreground)] break-words">
                      {job.name}
                    </h4>
                    <span
                      data-testid={`job-state-${job.id}`}
                      className={`inline-flex items-center px-2 py-0.5 rounded text-[10px] font-semibold border ${
                        job.enabled
                          ? 'bg-emerald-500/10 text-emerald-700 dark:text-emerald-300 border-emerald-500/30'
                          : 'bg-black/5 dark:bg-white/10 text-[var(--muted)] border-[var(--card-border)]'
                      }`}
                    >
                      {job.enabled ? 'Enabled' : 'Disabled'}
                    </span>
                    {job.lastRunStatus && (
                      <span
                        data-testid={`job-last-status-${job.id}`}
                        className={`inline-flex items-center px-2 py-0.5 rounded text-[10px] font-semibold border ${statusClass(
                          job.lastRunStatus
                        )}`}
                      >
                        Last: {job.lastRunStatus}
                      </span>
                    )}
                  </div>
                  <p className="text-[11px] font-mono text-[var(--muted)] mt-1 break-all">
                    {job.schedule ?? 'no schedule'} · {job.timezone ?? 'UTC'}
                  </p>
                </div>
                <button
                  type="button"
                  role="switch"
                  aria-checked={job.enabled}
                  aria-label={`${job.name}: ${job.enabled ? 'enabled' : 'disabled'}`}
                  data-testid={`job-toggle-${job.id}`}
                  onClick={() => void handleToggle(job)}
                  disabled={isPending}
                  className="inline-flex h-11 w-11 shrink-0 touch-manipulation items-center justify-center rounded-full focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-potato-500 disabled:cursor-not-allowed disabled:opacity-50"
                >
                  <span
                    aria-hidden="true"
                    data-testid={`job-toggle-track-${job.id}`}
                    className={`relative block h-5 w-10 rounded-full transition-colors ${
                      job.enabled ? 'bg-potato-500' : 'bg-black/20 dark:bg-white/20'
                    }`}
                  >
                    <span
                      className={`absolute top-0.5 w-4 h-4 rounded-full bg-white shadow transition-all ${
                        job.enabled ? 'left-5' : 'left-0.5'
                      }`}
                    />
                  </span>
                </button>
              </div>

              <div className="grid grid-cols-1 sm:grid-cols-2 gap-1 text-[11px] text-[var(--muted)]">
                <div>
                  Next run:{' '}
                  <span className="font-mono text-[var(--foreground)]">
                    {job.enabled ? formatWhen(job.nextRun) : 'paused'}
                  </span>
                </div>
                <div>
                  Last run:{' '}
                  <span className="font-mono text-[var(--foreground)]">
                    {formatWhen(job.lastRun)}
                  </span>
                </div>
              </div>

              {job.lastRunError && (
                <div className="text-[11px] text-rose-700 dark:text-rose-300 break-words">
                  Last error: {job.lastRunError}
                </div>
              )}

              <div className="flex flex-wrap items-center gap-2 pt-1">
                <button
                  type="button"
                  onClick={() => void handleRun(job)}
                  className="btn-primary text-xs px-3 py-1"
                >
                  Run now
                </button>
                <button
                  type="button"
                  data-testid={`job-toggle-action-${job.id}`}
                  onClick={() => void handleToggle(job)}
                  disabled={isPending}
                  className="text-xs px-3 py-1 rounded-lg border border-[var(--card-border)] text-[var(--muted)] hover:text-[var(--foreground)] disabled:cursor-not-allowed disabled:opacity-50"
                >
                  {job.enabled ? 'Disable' : 'Enable'}
                </button>
                <button
                  type="button"
                  onClick={() => openEdit(job)}
                  className="text-xs px-3 py-1 rounded-lg border border-[var(--card-border)] text-[var(--muted)] hover:text-[var(--foreground)]"
                >
                  Edit
                </button>
                <button
                  type="button"
                  aria-expanded={isExpanded}
                  aria-controls={`job-runs-${job.id}`}
                  onClick={() => void handleToggleHistory(job)}
                  className="text-xs px-3 py-1 rounded-lg border border-[var(--card-border)] text-[var(--muted)] hover:text-[var(--foreground)]"
                >
                  History
                </button>
                {isPendingDelete ? (
                  <>
                    <button
                      type="button"
                      onClick={() => void handleDelete(job)}
                      className="text-xs px-3 py-1 rounded-lg bg-rose-600 text-white"
                    >
                      Confirm delete
                    </button>
                    <button
                      type="button"
                      onClick={() => setConfirmDeleteId(null)}
                      className="text-xs px-3 py-1 rounded-lg border border-[var(--card-border)] text-[var(--muted)]"
                    >
                      Cancel
                    </button>
                  </>
                ) : (
                  <button
                    type="button"
                    onClick={() => setConfirmDeleteId(job.id)}
                    className="text-xs px-3 py-1 rounded-lg border border-rose-300 dark:border-rose-900 text-rose-700 dark:text-rose-300"
                  >
                    Delete
                  </button>
                )}
              </div>

              {isExpanded && (
                <div
                  id={`job-runs-${job.id}`}
                  data-testid={`job-runs-${job.id}`}
                  className="border-t border-[var(--card-border)] pt-2 space-y-2 max-h-[40dvh] overflow-y-auto"
                >
                  <div className="text-[10px] uppercase tracking-wider text-[var(--muted)]">
                    Run history
                  </div>
                  {historyError ? (
                    <div
                      role="alert"
                      data-testid={`job-runs-error-${job.id}`}
                      className="text-xs text-rose-700 dark:text-rose-300 break-words"
                    >
                      ⚠️ Run history unavailable: {historyError}
                    </div>
                  ) : jobRuns === undefined ? (
                    <div className="text-xs text-[var(--muted)]">Loading run history…</div>
                  ) : jobRuns.length === 0 ? (
                    <div className="text-xs text-[var(--muted)]">No runs recorded yet.</div>
                  ) : (
                    jobRuns.map((run) => (
                      <div
                        key={run.id}
                        className="rounded-lg border border-[var(--card-border)] p-2 space-y-1 text-[11px]"
                      >
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <span
                            className={`inline-flex items-center px-1.5 py-0.5 rounded text-[10px] font-semibold border ${statusClass(
                              run.status
                            )}`}
                          >
                            {run.status}
                          </span>
                          <span className="font-mono text-[10px] text-[var(--muted)]">
                            {formatWhen(run.startedAt)} → {formatWhen(run.finishedAt)}
                          </span>
                        </div>
                        {run.output && (
                          <pre className="font-mono bg-black/5 dark:bg-black/30 p-2 rounded overflow-x-auto whitespace-pre-wrap break-words">
                            {run.output}
                          </pre>
                        )}
                        {run.error && (
                          <p className="text-rose-700 dark:text-rose-300 break-words">
                            {run.error}
                          </p>
                        )}
                      </div>
                    ))
                  )}
                </div>
              )}
            </article>
          );
        })}
      </div>

      {dialog && (
        <div
          className="fixed inset-0 z-50 flex items-end sm:items-center justify-center bg-black/50 p-2 sm:p-4"
          onClick={(event) => {
            if (event.target === event.currentTarget) closeDialog();
          }}
          onKeyDown={handleDialogKeyDown}
        >
          <div
            ref={dialogRootRef}
            role="dialog"
            aria-modal="true"
            aria-label={dialog.mode === 'create' ? 'New cron job' : 'Edit cron job'}
            className="w-full max-w-lg bg-[var(--card)] text-[var(--foreground)] rounded-2xl shadow-xl border border-[var(--card-border)] flex flex-col max-h-[85dvh]"
          >
            <div className="flex items-center justify-between px-4 py-3 border-b border-[var(--card-border)]">
              <h4 className="text-sm font-bold">
                {dialog.mode === 'create' ? 'New cron job' : `Edit ${dialog.job.name}`}
              </h4>
              <button
                type="button"
                onClick={closeDialog}
                aria-label="Close cron dialog"
                className="btn-ghost p-1.5 rounded-lg text-[var(--muted)]"
              >
                ✕
              </button>
            </div>

            <form
              onSubmit={(event) => void handleSubmit(event)}
              onKeyDown={handleFormKeyDown}
              className="flex flex-col min-h-0"
            >
              <div className="px-4 py-3 space-y-3 overflow-y-auto max-h-[60dvh]">
                {formError && (
                  <div
                    role="alert"
                    data-testid="cron-form-error"
                    className="card p-2.5 text-xs border border-rose-300 dark:border-rose-900 bg-rose-500/10 text-rose-700 dark:text-rose-300"
                  >
                    ⚠️ {formError}
                  </div>
                )}

                <div>
                  <label htmlFor="cron-name" className="block text-xs font-medium mb-1">
                    Name
                  </label>
                  <input
                    id="cron-name"
                    ref={nameInputRef}
                    value={name}
                    onChange={(event) => setName(event.target.value)}
                    placeholder="Morning digest"
                    className="w-full text-sm px-3 py-2 rounded-lg bg-[var(--background)] border border-[var(--card-border)]"
                  />
                </div>

                <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                  <div>
                    <label htmlFor="cron-schedule" className="block text-xs font-medium mb-1">
                      Cron schedule (5 fields)
                    </label>
                    <input
                      id="cron-schedule"
                      value={schedule}
                      onChange={(event) => setSchedule(event.target.value)}
                      placeholder="0 8 * * *"
                      autoCapitalize="none"
                      autoCorrect="off"
                      spellCheck={false}
                      className="w-full text-sm font-mono px-3 py-2 rounded-lg bg-[var(--background)] border border-[var(--card-border)]"
                    />
                  </div>
                  <div>
                    <label htmlFor="cron-timezone" className="block text-xs font-medium mb-1">
                      Timezone (IANA)
                    </label>
                    <input
                      id="cron-timezone"
                      value={timezone}
                      onChange={(event) => setTimezone(event.target.value)}
                      placeholder="UTC"
                      autoCapitalize="none"
                      autoCorrect="off"
                      spellCheck={false}
                      className="w-full text-sm font-mono px-3 py-2 rounded-lg bg-[var(--background)] border border-[var(--card-border)]"
                    />
                  </div>
                </div>

                {onPreview && (
                  <div className="space-y-1.5">
                    <button
                      type="button"
                      onClick={() => void handlePreview()}
                      disabled={previewLoading}
                      className="text-xs text-potato-600 dark:text-potato-400 hover:underline"
                    >
                      {previewLoading ? 'Previewing…' : 'Preview next runs'}
                    </button>
                    {previewError && (
                      <p className="text-[11px] text-rose-700 dark:text-rose-300">
                        {previewError}
                      </p>
                    )}
                    {preview && preview.length > 0 && (
                      <ul
                        data-testid="cron-preview"
                        className="text-[11px] font-mono text-[var(--muted)] space-y-0.5"
                      >
                        {preview.map((next, index) => (
                          <li key={`${next}-${index}`}>{next}</li>
                        ))}
                      </ul>
                    )}
                  </div>
                )}

                <div>
                  <label htmlFor="cron-template" className="block text-xs font-medium mb-1">
                    Workflow template
                  </label>
                  <select
                    id="cron-template"
                    value={template}
                    onChange={(event) => handleTemplateChange(event.target.value)}
                    className="w-full text-sm px-3 py-2 rounded-lg bg-[var(--background)] border border-[var(--card-border)]"
                  >
                    {template === 'custom' && <option value="custom">Custom JSON</option>}
                    {Object.entries(TEMPLATES).map(([key, value]) => (
                      <option key={key} value={key}>
                        {value.label}
                      </option>
                    ))}
                  </select>
                </div>

                <div>
                  <label htmlFor="cron-workflow" className="block text-xs font-medium mb-1">
                    Workflow JSON
                  </label>
                  <textarea
                    id="cron-workflow"
                    value={workflowText}
                    onChange={(event) => {
                      setWorkflowText(event.target.value);
                      setTemplate('custom');
                    }}
                    rows={8}
                    autoCapitalize="none"
                    autoCorrect="off"
                    spellCheck={false}
                    className="w-full text-[11px] font-mono px-3 py-2 rounded-lg bg-[var(--background)] border border-[var(--card-border)]"
                  />
                </div>
              </div>

              <div className="flex items-center justify-end gap-2 px-4 py-3 border-t border-[var(--card-border)] pb-[max(0.75rem,env(safe-area-inset-bottom,0.75rem))]">
                <button
                  type="button"
                  onClick={closeDialog}
                  className="text-xs px-3 py-1.5 rounded-lg border border-[var(--card-border)] text-[var(--muted)]"
                >
                  Cancel
                </button>
                <button
                  type="submit"
                  disabled={saving}
                  className="btn-primary text-xs px-3.5 py-1.5"
                >
                  {saving
                    ? 'Saving…'
                    : dialog.mode === 'create'
                      ? 'Create job'
                      : 'Save changes'}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}
    </div>
  );
}
