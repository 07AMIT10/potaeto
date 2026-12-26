'use client';

import { useState } from 'react';
import type { PatternInfo } from '@/lib/core/types';

export interface PatternCardProps {
  pattern: PatternInfo;
  onRename: (id: string, name: string) => void | Promise<void>;
  onPause: (id: string, paused: boolean) => void | Promise<void>;
  onMerge: (id: string, otherId: string) => void | Promise<void>;
  onDelete: (id: string) => void | Promise<void>;
  onOpen: (id: string) => void;
  /** Other patterns this one may be merged with. */
  mergeOptions?: PatternInfo[];
  /** Disable the actions while the page is saving a correction. */
  busy?: boolean;
}

const STATUS_CLASS: Record<string, string> = {
  named:
    'bg-potato-100 text-potato-800 dark:bg-potato-950/60 dark:text-potato-300 border-potato-300 dark:border-potato-800',
  paused:
    'bg-stone-100 text-stone-700 dark:bg-stone-900/60 dark:text-stone-300 border-stone-300 dark:border-stone-700',
  ignored:
    'bg-stone-100 text-stone-700 dark:bg-stone-900/60 dark:text-stone-300 border-stone-300 dark:border-stone-700',
};

function relativeTime(ms: number | null): string {
  if (!ms) return 'never';
  const seconds = Math.max(0, Math.round((Date.now() - ms) / 1000));
  if (seconds < 60) return 'just now';
  if (seconds < 3600) return `${Math.round(seconds / 60)}m ago`;
  if (seconds < 86400) return `${Math.round(seconds / 3600)}h ago`;
  return `${Math.round(seconds / 86400)}d ago`;
}

function formatDateTime(ms: number | null): string {
  if (!ms) return 'not yet known';
  return new Date(ms).toLocaleString([], {
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  });
}

