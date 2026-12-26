'use client';

import { useEffect, useState } from 'react';
import { usePlayer, usePlayerPosition } from './PlayerProvider';
import { ChapterList } from './ChapterList';
import { SleepTimerSheet } from './SleepTimerSheet';
import { SpeedSheet } from './SpeedSheet';
import { Timeline, formatClock } from './Timeline';

const ERROR_COPY: Record<string, string> = {
  network: 'Network lost. Check your connection and try again.',
  decode: 'This file could not be decoded.',
  unsupported: 'This format is not supported on this device.',
  aborted: 'Playback was interrupted.',
  'autoplay-blocked': 'Tap play to start listening.',
  'play-failed': 'Playback failed.',
};

function PlayIcon({ large = false }: { large?: boolean }) {
  return (
    <svg
      aria-hidden="true"
      viewBox="0 0 24 24"
      className={large ? 'h-8 w-8' : 'h-5 w-5'}
      fill="currentColor"
    >
      <path d="M8 5.5v13a1 1 0 0 0 1.53.85l10.5-6.5a1 1 0 0 0 0-1.7L9.53 4.65A1 1 0 0 0 8 5.5Z" />
    </svg>
  );
}

function PauseIcon({ large = false }: { large?: boolean }) {
  return (
    <svg
      aria-hidden="true"
      viewBox="0 0 24 24"
      className={large ? 'h-8 w-8' : 'h-5 w-5'}
      fill="currentColor"
    >
      <rect x="6" y="5" width="4" height="14" rx="1" />
      <rect x="14" y="5" width="4" height="14" rx="1" />
    </svg>
  );
}

function formatRate(rate: number): string {
  const rounded = Math.round(rate * 100) / 100;
  return `${rounded}×`;
}

/**
 * Full-screen player: cover, chapter ticks, ±30 s, speed, sleep timer,
 * bookmark and the chapter list. Everything reads from the one `PlayerStore`.
 */
