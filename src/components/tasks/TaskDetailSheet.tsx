'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import type { CoreClient } from '@/lib/core/client';
import type {
  TaskArtifact,
  TaskArtifactContent,
  TaskDetail,
  TaskSummary,
} from '@/lib/core/types';
import {
  canCancelTask,
  formatTaskAge,
  formatTaskUsage,
  isTaskLive,
  taskDisplayName,
  taskSegment,
  taskStatusChipClass,
  taskStatusDotClass,
  taskStatusLabel,
  taskStepDuration,
} from './taskFormat';

export interface TaskDetailSheetProps {
  isOpen: boolean;
  taskId: string | null;
  /** Row data shown immediately while the detail request is in flight. */
  summary?: TaskSummary | null;
  client: CoreClient;
  onClose: () => void;
  /** Called after a mutation so the parent can refresh the list. */
  onChanged?: () => void;
  /** Lets the Executive Center keep its own Escape/focus while this is open. */
  onNestedDialogChange?: (open: boolean) => void;
}

function formatBytes(size: number | null | undefined): string {
  if (!size || size < 0) return '0 B';
  if (size < 1024) return `${size} B`;
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`;
  return `${(size / (1024 * 1024)).toFixed(1)} MB`;
}

/**
 * Mobile-first task detail surface.
 *
 * `raw markdown in a <pre>` is deliberate for v1: no new renderer dependency,
 * and the reader always sees exactly what the agent stored.
 */
export function TaskDetailSheet(props: TaskDetailSheetProps) {
  if (!props.isOpen || !props.taskId) return null;
  // Keying by task id starts every open with fresh detail/artifact state and
  // avoids a cascading state-reset effect when the row changes.
  return <TaskDetailSheetContent key={props.taskId} {...props} taskId={props.taskId} />;
}

interface TaskDetailSheetContentProps extends TaskDetailSheetProps {
  taskId: string;
}

function TaskDetailSheetContent({
  isOpen,
  taskId,
  summary,
  client,
  onClose,
  onChanged,
  onNestedDialogChange,
}: TaskDetailSheetContentProps) {
  const [detail, setDetail] = useState<TaskDetail | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [cancelling, setCancelling] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);

  const [selectedArtifact, setSelectedArtifact] = useState<TaskArtifact | null>(null);
  const [artifactContent, setArtifactContent] = useState<TaskArtifactContent | null>(null);
  const [artifactBlobUrl, setArtifactBlobUrl] = useState<string | null>(null);
  const [artifactLoading, setArtifactLoading] = useState(false);
  const [artifactError, setArtifactError] = useState<string | null>(null);
  const [copyState, setCopyState] = useState<'idle' | 'copied' | 'error'>('idle');
  const artifactRequestRef = useRef<string | null>(null);
  const artifactBlobUrlRef = useRef<string | null>(null);
  const copyTimeoutRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  /** Revoke the download blob URL; the browser keeps the bytes alive until then. */
  const releaseArtifactBlob = useCallback(() => {
    const url = artifactBlobUrlRef.current;
    artifactBlobUrlRef.current = null;
    setArtifactBlobUrl(null);
    if (!url) return;
    try {
      URL.revokeObjectURL(url);
    } catch {
      // Revoking is best-effort; a failed revoke must not break closing.
    }
  }, []);

  /**
   * Show fetched content and expose it as a blob URL.
   *
   * Download links cannot use the raw artifact URL: the device cookie is
   * `Secure` and is not sent over plain http, so the server returns 401. The
   * bytes here came through the authenticated client.
   */
  const showArtifactContent = useCallback(
    (content: TaskArtifactContent) => {
      setArtifactContent(content);
      releaseArtifactBlob();
      if (
        typeof Blob === 'undefined' ||
        typeof URL === 'undefined' ||
        typeof URL.createObjectURL !== 'function'
      ) {
        return;
      }
      try {
        const url = URL.createObjectURL(
          new Blob([content.content], {
            type: content.mimeType || 'text/markdown',
          })
        );
        artifactBlobUrlRef.current = url;
        setArtifactBlobUrl(url);
      } catch {
        // Keep the inline preview even when blob creation is unavailable.
      }
    },
    [releaseArtifactBlob]
  );

  // Never leave an object URL behind when the sheet closes or the task changes.
  useEffect(() => {
    return () => {
      const url = artifactBlobUrlRef.current;
      artifactBlobUrlRef.current = null;
      if (url) {
        try {
          URL.revokeObjectURL(url);
        } catch {
          // Best-effort cleanup.
        }
      }
      if (copyTimeoutRef.current) clearTimeout(copyTimeoutRef.current);
    };
  }, []);

  /**
   * Copy the previewed markdown to the clipboard.
   *
   * In the Tauri Android WebView an `<a download>` on a `blob:` URL is a no-op:
   * no save dialog and no file lands in Downloads. The authenticated preview
   * already holds the real bytes, so copying them is the reliable path.
   */
  const copyArtifactContent = useCallback(async () => {
    const text = artifactContent?.content;
    if (typeof text !== 'string') return;
    setCopyState('idle');
    try {
      if (typeof navigator === 'undefined' || !navigator.clipboard?.writeText) {
        throw new Error('Clipboard is unavailable');
      }
      await navigator.clipboard.writeText(text);
      setCopyState('copied');
    } catch {
      setCopyState('error');
    }
  }, [artifactContent]);

  useEffect(() => {
    if (copyState === 'idle') return;
    if (copyTimeoutRef.current) clearTimeout(copyTimeoutRef.current);
    copyTimeoutRef.current = setTimeout(() => setCopyState('idle'), 2000);
    return () => {
      if (copyTimeoutRef.current) clearTimeout(copyTimeoutRef.current);
    };
  }, [copyState]);

  const load = useCallback(async () => {
    try {
      const next = await client.getTask(taskId);
      setDetail(next);
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to load task detail');
    } finally {
      setLoading(false);
    }
  }, [client, taskId]);

  // Load on mount; the wrapper remounts this content for a new task id.
  useEffect(() => {
    // The fetch settles asynchronously; the lint rule only sees the setter.
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void load();
  }, [load]);

  // Keep the parent drawer from closing on this sheet's Escape.
  useEffect(() => {
    onNestedDialogChange?.(isOpen);
    return () => onNestedDialogChange?.(false);
  }, [isOpen, onNestedDialogChange]);

  const openArtifact = async (artifact: TaskArtifact) => {
    setSelectedArtifact(artifact);
    setArtifactError(null);
    setCopyState('idle');
    releaseArtifactBlob();
    artifactRequestRef.current = artifact.id;

    if (typeof artifact.content === 'string') {
      showArtifactContent({
        id: artifact.id,
        name: artifact.name,
        mimeType: artifact.mime_type,
        content: artifact.content,
      });
      return;
    }
    if (!taskId) return;

    setArtifactContent(null);
    setArtifactLoading(true);
    try {
      const content = await client.getTaskArtifact(taskId, artifact.id);
      if (artifactRequestRef.current !== artifact.id) return;
      showArtifactContent(content);
    } catch (err) {
      if (artifactRequestRef.current !== artifact.id) return;
      setArtifactError(
        err instanceof Error ? err.message : 'Failed to load artifact content'
      );
    } finally {
      if (artifactRequestRef.current === artifact.id) setArtifactLoading(false);
    }
  };

  const handleCancel = async () => {
    const status = detail?.status ?? summary?.status ?? null;
    if (!taskId || !status || !canCancelTask(status)) return;
    setCancelling(true);
    setActionError(null);
    try {
      await client.cancelTask(taskId);
      onChanged?.();
      await load();
    } catch (err) {
      setActionError(err instanceof Error ? err.message : 'Failed to cancel the task');
    } finally {
      setCancelling(false);
    }
  };

  const currentStatus = detail?.status ?? summary?.status ?? null;
  const name = detail ? taskDisplayName(detail) : summary ? taskDisplayName(summary) : taskId;
  const goal = detail?.goal ?? summary?.goal ?? null;
  const profile = detail?.profile ?? summary?.profile ?? null;
  const title = detail?.title ?? summary?.title ?? null;
  const age = formatTaskAge(
    detail?.started_at ??
      summary?.started_at ??
      detail?.created_at ??
      summary?.created_at
  );
  const live = currentStatus ? isTaskLive(currentStatus) : false;
  const segment = currentStatus ? taskSegment(currentStatus) : 'running';
  const result = detail?.result ?? summary?.result ?? null;
  const steps = detail?.steps ?? [];
  const artifacts = detail?.artifacts ?? [];
  const usageLabel = formatTaskUsage(detail?.usage);
  const cancellable = currentStatus ? canCancelTask(currentStatus) : false;
  const artifactCount = detail
    ? detail.artifacts.length
    : summary?.artifact_count ?? 0;

  return (
    <div
      data-testid="task-detail-overlay"
      className="fixed inset-0 z-40 flex items-end justify-center bg-black/50 p-0 sm:items-center sm:p-4"
      onClick={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <section
        role="dialog"
        aria-modal="true"
        aria-label={`Task detail: ${name}`}
        data-testid="task-detail-sheet"
        onKeyDown={(event) => {
          if (event.key !== 'Escape') return;
          event.preventDefault();
          event.stopPropagation();
          onClose();
        }}
        className="flex max-h-[92dvh] w-full max-w-full min-w-0 flex-col overflow-hidden rounded-t-2xl border border-[var(--card-border)] bg-[var(--card)] text-[var(--foreground)] shadow-xl sm:max-w-lg sm:rounded-2xl"
      >
        <header className="flex shrink-0 items-start justify-between gap-2 border-b border-[var(--card-border)] px-4 py-3">
          <div className="min-w-0 flex-1">
            <h3
              data-testid="task-detail-goal"
              className="break-words text-sm font-bold leading-snug"
            >
              {name}
            </h3>
            {title && title !== name && (
              <p className="mt-0.5 break-words text-[11px] text-[var(--muted)]">{title}</p>
            )}
            <div className="mt-1.5 flex min-w-0 flex-wrap items-center gap-1.5 text-[10px] text-[var(--muted)]">
              <span
                data-testid="task-detail-status"
                className={`inline-flex items-center gap-1 rounded px-1.5 py-0.5 font-semibold ${taskStatusChipClass(currentStatus)}`}
              >
                <span
                  aria-hidden="true"
                  className={`h-1.5 w-1.5 rounded-full ${taskStatusDotClass(currentStatus)}`}
                />
                {currentStatus ? taskStatusLabel(currentStatus) : 'Loading'}
              </span>
              {profile && (
                <span
                  data-testid="task-detail-profile"
                  className="inline-flex items-center rounded-full border border-[var(--card-border)] bg-black/5 px-1.5 py-0.5 font-mono font-semibold text-[var(--foreground)] dark:bg-white/10"
                >
                  {profile}
                </span>
              )}
              {age && <span className="font-mono">{age}</span>}
              <span className="font-mono">
                {artifactCount} {artifactCount === 1 ? 'artifact' : 'artifacts'}
              </span>
              {usageLabel && (
                <span data-testid="task-detail-usage" className="font-mono">
                  {usageLabel}
                </span>
              )}
            </div>
          </div>
          <button
            type="button"
            autoFocus
            data-testid="task-detail-close"
            onClick={onClose}
            aria-label="Close task detail"
            className="btn-ghost shrink-0 rounded-lg p-1.5 text-[var(--muted)] hover:bg-black/5 hover:text-[var(--foreground)] dark:hover:bg-white/5"
          >
            <svg className="h-4 w-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
              <path
                strokeLinecap="round"
                strokeLinejoin="round"
                strokeWidth={2}
                d="M6 18L18 6M6 6l12 12"
              />
            </svg>
          </button>
        </header>

        <div
          data-testid="task-detail-body"
          className="min-h-0 min-w-0 flex-1 space-y-4 overflow-y-auto overflow-x-hidden px-4 py-3 pb-[max(1.5rem,env(safe-area-inset-bottom,1.5rem))]"
        >
          {error && (
            <div
              role="alert"
              data-testid="task-detail-error"
              className="card break-words border border-rose-300 bg-rose-500/10 p-2.5 text-xs text-rose-700 dark:border-rose-900 dark:text-rose-300"
            >
              ⚠️ {error}
            </div>
          )}

          {loading && !detail && (
            <p className="text-xs text-[var(--muted)]">Loading task detail…</p>
          )}

          {segment === 'done' && detail?.error && (
            <div className="card break-words border border-rose-300 bg-rose-500/10 p-2.5 text-xs text-rose-700 dark:border-rose-900 dark:text-rose-300">
              {detail.error}
            </div>
          )}

          {/* Result summary */}
          <section className="space-y-1.5" data-testid="task-result-section">
            <h4 className="text-[10px] font-semibold uppercase tracking-wider text-[var(--muted)]">
              Result
            </h4>
            {result ? (
              <p
                data-testid="task-detail-result"
                className="whitespace-pre-wrap break-words text-xs leading-relaxed text-[var(--foreground)]"
              >
                {result}
              </p>
            ) : (
              <p className="break-words text-xs text-[var(--muted)]">
                {detail
                  ? live
                    ? 'This task has not finished yet; no result is stored.'
                    : 'No result summary was stored.'
                  : 'Loading result…'}
              </p>
            )}
          </section>

          {/* Vertical step timeline */}
          <section className="space-y-2" data-testid="task-timeline">
            <h4 className="text-[10px] font-semibold uppercase tracking-wider text-[var(--muted)]">
              Steps
            </h4>
            {steps.length === 0 ? (
              <p className="text-xs text-[var(--muted)]">
                {detail ? 'No steps were recorded.' : 'Loading timeline…'}
              </p>
            ) : (
              <ol className="ml-2 space-y-3 border-l border-[var(--card-border)] pl-4">
                {steps.map((step) => {
                  const duration = taskStepDuration(step);
                  const stepLabel =
                    step.step_key?.trim() || step.node_id?.trim() || step.id;
                  return (
                    <li
                      key={step.id}
                      data-testid={`task-step-${step.id}`}
                      className="relative min-w-0"
                    >
                      <span
                        aria-hidden="true"
                        className={`absolute -left-[21px] top-1 h-2 w-2 rounded-full ${taskStatusDotClass(step.status)}`}
                      />
                      <div className="flex min-w-0 items-start justify-between gap-2">
                        <span className="min-w-0 flex-1 break-words text-xs font-medium">
                          {stepLabel}
                        </span>
                        <span
                          data-testid={`task-step-status-${step.id}`}
                          className={`shrink-0 rounded px-1.5 py-0.5 text-[10px] font-semibold ${taskStatusChipClass(step.status)}`}
                        >
                          {taskStatusLabel(step.status)}
                        </span>
                      </div>
                      <div className="mt-0.5 flex flex-wrap items-center gap-2 text-[10px] text-[var(--muted)]">
                        {step.subagent_role && (
                          <span className="font-mono">{step.subagent_role}</span>
                        )}
                        {duration && (
                          <span
                            data-testid={`task-step-duration-${step.id}`}
                            className="font-mono"
                          >
                            {duration}
                          </span>
                        )}
                      </div>
                      {step.error && (
                        <p className="mt-1 break-words text-[10px] text-rose-600 dark:text-rose-400">
                          {step.error}
                        </p>
                      )}
                    </li>
                  );
                })}
              </ol>
            )}
          </section>

          {/* Artifacts */}
          <section className="space-y-2" data-testid="task-artifacts">
            <h4 className="text-[10px] font-semibold uppercase tracking-wider text-[var(--muted)]">
              Artifacts
            </h4>
            {artifacts.length === 0 ? (
              <p className="text-xs text-[var(--muted)]">
                {detail ? 'No artifacts were produced.' : 'Loading artifacts…'}
              </p>
            ) : (
              <div className="space-y-1.5">
                {artifacts.map((artifact) => (
                  <button
                    key={artifact.id}
                    type="button"
                    data-testid={`task-artifact-${artifact.id}`}
                    aria-pressed={selectedArtifact?.id === artifact.id}
                    onClick={() => void openArtifact(artifact)}
                    className={`flex w-full min-w-0 items-center justify-between gap-2 rounded-lg border px-2.5 py-2 text-left text-xs transition-colors ${
                      selectedArtifact?.id === artifact.id
                        ? 'border-potato-400 bg-potato-500/10'
                        : 'border-[var(--card-border)] hover:bg-black/[0.03] dark:hover:bg-white/[0.04]'
                    }`}
                  >
                    <span className="min-w-0 flex-1 break-words font-medium">
                      {artifact.name}
                    </span>
                    <span className="shrink-0 font-mono text-[10px] text-[var(--muted)]">
                      {formatBytes(artifact.size_bytes)}
                    </span>
                  </button>
                ))}
              </div>
            )}

            {selectedArtifact && (
              <div
                data-testid="task-artifact-viewer"
                className="mt-2 min-w-0 space-y-1.5 rounded-lg border border-[var(--card-border)] bg-black/[0.02] p-2 dark:bg-white/[0.03]"
              >
                <div className="flex min-w-0 flex-wrap items-center justify-between gap-2">
                  <span className="min-w-0 break-words text-[11px] font-semibold">
                    {selectedArtifact.name}
                  </span>
                  <div className="flex shrink-0 items-center gap-2">
                    <button
                      type="button"
                      data-testid="artifact-copy"
                      onClick={() => void copyArtifactContent()}
                      disabled={!artifactContent}
                      className="rounded-md border border-potato-500/40 bg-potato-500/10 px-2 py-0.5 text-[11px] font-semibold text-potato-700 transition-colors hover:bg-potato-500/20 disabled:opacity-50 dark:text-potato-300"
                    >
                      {copyState === 'copied' ? 'Copied' : 'Copy markdown'}
                    </button>
                    <a
                      data-testid="artifact-download"
                      href={artifactBlobUrl ?? undefined}
                      download={selectedArtifact.name}
                      aria-disabled={artifactBlobUrl ? undefined : true}
                      className={`shrink-0 text-[11px] text-[var(--muted)] underline-offset-2 hover:underline ${
                        artifactBlobUrl ? '' : 'pointer-events-none opacity-50'
                      }`}
                    >
                      Download
                    </a>
                  </div>
                </div>

                {copyState !== 'idle' && (
                  <p
                    role="status"
                    aria-live="polite"
                    data-testid="artifact-copy-status"
                    className={`text-[11px] ${
                      copyState === 'error'
                        ? 'text-rose-600 dark:text-rose-400'
                        : 'text-emerald-600 dark:text-emerald-400'
                    }`}
                  >
                    {copyState === 'copied'
                      ? 'Copied to clipboard.'
                      : 'Could not copy — select the text and copy manually.'}
                  </p>
                )}

                {artifactError && (
                  <p
                    role="alert"
                    data-testid="artifact-error"
                    className="break-words text-[11px] text-rose-600 dark:text-rose-400"
                  >
                    ⚠️ {artifactError}
                  </p>
                )}

                {artifactLoading ? (
                  <p className="text-[11px] text-[var(--muted)]">Loading content…</p>
                ) : artifactContent ? (
                  <pre
                    data-testid="artifact-content"
                    className="max-w-full whitespace-pre-wrap break-words rounded bg-black/5 p-2 font-mono text-[11px] leading-relaxed text-[var(--foreground)] dark:bg-black/30"
                  >
                    {artifactContent.content}
                  </pre>
                ) : null}
              </div>
            )}
          </section>
        </div>

        <footer className="flex shrink-0 items-center justify-between gap-2 border-t border-[var(--card-border)] px-4 py-3">
          <div className="min-w-0">
            {actionError && (
              <p
                role="alert"
                data-testid="task-cancel-error"
                className="break-words text-[11px] text-rose-600 dark:text-rose-400"
              >
                {actionError}
              </p>
            )}
            {!actionError && (
              <span className="text-[10px] font-mono text-[var(--muted)]">
                {artifactCount} {artifactCount === 1 ? 'artifact' : 'artifacts'}
              </span>
            )}
          </div>
          <div className="flex shrink-0 items-center gap-2">
            {cancellable && (
              <button
                type="button"
                data-testid="task-cancel-btn"
                disabled={cancelling}
                onClick={() => void handleCancel()}
                className="rounded-lg border border-rose-200 px-3 py-1.5 text-xs font-semibold text-rose-600 transition-colors hover:bg-rose-50 disabled:opacity-50 dark:border-rose-900 dark:hover:bg-rose-950/40"
              >
                {cancelling ? 'Cancelling…' : 'Cancel task'}
              </button>
            )}
            <button
              type="button"
              data-testid="task-detail-footer-close"
              onClick={onClose}
              className="rounded-lg bg-potato-500 px-3 py-1.5 text-xs font-semibold text-white shadow-sm transition-all hover:bg-potato-600"
            >
              Close
            </button>
          </div>
        </footer>
      </section>
    </div>
  );
}
