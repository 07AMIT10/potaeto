'use client';

import { WorkCard } from './WorkCard';
import type { WorkProgress, WorkSummary } from '@/modules/library/lib/types';

export interface LibraryGridProps {
  works: WorkSummary[];
  /** Progress keyed by work id, used for per-card progress bars. */
  progressByWork?: Record<string, WorkProgress>;
  loading?: boolean;
  error?: string | null;
  query?: string;
  onRetry?: () => void;
}

/** Responsive grid of books with explicit loading, empty, and error states. */
export function LibraryGrid({
  works,
  progressByWork = {},
  loading = false,
  error = null,
  query = '',
  onRetry,
}: LibraryGridProps) {
  if (loading) {
    return (
      <div
        className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3"
        aria-busy="true"
        aria-label="Loading library"
      >
        {[0, 1, 2, 3].map((key) => (
          <div key={key} className="card flex animate-pulse gap-3 p-3">
            <div className="h-24 w-16 rounded-xl bg-[var(--card-border)]" />
            <div className="flex-1 space-y-2 py-1">
              <div className="h-3 w-1/3 rounded bg-[var(--card-border)]" />
              <div className="h-4 w-4/5 rounded bg-[var(--card-border)]" />
              <div className="h-3 w-1/2 rounded bg-[var(--card-border)]" />
            </div>
          </div>
        ))}
        <span className="sr-only">Loading your library…</span>
      </div>
    );
  }

  if (error) {
    return (
      <div className="card p-6 text-center" role="alert">
        <p className="text-2xl" aria-hidden>
          ⚠️
        </p>
        <h2 className="mt-1 text-sm font-semibold text-[var(--foreground)]">
          Could not load your library
        </h2>
        <p className="mt-1 break-words text-xs text-[var(--muted)]">{error}</p>
        {onRetry && (
          <button type="button" onClick={onRetry} className="btn-secondary mt-4 px-4 py-2 text-xs">
            Try again
          </button>
        )}
      </div>
    );
  }

  if (works.length === 0) {
    return (
      <div className="card p-8 text-center">
        <p className="text-3xl" aria-hidden>
          🎧
        </p>
        <h2 className="mt-2 text-sm font-semibold text-[var(--foreground)]">
          {query ? `No books match “${query}”` : 'Your library is empty'}
        </h2>
        <p className="mx-auto mt-1 max-w-sm text-xs text-[var(--muted)]">
          {query
            ? 'Try a different title or author.'
            : 'Add a LibriVox recording, scan a folder on the core, or upload an audio file.'}
        </p>
      </div>
    );
  }

  return (
    <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3">
      {works.map((work) => (
        <WorkCard key={work.id} work={work} progress={progressByWork[work.id] ?? null} />
      ))}
    </div>
  );
}