export function PatternCard({
  pattern,
  onRename,
  onPause,
  onMerge,
  onDelete,
  onOpen,
  mergeOptions = [],
  busy = false,
}: PatternCardProps) {
  const [renaming, setRenaming] = useState(false);
  const [draftName, setDraftName] = useState(pattern.name ?? '');
  const [merging, setMerging] = useState(false);
  const [mergeTarget, setMergeTarget] = useState('');
  const [confirmingDelete, setConfirmingDelete] = useState(false);

  const displayName = pattern.name ?? 'Untitled pattern';
  const paused = pattern.status === 'paused';
  const ignored = pattern.status === 'ignored';
  const trimmedName = draftName.trim();
  const others = mergeOptions.filter((option) => option.id !== pattern.id);

  return (
    <article className="card p-4 sm:p-5 space-y-3" data-testid={`pattern-${pattern.id}`}>
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0 space-y-1">
          <h3 className="text-sm font-semibold text-[var(--foreground)] truncate">
            <button
              type="button"
              onClick={() => onOpen(pattern.id)}
              className="hover:text-potato-600 dark:hover:text-potato-400 transition-colors text-left"
            >
              {displayName}
            </button>
          </h3>
          <p className="text-xs text-[var(--muted)]">{pattern.summary}</p>
        </div>
        <div className="flex shrink-0 items-center gap-1.5">
          <span className="inline-flex items-center rounded-full bg-black/5 dark:bg-white/10 px-2 py-0.5 text-[0.65rem] font-semibold">
            {pattern.scope}
          </span>
          <span
            className={`inline-flex items-center rounded-full border px-2 py-0.5 text-[0.65rem] font-semibold capitalize ${
              STATUS_CLASS[pattern.status] ?? STATUS_CLASS.named
            }`}
          >
            {pattern.status}
          </span>
        </div>
      </div>

      <dl className="grid grid-cols-2 sm:grid-cols-4 gap-3 text-xs">
        <div>
          <dt className="text-[var(--muted)]">Last seen</dt>
          <dd className="font-medium text-[var(--foreground)]">{relativeTime(pattern.lastSeenMs)}</dd>
        </div>
        <div>
          <dt className="text-[var(--muted)]">Occurrences</dt>
          <dd className="font-medium text-[var(--foreground)]">{pattern.occurrenceCount}</dd>
        </div>
        <div>
          <dt className="text-[var(--muted)]">Next expected</dt>
          <dd className="font-medium text-[var(--foreground)]">{formatDateTime(pattern.nextExpectedMs)}</dd>
        </div>
        <div>
          <dt className="text-[var(--muted)]">Confidence</dt>
          <dd className="font-medium text-[var(--foreground)]">{Math.round(pattern.confidence * 100)}%</dd>
        </div>
      </dl>

      {renaming && (
        <form
          className="flex flex-col sm:flex-row gap-2"
          onSubmit={(event) => {
            event.preventDefault();
            if (!trimmedName) return;
            void onRename(pattern.id, trimmedName);
            setRenaming(false);
          }}
        >
          <label htmlFor={`rename-${pattern.id}`} className="sr-only">
            New name
          </label>
          <input
            id={`rename-${pattern.id}`}
            type="text"
            value={draftName}
            onChange={(event) => setDraftName(event.target.value)}
            className="input-field py-2 text-sm flex-1"
            disabled={busy}
          />
          <button type="submit" className="btn-primary text-xs px-4 py-2" disabled={busy || !trimmedName}>
            Save
          </button>
          <button
            type="button"
            className="btn-secondary text-xs px-4 py-2"
            onClick={() => {
              setRenaming(false);
              setDraftName(pattern.name ?? '');
            }}
          >
            Cancel
          </button>
        </form>
      )}

      {merging && (
        <div className="flex flex-col sm:flex-row gap-2">
          <label htmlFor={`merge-${pattern.id}`} className="sr-only">
            Merge with another pattern
          </label>
          <select
            id={`merge-${pattern.id}`}
            value={mergeTarget}
            onChange={(event) => setMergeTarget(event.target.value)}
            className="input-field py-2 text-sm flex-1"
            disabled={busy}
          >
            <option value="">Choose a pattern…</option>
            {others.map((option) => (
              <option key={option.id} value={option.id}>
                {option.name ?? option.summary}
              </option>
            ))}
          </select>
          <button
            type="button"
            className="btn-primary text-xs px-4 py-2"
            aria-label="Merge patterns"
            disabled={busy || !mergeTarget}
            onClick={() => {
              if (!mergeTarget) return;
              void onMerge(pattern.id, mergeTarget);
              setMerging(false);
              setMergeTarget('');
            }}
          >
            Merge
          </button>
          <button
            type="button"
            className="btn-secondary text-xs px-4 py-2"
            onClick={() => {
              setMerging(false);
              setMergeTarget('');
            }}
          >
            Cancel
          </button>
        </div>
      )}

      {confirmingDelete ? (
        <div className="flex flex-wrap items-center gap-2 rounded-xl border border-red-200 dark:border-red-900 bg-red-50 dark:bg-red-950/30 p-3">
          <p className="text-xs text-red-800 dark:text-red-200 mr-auto">
            Delete “{displayName}” and its occurrences? This cannot be undone.
          </p>
          <button
            type="button"
            className="btn-primary text-xs px-3 py-1.5 bg-red-600 hover:bg-red-700"
            disabled={busy}
            onClick={() => void onDelete(pattern.id)}
          >
            Yes, delete
          </button>
          <button
            type="button"
            className="btn-secondary text-xs px-3 py-1.5"
            onClick={() => setConfirmingDelete(false)}
          >
            Cancel
          </button>
        </div>
      ) : (
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            className="btn-secondary text-xs px-3 py-1.5"
            onClick={() => onOpen(pattern.id)}
          >
            Open details
          </button>
          <button
            type="button"
            className="btn-ghost text-xs px-3 py-1.5"
            disabled={busy}
            onClick={() => setRenaming((open) => !open)}
          >
            Rename
          </button>
          <button
            type="button"
            className="btn-ghost text-xs px-3 py-1.5"
            disabled={busy}
            onClick={() => void onPause(pattern.id, ignored ? false : !paused)}
          >
            {paused ? 'Resume' : ignored ? 'Restore' : 'Pause'}
          </button>
          {!ignored && (
            <button
              type="button"
              className="btn-ghost text-xs px-3 py-1.5"
              disabled={busy || others.length === 0}
              title={others.length === 0 ? 'No other pattern to merge with yet' : undefined}
              onClick={() => setMerging((open) => !open)}
            >
              Merge
            </button>
          )}
          <button
            type="button"
            className="btn-ghost text-xs px-3 py-1.5 text-red-600 dark:text-red-400 hover:bg-red-50 dark:hover:bg-red-950/30"
            disabled={busy}
            onClick={() => setConfirmingDelete(true)}
          >
            Delete
          </button>
        </div>
      )}
    </article>
  );
}
