'use client';

import { usePlayer, usePlayerPosition } from './PlayerProvider';
import { formatClock } from './Timeline';

function PlayIcon() {
  return (
    <svg aria-hidden="true" viewBox="0 0 24 24" className="h-5 w-5" fill="currentColor">
      <path d="M8 5.5v13a1 1 0 0 0 1.53.85l10.5-6.5a1 1 0 0 0 0-1.7L9.53 4.65A1 1 0 0 0 8 5.5Z" />
    </svg>
  );
}

function PauseIcon() {
  return (
    <svg aria-hidden="true" viewBox="0 0 24 24" className="h-5 w-5" fill="currentColor">
      <rect x="6" y="5" width="4" height="14" rx="1" />
      <rect x="14" y="5" width="4" height="14" rx="1" />
    </svg>
  );
}

/**
 * Persistent bottom bar. Reads the coarse channel for metadata and the exact
 * position channel for the progress line and elapsed label.
 */
export function MiniPlayer() {
  const { book, state, chapter, sheetOpen, openSheet, toggle, skip } = usePlayer();
  const positionMs = usePlayerPosition();

  if (!book || sheetOpen || state.status === 'idle') return null;

  const duration = state.durationMs || book.durationMs;
  const progress = duration > 0 ? Math.min(100, (positionMs / duration) * 100) : 0;
  const playing = state.isPlaying || state.status === 'buffering';
  const subtitle = chapter?.title ?? (state.buffering ? 'Buffering…' : book.author);

  return (
    <div className="fixed inset-x-0 bottom-0 z-40 border-t border-[var(--card-border)] bg-[var(--card)]/95 shadow-[0_-8px_24px_rgba(0,0,0,0.08)] backdrop-blur pb-safe">
      <div
        aria-hidden="true"
        className="absolute inset-x-0 top-0 h-0.5 bg-black/10 dark:bg-white/10"
      >
        <div className="h-full bg-[var(--accent)]" style={{ width: `${progress}%` }} />
      </div>

      <div className="mx-auto flex max-w-3xl items-center gap-1 px-2">
        <button
          type="button"
          onClick={openSheet}
          aria-label={`Open player: ${book.title}, ${subtitle}`}
          className="flex min-h-[52px] min-w-0 flex-1 items-center gap-3 py-1.5 pr-1 text-left"
        >
          {book.artworkUrl ? (
            // eslint-disable-next-line @next/next/no-img-element -- remote ticket URLs are not optimisable
            <img
              src={book.artworkUrl}
              alt=""
              className="h-11 w-11 shrink-0 rounded-md object-cover"
            />
          ) : (
            <span
              aria-hidden="true"
              className="flex h-11 w-11 shrink-0 items-center justify-center rounded-md bg-potato-200 text-sm font-bold text-potato-900 dark:bg-potato-900/40 dark:text-potato-100"
            >
              {book.title.slice(0, 1).toUpperCase()}
            </span>
          )}
          <span className="min-w-0 flex-1">
            <span className="block truncate text-sm font-semibold">{book.title}</span>
            <span className="mt-0.5 flex items-center gap-1.5 text-xs text-[var(--muted)]">
              <span className="truncate">{subtitle}</span>
              <span aria-hidden="true">·</span>
              <span className="shrink-0 tabular-nums">{formatClock(positionMs)}</span>
            </span>
          </span>
        </button>

        <button
          type="button"
          onClick={toggle}
          aria-label={playing ? 'Pause' : 'Play'}
          className="flex h-11 w-11 shrink-0 items-center justify-center rounded-full bg-[var(--accent)] text-white transition-transform active:scale-95"
        >
          {playing ? <PauseIcon /> : <PlayIcon />}
        </button>

        <button
          type="button"
          onClick={() => skip(30_000)}
          aria-label="Forward 30 seconds"
          className="flex h-11 w-11 shrink-0 items-center justify-center rounded-full text-xs font-semibold tabular-nums text-[var(--foreground)] transition-colors hover:bg-black/5 dark:hover:bg-white/10"
        >
          +30
        </button>
      </div>
    </div>
  );
}
