'use client';

import { useState } from 'react';
import Link from 'next/link';
import {
  formatClock,
  formatDuration,
  formatProgressPercent,
  formatRemaining,
  progressFraction,
  resumeLabel,
  sourceLabel,
} from '@/modules/library/lib/format';
import type { Bookmark, WorkDetail as WorkDetailData } from '@/modules/library/lib/types';

export interface PlayOptions {
  chapterId?: string;
  /** Chapter asset to start; overrides the work-level asset when set. */
  assetId?: string | null;
  /** Explicit start position; defaults to saved progress (or the chapter start). */
  positionSeconds?: number;
}

export interface WorkDetailProps {
  work: WorkDetailData | null;
  loading?: boolean;
  error?: string | null;
  onRetry?: () => void;
  /** Wired to the shared PlayerProvider by the work page. */
  onPlay?: (options?: PlayOptions) => void | Promise<void>;
  playBusy?: boolean;
  playError?: string | null;
  /** False when the native/web player bridge is unavailable. */
  playerAvailable?: boolean;
  /** Chapter index the player is currently on for this work, if any. */
  currentChapterIndex?: number | null;
  bookmarks?: Bookmark[];
  bookmarksLoading?: boolean;
  onAddBookmark?: () => void | Promise<void>;
  onDeleteBookmark?: (bookmarkId: string) => void | Promise<void>;
}

function StateCard({
  title,
  message,
  onRetry,
  icon = '🎧',
}: {
  title: string;
  message?: string;
  onRetry?: () => void;
  icon?: string;
}) {
  return (
    <div className="card p-8 text-center">
      <p className="text-3xl" aria-hidden>
        {icon}
      </p>
      <h1 className="mt-2 text-base font-semibold text-[var(--foreground)]">{title}</h1>
      {message && <p className="mx-auto mt-1 max-w-md break-words text-sm text-[var(--muted)]">{message}</p>}
      <div className="mt-4 flex flex-wrap justify-center gap-2">
        {onRetry && (
          <button type="button" onClick={onRetry} className="btn-secondary px-4 py-2 text-xs">
            Try again
          </button>
        )}
        <Link href="/library" className="btn-secondary px-4 py-2 text-xs">
          Back to library
        </Link>
      </div>
    </div>
  );
}