export function PlayerSheet() {
  const {
    book,
    state,
    chapters,
    chapterIndex,
    chapter,
    sheetOpen,
    closeSheet,
    toggle,
    skip,
    seek,
    setRate,
    playChapter,
    addBookmark,
    sleep,
    setSleepMinutes,
    setSleepEndOfChapter,
  } = usePlayer();
  const positionMs = usePlayerPosition();
  const [speedOpen, setSpeedOpen] = useState(false);
  const [sleepOpen, setSleepOpen] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);

  useEffect(() => {
    if (!notice) return;
    const timer = setTimeout(() => setNotice(null), 2500);
    return () => clearTimeout(timer);
  }, [notice]);

  useEffect(() => {
    if (!sheetOpen) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') closeSheet();
    };
    document.addEventListener('keydown', onKeyDown);
    return () => document.removeEventListener('keydown', onKeyDown);
  }, [sheetOpen, closeSheet]);

  if (!book) return null;

  const duration = state.durationMs || book.durationMs;
  const playing = state.isPlaying || state.status === 'buffering';
  const errorCopy = state.error ? (ERROR_COPY[state.error] ?? state.error) : null;
  const sleepLabel = sleep.endOfChapter ? 'Chapter' : sleep.active ? 'On' : '—';

  const subSheets = (
    <>
      <SpeedSheet
        open={speedOpen}
        onClose={() => setSpeedOpen(false)}
        rate={state.rate}
        onSelect={setRate}
      />
      <SleepTimerSheet
        open={sleepOpen}
        onClose={() => setSleepOpen(false)}
        sleep={sleep}
        onSetMinutes={setSleepMinutes}
        onSetEndOfChapter={setSleepEndOfChapter}
      />
    </>
  );

  if (!sheetOpen) return subSheets;

  return (
    <>
      <div
        role="dialog"
        aria-modal="true"
        aria-label="Now playing"
        className="fixed inset-0 z-50 overflow-y-auto bg-[var(--background)]"
      >
        <div className="mx-auto flex min-h-full w-full max-w-lg flex-col px-4 pb-8 pt-safe">
          <header className="flex items-center justify-between gap-2 py-2">
            <button
              type="button"
              onClick={closeSheet}
              aria-label="Close player"
              className="flex h-11 w-11 items-center justify-center rounded-full text-[var(--foreground)] transition-colors hover:bg-black/5 dark:hover:bg-white/10"
            >
              <svg aria-hidden="true" viewBox="0 0 24 24" className="h-6 w-6" fill="none" stroke="currentColor" strokeWidth="2">
                <path d="M6 9l6 6 6-6" strokeLinecap="round" strokeLinejoin="round" />
              </svg>
            </button>
            <span className="text-xs font-medium uppercase tracking-wide text-[var(--muted)]">
              Now playing
            </span>
            <span aria-hidden="true" className="h-11 w-11" />
          </header>

          <div className="mx-auto mt-2 w-full max-w-[260px]">
            {book.artworkUrl ? (
              // eslint-disable-next-line @next/next/no-img-element -- artwork is a remote ticket URL
              <img
                src={book.artworkUrl}
                alt={`Cover for ${book.title}`}
                className="aspect-square w-full rounded-2xl object-cover shadow-xl"
              />
            ) : (
              <div
                aria-hidden="true"
                className="flex aspect-square w-full items-center justify-center rounded-2xl bg-gradient-to-br from-potato-200 to-potato-400 text-6xl font-black text-potato-900 shadow-xl dark:from-potato-800 dark:to-potato-950 dark:text-potato-100"
              >
                {book.title.slice(0, 1).toUpperCase()}
              </div>
            )}
          </div>

          <div className="mt-5 text-center">
            <h1 className="text-balance text-xl font-bold leading-tight">{book.title}</h1>
            <p className="mt-1 text-sm text-[var(--muted)]">{book.author}</p>
            <p className="mt-2 truncate text-sm font-medium text-[var(--accent)]">
              {chapter ? `${chapterIndex + 1}. ${chapter.title}` : 'Recording'}
            </p>
          </div>

          {errorCopy ? (
            <p
              role="alert"
              className="mt-3 rounded-xl border border-red-300/60 bg-red-500/10 px-3 py-2 text-center text-sm text-red-700 dark:text-red-300"
            >
              {errorCopy}
            </p>
          ) : null}

          <div className="mt-4">
            <Timeline
              positionMs={positionMs}
              durationMs={duration}
              chapters={chapters}
              onSeek={seek}
              label={`Seek ${book.title}`}
            />
          </div>

          <div className="mt-2 flex items-center justify-center gap-5">
            <button
              type="button"
              onClick={() => skip(-30_000)}
              aria-label="Back 30 seconds"
              className="flex h-14 w-14 items-center justify-center rounded-full border border-[var(--card-border)] text-xs font-semibold tabular-nums transition-colors hover:bg-black/5 dark:hover:bg-white/10"
            >
              −30
            </button>

            <button
              type="button"
              onClick={toggle}
              aria-label={playing ? 'Pause' : 'Play'}
              className="flex h-16 w-16 items-center justify-center rounded-full bg-[var(--accent)] text-white shadow-lg transition-transform active:scale-95"
            >
              {playing ? <PauseIcon large /> : <PlayIcon large />}
            </button>

            <button
              type="button"
              onClick={() => skip(30_000)}
              aria-label="Forward 30 seconds"
              className="flex h-14 w-14 items-center justify-center rounded-full border border-[var(--card-border)] text-xs font-semibold tabular-nums transition-colors hover:bg-black/5 dark:hover:bg-white/10"
            >
              +30
            </button>
          </div>

          <div className="mt-5 grid grid-cols-3 gap-2">
            <button
              type="button"
              onClick={() => setSpeedOpen(true)}
              className="flex min-h-[44px] flex-col items-center justify-center rounded-xl border border-[var(--card-border)] px-2 text-xs font-medium transition-colors hover:bg-black/5 dark:hover:bg-white/5"
            >
              <span className="text-base font-semibold tabular-nums">{formatRate(state.rate)}</span>
              <span className="text-[var(--muted)]">Speed</span>
            </button>
            <button
              type="button"
              onClick={() => setSleepOpen(true)}
              className={`flex min-h-[44px] flex-col items-center justify-center rounded-xl border px-2 text-xs font-medium transition-colors ${
                sleep.active
                  ? 'border-[var(--accent)] bg-[var(--accent)]/10 text-[var(--accent)]'
                  : 'border-[var(--card-border)] hover:bg-black/5 dark:hover:bg-white/5'
              }`}
            >
              <span className="text-base font-semibold">{sleepLabel}</span>
              <span className={sleep.active ? '' : 'text-[var(--muted)]'}>Sleep</span>
            </button>
            <button
              type="button"
              onClick={() => {
                addBookmark();
                setNotice(`Bookmarked at ${formatClock(positionMs)}`);
              }}
              className="flex min-h-[44px] flex-col items-center justify-center rounded-xl border border-[var(--card-border)] px-2 text-xs font-medium transition-colors hover:bg-black/5 dark:hover:bg-white/5"
            >
              <svg aria-hidden="true" viewBox="0 0 24 24" className="h-5 w-5" fill="none" stroke="currentColor" strokeWidth="1.8">
                <path d="M6 4.5A1.5 1.5 0 0 1 7.5 3h9A1.5 1.5 0 0 1 18 4.5V21l-6-3.6L6 21V4.5Z" strokeLinejoin="round" />
              </svg>
              <span className="mt-0.5 text-[var(--muted)]">Bookmark</span>
            </button>
          </div>

          <p role="status" aria-live="polite" className="mt-2 min-h-[1.25rem] text-center text-xs text-[var(--muted)]">
            {notice ?? (state.buffering ? 'Buffering…' : '')}
          </p>

          <section className="card mt-3 overflow-hidden" aria-label="Chapters">
            <h2 className="border-b border-[var(--card-border)] px-4 py-2 text-sm font-semibold">
              Chapters
            </h2>
            <ChapterList
              chapters={chapters}
              currentIndex={chapterIndex}
              onSelect={playChapter}
              className="max-h-[42dvh] overflow-y-auto"
            />
          </section>

          <button
            type="button"
            onClick={closeSheet}
            className="btn-ghost mt-4 min-h-[44px] w-full"
          >
            Close player
          </button>
        </div>
      </div>
      {subSheets}
    </>
  );
}
