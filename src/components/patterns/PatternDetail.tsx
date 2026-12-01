'use client';

import { useEffect, useRef, useState } from 'react';
import type { EpisodeInfo, PatternDetail as PatternDetailData } from '@/lib/core/types';
import { EpisodeRow } from './EpisodeRow';
import { PatternSparkline } from './PatternSparkline';

export interface PatternDetailProps {
  detail: PatternDetailData;
  /** Reference time for the 14-day sparkline. */
  now: number;
  onClose: () => void;
  onRename: (id: string, name: string) => void | Promise<void>;
  onPause: (id: string, paused: boolean) => void | Promise<void>;
  onDelete: (id: string) => void | Promise<void>;
  onFeedback?: (id: string, verdict: 'confirmed' | 'rejected') => void | Promise<void>;
  onName?: (episode: EpisodeInfo) => void;
  /** Disable the actions while the page is saving a correction. */
  busy?: boolean;
}

function formatValue(value: unknown): string {
  if (value == null) return '—';
  if (Array.isArray(value)) {
    return value.length === 0
      ? 'none'
      : value.map((item) => (typeof item === 'object' ? '…' : String(item))).join(', ');
  }
  if (typeof value === 'object') return '…';
  return String(value);
}

export function PatternDetail({
  detail,
  now,
  onClose,
  onRename,
  onPause,
  onDelete,
  onFeedback,
  onName,
  busy = false,
}: PatternDetailProps) {
  const { pattern, occurrences, whatElseChanged } = detail;
  const panelRef = useRef<HTMLDivElement | null>(null);
  const openerRef = useRef<HTMLElement | null>(null);
  const [renaming, setRenaming] = useState(false);
  const [draftName, setDraftName] = useState(pattern.name ?? '');
  const [confirmingDelete, setConfirmingDelete] = useState(false);

  const displayName = pattern.name ?? 'Unnamed pattern';
  const paused = pattern.status === 'paused';
  const ignored = pattern.status === 'ignored';
  const signatureEntries = Object.entries(pattern.signature);
  const trimmedName = draftName.trim();

  // Move focus into the drawer and hand it back to whatever opened the drawer.
  useEffect(() => {
    const opener = document.activeElement;
    openerRef.current = opener instanceof HTMLElement ? opener : null;
    panelRef.current?.focus();
    return () => {
      openerRef.current?.focus();
    };
  }, []);

  const focusableSelector = [
    'button:not([disabled])',
    'a[href]',
    'input:not([disabled])',
    'select:not([disabled])',
    'textarea:not([disabled])',
    '[tabindex]:not([tabindex="-1"])',
  ].join(', ');

  const handleKeyDown = (event: React.KeyboardEvent<HTMLDivElement>) => {
    if (event.key === 'Escape') {
      event.stopPropagation();
      onClose();
      return;
    }
    if (event.key !== 'Tab') return;

    const panel = panelRef.current;
    if (!panel) return;
    const focusable = Array.from(panel.querySelectorAll<HTMLElement>(focusableSelector));
    if (focusable.length === 0) {
      event.preventDefault();
      return;
    }

    const first = focusable[0];
    const last = focusable[focusable.length - 1];
    if (event.shiftKey && (document.activeElement === first || document.activeElement === panel)) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first.focus();
    }
  };

  return (
    <div className="fixed inset-0 z-50 flex justify-end bg-black/40 backdrop-blur-sm" data-testid="pattern-detail">
      <div
        role="dialog"
        aria-modal="true"
        aria-label="Pattern details"
        ref={panelRef}
        tabIndex={-1}
        onKeyDown={handleKeyDown}
        className="h-full w-full max-w-md overflow-y-auto bg-[var(--card)] border-l border-[var(--card-border)] shadow-xl p-4 sm:p-6 space-y-6 animate-slide-up focus:outline-none"
      >
        <header className="flex items-start justify-between gap-3">
          <div className="min-w-0 space-y-1">
            <h2 className="text-lg font-bold text-[var(--foreground)] truncate">{displayName}</h2>
            <p className="text-sm text-[var(--muted)]">{pattern.summary}</p>
            <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-[var(--muted)]">
              <span className="inline-flex items-center rounded-full bg-black/5 dark:bg-white/10 px-2 py-0.5 font-medium">
                {pattern.scope}
              </span>
              <span className="capitalize">{pattern.status}</span>
              <span>{Math.round(pattern.confidence * 100)}% confidence</span>
              <span>
                {pattern.occurrenceCount} occurrence{pattern.occurrenceCount === 1 ? '' : 's'}
              </span>
            </div>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close pattern details"
            className="btn-ghost text-sm px-2 py-1 shrink-0"
          >
            ✕
          </button>
        </header>

        <section className="space-y-2">
          <h3 className="section-title text-sm">Last 14 days</h3>
          <PatternSparkline occurrences={occurrences} now={now} />
        </section>

        <section className="space-y-2">
          <h3 className="section-title text-sm">Signature</h3>
          {signatureEntries.length === 0 ? (
            <p className="text-xs text-[var(--muted)]">No signature recorded yet.</p>
          ) : (
            <dl className="grid grid-cols-1 gap-1 text-xs">
              {signatureEntries.map(([key, value]) => (
                <div key={key} className="flex justify-between gap-3 rounded-lg bg-black/[0.03] dark:bg-white/[0.04] px-2.5 py-1.5">
                  <dt className="text-[var(--muted)]">{key}</dt>
                  <dd className="font-medium text-[var(--foreground)] text-right break-words">
                    {key === 'variants' && Array.isArray(value)
                      ? `${value.length} variant${value.length === 1 ? '' : 's'}`
                      : formatValue(value)}
                  </dd>
                </div>
              ))}
            </dl>
          )}
        </section>

        <section className="space-y-2">
          <h3 className="section-title text-sm">What else changed</h3>
          {whatElseChanged.length === 0 ? (
            <p className="text-xs text-[var(--muted)]">
              Nothing else moved in the same window. The change looks isolated to this pattern.
            </p>
          ) : (
            <ul className="space-y-1 text-xs">
              {whatElseChanged.map((change) => (
                <li
                  key={`${change.metric}-${change.window}`}
                  className="flex items-center justify-between gap-3 rounded-lg bg-black/[0.03] dark:bg-white/[0.04] px-2.5 py-1.5"
                >
                  <span className="text-[var(--foreground)]">{change.metric}</span>
                  <span className="text-[var(--muted)]">
                    <strong className={change.delta >= 0 ? 'text-potato-700 dark:text-potato-300' : 'text-sky-700 dark:text-sky-300'}>
                      {change.delta > 0 ? '+' : ''}
                      {Number(change.delta.toFixed(2))}
                    </strong>{' '}
                    over {change.window}
                  </span>
                </li>
              ))}
            </ul>
          )}
        </section>

        <section className="space-y-1">
          <h3 className="section-title text-sm">Occurrence history</h3>
          {occurrences.length === 0 ? (
            <p className="text-xs text-[var(--muted)]">No recorded occurrences yet.</p>
          ) : (
            <div>
              {occurrences.map((episode) => (
                <EpisodeRow
                  key={episode.id}
                  episode={episode}
                  patternName={pattern.name}
                  onFeedback={onFeedback}
                  onName={onName}
                  busy={busy}
                />
              ))}
            </div>
          )}
        </section>

        <section className="space-y-2 border-t border-[var(--card-border)] pt-4">
          <h3 className="section-title text-sm">Pattern settings</h3>

          {renaming ? (
            <form
              className="flex gap-2"
              onSubmit={(event) => {
                event.preventDefault();
                if (!trimmedName) return;
                void onRename(pattern.id, trimmedName);
                setRenaming(false);
              }}
            >
              <label htmlFor={`detail-rename-${pattern.id}`} className="sr-only">
                New name
              </label>
              <input
                id={`detail-rename-${pattern.id}`}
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
          ) : (
            <div className="flex flex-wrap gap-2">
              <button
                type="button"
                className="btn-secondary text-xs px-3 py-1.5"
                disabled={busy}
                onClick={() => setRenaming(true)}
              >
                Rename
              </button>
              <button
                type="button"
                className="btn-secondary text-xs px-3 py-1.5"
                disabled={busy}
                onClick={() => void onPause(pattern.id, ignored ? false : !paused)}
              >
                {paused ? 'Resume' : ignored ? 'Restore' : 'Pause'}
              </button>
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

          {confirmingDelete && (
            <div className="flex flex-wrap items-center gap-2 rounded-xl border border-red-200 dark:border-red-900 bg-red-50 dark:bg-red-950/30 p-3">
              <p className="text-xs text-red-800 dark:text-red-200 mr-auto">
                Delete “{displayName}” and its occurrences?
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
          )}
        </section>
      </div>
    </div>
  );
}