/** Book detail: cover, metadata, resume, chapters, variants, and bookmarks. */
export function WorkDetail({
  work,
  loading = false,
  error = null,
  onRetry,
  onPlay,
  playBusy = false,
  playError = null,
  playerAvailable = true,
  currentChapterIndex = null,
  bookmarks = [],
  bookmarksLoading = false,
  onAddBookmark,
  onDeleteBookmark,
}: WorkDetailProps) {
  const [showBookmarks, setShowBookmarks] = useState(false);

  if (loading) {
    return (
      <div className="card animate-pulse space-y-4 p-6" aria-busy="true" aria-label="Loading book">
        <div className="flex gap-4">
          <div className="h-40 w-28 rounded-xl bg-[var(--card-border)]" />
          <div className="flex-1 space-y-3 py-2">
            <div className="h-5 w-3/4 rounded bg-[var(--card-border)]" />
            <div className="h-3 w-1/2 rounded bg-[var(--card-border)]" />
            <div className="h-3 w-1/3 rounded bg-[var(--card-border)]" />
          </div>
        </div>
        <span className="sr-only">Loading book details…</span>
      </div>
    );
  }

  if (error) {
    return (
      <div role="alert">
        <StateCard title="Could not load this book" message={error} onRetry={onRetry} icon="⚠️" />
      </div>
    );
  }

  if (!work) {
    return <StateCard title="No book selected" message="Pick a title from your library to view it." />;
  }

  const progress = work.progress;
  // Display the place in the whole book. Resume still seeks inside the
  // current chapter asset (see the work page).
  const position =
    (progress?.positionSeconds ?? 0) + (progress?.chapterStartSeconds ?? 0);
  const duration = work.totalSeconds;
  const fraction = progressFraction(position, duration);
  const finished = Boolean(progress?.finished);
  const primaryLabel = resumeLabel(position, duration, finished);
  const chapterCount = work.chapters.length || work.chapterCount;
  const canPlay = Boolean(onPlay) && playerAvailable;
  const chapterPerFile =
    new Set(
      work.chapters
        .map((chapter) => chapter.assetId)
        .filter((assetId): assetId is string => Boolean(assetId)),
    ).size > 1;
  // When the player is attached, its index wins. Otherwise fall back to the
  // saved asset (multi-file) or the saved time range (single-file). Chapter
  // files all start at 0 s, so the time-range fallback would mark every row.
  const savedChapterIndex = progress?.assetId
    ? work.chapters.findIndex((chapter) => chapter.assetId === progress.assetId)
    : -1;
  const activeChapterIndex =
    currentChapterIndex ?? (savedChapterIndex >= 0 ? savedChapterIndex : null);
  const nowPlayingChapter =
    activeChapterIndex !== null ? work.chapters[activeChapterIndex] ?? null : null;

  const play = (options?: PlayOptions) => {
    if (!canPlay || playBusy) return;
    void onPlay?.(options);
  };

  return (
    <article className="space-y-4">
      <div className="card overflow-hidden">
        <div className="flex flex-col gap-4 p-4 sm:flex-row sm:p-5">
          <div className="h-44 w-32 shrink-0 self-center overflow-hidden rounded-2xl bg-gradient-to-br from-potato-500/80 to-amber-700/70 sm:self-start">
            {work.coverUrl ? (
              // eslint-disable-next-line @next/next/no-img-element -- artwork can be any catalog URL
              <img src={work.coverUrl} alt="" className="h-full w-full object-cover" />
            ) : (
              <div className="flex h-full w-full items-center justify-center text-4xl" aria-hidden>
                🎧
              </div>
            )}
          </div>

          <div className="flex min-w-0 flex-1 flex-col">
            <div className="flex flex-wrap items-center gap-1.5">
              <span className="rounded-full bg-potato-500/10 px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-potato-600">
                {sourceLabel(work.source)}
              </span>
              {work.variants.hls && (
                <span className="rounded-full bg-emerald-500/10 px-2 py-0.5 text-[10px] font-semibold text-emerald-700">
                  HLS
                </span>
              )}
              {work.variants.m4b && (
                <span className="rounded-full bg-sky-500/10 px-2 py-0.5 text-[10px] font-semibold text-sky-700">
                  {chapterPerFile ? 'MP3' : 'M4B'}
                </span>
              )}
              {!work.variants.hls && !work.variants.m4b && (
                <span className="rounded-full bg-amber-500/10 px-2 py-0.5 text-[10px] font-semibold text-amber-700">
                  Audio preparing
                </span>
              )}
            </div>

            <h1 className="mt-1 text-xl font-bold leading-tight text-[var(--foreground)] sm:text-2xl">
              {work.title}
            </h1>
            <p className="mt-0.5 text-sm text-[var(--muted)]">
              {work.author || 'Unknown author'}
              {work.narrator ? ` · Narrated by ${work.narrator}` : ''}
            </p>

            <div className="mt-2 flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-[var(--muted)]">
              <span>{formatDuration(duration)}</span>
              {chapterCount > 0 && (
                <>
                  <span aria-hidden>·</span>
                  <span>
                    {chapterCount} {chapterCount === 1 ? 'chapter' : 'chapters'}
                  </span>
                </>
              )}
              {work.language && (
                <>
                  <span aria-hidden>·</span>
                  <span>{work.language.toUpperCase()}</span>
                </>
              )}
            </div>

            {fraction > 0 && (
              <div className="mt-3">
                <div
                  className="h-1.5 overflow-hidden rounded-full bg-[var(--card-border)]"
                  role="progressbar"
                  aria-valuemin={0}
                  aria-valuemax={100}
                  aria-valuenow={Math.round(fraction * 100)}
                  aria-label="Listening progress"
                >
                  <div className="h-full bg-potato-500" style={{ width: `${fraction * 100}%` }} />
                </div>
                <p className="mt-1 text-[11px] text-[var(--muted)]">
                  {formatProgressPercent(position, duration)} · {formatRemaining(duration, position)}
                </p>
              </div>
            )}

            {nowPlayingChapter && (
              <p className="mt-2 text-xs font-medium text-potato-600" role="status">
                Now playing ·{' '}
                {nowPlayingChapter.chapterNo ? `${nowPlayingChapter.chapterNo}. ` : ''}
                {nowPlayingChapter.title}
              </p>
            )}

            <div className="mt-4 flex flex-wrap items-center gap-2">
              <button
                type="button"
                className="btn-primary px-5 py-2.5"
                onClick={() => play(finished ? { positionSeconds: 0 } : undefined)}
                disabled={!canPlay || playBusy}
                title={!playerAvailable ? 'The audio player is still loading' : undefined}
              >
                {playBusy ? 'Opening…' : primaryLabel}
              </button>
              {position > 5 && !finished && (
                <button
                  type="button"
                  className="btn-secondary px-4 py-2.5 text-xs"
                  onClick={() => play({ positionSeconds: 0 })}
                  disabled={!canPlay || playBusy}
                >
                  From the beginning
                </button>
              )}
              <button
                type="button"
                className="btn-secondary px-4 py-2.5 text-xs"
                onClick={() => setShowBookmarks((open) => !open)}
                aria-expanded={showBookmarks}
              >
                🔖 Bookmarks{bookmarks.length > 0 ? ` (${bookmarks.length})` : ''}
              </button>
            </div>

            {!playerAvailable && (
              <p className="mt-2 text-xs text-[var(--muted)]">
                The player is still loading on this device. You can browse chapters now.
              </p>
            )}
            {playError && (
              <p className="mt-2 break-words text-xs text-red-600" role="alert">
                {playError}
              </p>
            )}
          </div>
        </div>

        {showBookmarks && (
          <div className="border-t border-[var(--card-border)] p-4 sm:p-5">
            <div className="flex items-center justify-between gap-2">
              <h2 className="text-sm font-semibold text-[var(--foreground)]">Bookmarks</h2>
              {onAddBookmark && (
                <button
                  type="button"
                  className="btn-secondary px-3 py-1.5 text-xs"
                  onClick={() => void onAddBookmark()}
                  disabled={!progress}
                  title={progress ? undefined : 'Start listening before adding a bookmark'}
                >
                  Bookmark this spot
                </button>
              )}
            </div>
            {bookmarksLoading ? (
              <p className="mt-2 text-xs text-[var(--muted)]">Loading bookmarks…</p>
            ) : bookmarks.length === 0 ? (
              <p className="mt-2 text-xs text-[var(--muted)]">
                No bookmarks yet. Pin a chapter or your current position while listening.
              </p>
            ) : (
              <ul className="mt-2 divide-y divide-[var(--card-border)]">
                {bookmarks.map((bookmark) => (
                  <li key={bookmark.id} className="flex items-center justify-between gap-2 py-2">
                    <div className="min-w-0">
                      <p className="truncate text-xs font-medium text-[var(--foreground)]">
                        {bookmark.label || 'Saved position'}
                      </p>
                      <p className="text-[11px] text-[var(--muted)]">
                        {formatClock(bookmark.positionSeconds)}
                        {bookmark.note ? ` · ${bookmark.note}` : ''}
                      </p>
                    </div>
                    <div className="flex shrink-0 items-center gap-1">
                      <button
                        type="button"
                        className="text-[11px] font-medium text-potato-600 hover:underline"
                        onClick={() =>
                          play({
                            chapterId: bookmark.chapterId ?? undefined,
                            assetId: bookmark.assetId,
                            positionSeconds: bookmark.positionSeconds,
                          })
                        }
                        disabled={!canPlay}
                      >
                        Play
                      </button>
                      {onDeleteBookmark && (
                        <button
                          type="button"
                          className="px-1 text-[11px] text-[var(--muted)] hover:text-red-600"
                          onClick={() => void onDeleteBookmark(bookmark.id)}
                          aria-label={`Delete bookmark at ${formatClock(bookmark.positionSeconds)}`}
                        >
                          ✕
                        </button>
                      )}
                    </div>
                  </li>
                ))}
              </ul>
            )}
          </div>
        )}
      </div>

      {work.description && (
        <section className="card p-4 sm:p-5">
          <h2 className="text-sm font-semibold text-[var(--foreground)]">About this book</h2>
          <p className="mt-1 whitespace-pre-line text-xs leading-relaxed text-[var(--muted)]">
            {work.description}
          </p>
        </section>
      )}

      <section className="card overflow-hidden">
        <div className="flex items-center justify-between border-b border-[var(--card-border)] px-4 py-3 sm:px-5">
          <h2 className="text-sm font-semibold text-[var(--foreground)]">Chapters</h2>
          <span className="text-[11px] text-[var(--muted)]">{chapterCount} total</span>
        </div>
        {work.chapters.length === 0 ? (
          <p className="px-4 py-6 text-center text-xs text-[var(--muted)] sm:px-5">
            No chapter markers yet. The whole recording plays as one file.
          </p>
        ) : (
          <ol className="divide-y divide-[var(--card-border)]">
            {work.chapters.map((chapter, index) => {
              const active =
                activeChapterIndex !== null
                  ? index === activeChapterIndex
                  : !chapterPerFile &&
                    progress?.positionSeconds !== undefined &&
                    progress.positionSeconds >= chapter.startSeconds &&
                    (chapter.endSeconds <= 0 ||
                      progress.positionSeconds < chapter.endSeconds);
              return (
                <li key={chapter.id}>
                  <button
                    type="button"
                    className={`flex w-full items-center gap-3 px-4 py-3 text-left transition-colors hover:bg-potato-500/5 sm:px-5 ${
                      active ? 'bg-potato-500/5' : ''
                    }`}
                    aria-current={active ? 'true' : undefined}
                    onClick={() =>
                      play({
                        chapterId: chapter.id,
                        assetId: chapter.assetId ?? null,
                        positionSeconds: chapter.startSeconds,
                      })
                    }
                    disabled={!canPlay || playBusy}
                  >
                    <span className="w-6 shrink-0 text-right text-[11px] font-medium text-[var(--muted)]">
                      {chapter.chapterNo || '–'}
                    </span>
                    <span className="min-w-0 flex-1">
                      <span className="block truncate text-xs font-medium text-[var(--foreground)]">
                        {chapter.title}
                      </span>
                      <span className="block text-[11px] text-[var(--muted)]">
                        {formatClock(chapter.startSeconds)}
                        {chapter.durationSeconds > 0
                          ? ` · ${formatDuration(chapter.durationSeconds)}`
                          : ''}
                      </span>
                    </span>
                    {active && (
                      <span className="shrink-0 text-[10px] font-semibold uppercase text-potato-600">
                        Now
                      </span>
                    )}
                    <span className="shrink-0 text-xs text-[var(--muted)]" aria-hidden>
                      ▶
                    </span>
                  </button>
                </li>
              );
            })}
          </ol>
        )}
      </section>
    </article>
  );
}
