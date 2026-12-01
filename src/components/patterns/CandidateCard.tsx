'use client';

import { useState } from 'react';
import type { PatternCandidate } from '@/lib/core/types';

export interface CandidateCardProps {
  pattern: PatternCandidate;
  onName: (id: string, name: string) => void | Promise<void>;
  onIgnore: (id: string) => void | Promise<void>;
  /** Disable the actions while the page is saving a correction. */
  busy?: boolean;
}

const STRENGTH_CLASS: Record<string, string> = {
  strong:
    'bg-emerald-100 text-emerald-800 dark:bg-emerald-950/60 dark:text-emerald-300 border-emerald-300 dark:border-emerald-800',
  moderate:
    'bg-amber-100 text-amber-800 dark:bg-amber-950/60 dark:text-amber-300 border-amber-300 dark:border-amber-800',
  weak:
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

export function CandidateCard({ pattern, onName, onIgnore, busy = false }: CandidateCardProps) {
  const [name, setName] = useState('');
  const trimmed = name.trim();

  return (
    <article className="card p-4 sm:p-5 space-y-3" data-testid={`candidate-${pattern.id}`}>
      <div className="flex items-start justify-between gap-3">
        <div className="space-y-1">
          <h3 className="text-sm font-semibold text-[var(--foreground)]">
            {pattern.name ?? 'Unnamed pattern'}
            <span className="ml-2 text-xs font-normal text-[var(--muted)]">
              seen {pattern.occurrenceCount} time{pattern.occurrenceCount === 1 ? '' : 's'} ·{' '}
              {relativeTime(pattern.lastSeenMs)}
            </span>
          </h3>
          <p className="text-sm text-[var(--foreground)]">{pattern.summary}</p>
        </div>
        <span
          className={`shrink-0 inline-flex items-center rounded-full border px-2.5 py-0.5 text-[0.65rem] font-semibold uppercase tracking-wide ${
            STRENGTH_CLASS[pattern.strength] ?? STRENGTH_CLASS.weak
          }`}
        >
          {pattern.strength}
        </span>
      </div>

      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-[var(--muted)]">
        <span className="inline-flex items-center rounded-full bg-black/5 dark:bg-white/10 px-2 py-0.5 font-medium">
          {pattern.scope}
        </span>
        <span>{Math.round(pattern.confidence * 100)}% confidence</span>
        <span>kind: {pattern.kind}</span>
      </div>

      <form
        className="flex flex-col sm:flex-row gap-2"
        onSubmit={async (event) => {
          event.preventDefault();
          if (!trimmed) return;
          try {
            await onName(pattern.id, trimmed);
            // Keep the typed name on failure; the page shows the error.
            setName('');
          } catch {
            // The page owns the visible error message.
          }
        }}
      >
        <label htmlFor={`candidate-name-${pattern.id}`} className="sr-only">
          Name this pattern
        </label>
        <input
          id={`candidate-name-${pattern.id}`}
          type="text"
          value={name}
          onChange={(event) => setName(event.target.value)}
          placeholder="e.g. evening lights"
          className="input-field py-2 text-sm flex-1"
          disabled={busy}
        />
        <button type="submit" className="btn-primary text-xs px-4 py-2" disabled={busy || !trimmed}>
          Save
        </button>
        <button
          type="button"
          className="btn-secondary text-xs px-4 py-2"
          disabled={busy}
          onClick={() => void onIgnore(pattern.id)}
        >
          Not a pattern
        </button>
      </form>
    </article>
  );
}
