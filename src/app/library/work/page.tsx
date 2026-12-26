'use client';

import { Suspense, useCallback, useEffect, useMemo, useState } from 'react';
import Link from 'next/link';
import { useSearchParams } from 'next/navigation';
import { useCore } from '@/components/providers/CoreProvider';
import { WorkDetail, type PlayOptions } from '@/modules/library/components/WorkDetail';
import { useLibraryPlayback } from '@/modules/library/components/useLibraryPlayback';
import { LibraryApi } from '@/modules/library/lib/api';
import type { Bookmark, WorkDetail as WorkDetailData } from '@/modules/library/lib/types';

function WorkView({ api }: { api: LibraryApi }) {
  const searchParams = useSearchParams();
  const workId = searchParams.get('id') ?? '';
  const playback = useLibraryPlayback();

  const [work, setWork] = useState<WorkDetailData | null>(null);
  const [bookmarks, setBookmarks] = useState<Bookmark[]>([]);
  const [loading, setLoading] = useState(Boolean(workId));
  const [error, setError] = useState<string | null>(null);
  const [bookmarksLoading, setBookmarksLoading] = useState(false);
  const [playBusy, setPlayBusy] = useState(false);
  const [playError, setPlayError] = useState<string | null>(null);

  const loadBookmarks = useCallback(async () => {
    if (!workId) return;
    setBookmarksLoading(true);
    try {
      setBookmarks(await api.listBookmarks(workId));
    } catch {
      // Bookmark support is additive; a missing endpoint must not hide the book.
      setBookmarks([]);
    } finally {
      setBookmarksLoading(false);
    }
  }, [api, workId]);

  const load = useCallback(async () => {
    if (!workId) {
      setLoading(false);
      setWork(null);
      return;
    }
    setLoading(true);
    setError(null);
    try {
      setWork(await api.getWork(workId));
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to load this book');
    } finally {
      setLoading(false);
    }
  }, [api, workId]);

  useEffect(() => {
    void load();
    void loadBookmarks();
  }, [load, loadBookmarks]);

  useEffect(() => {
    if (work?.title) {
      document.title = `${work.title} · Potaetoverse`;
    }
  }, [work?.title]);

  const play = useCallback(
    async (options?: PlayOptions) => {
      if (!work) return;
      setPlayError(null);

      if (!playback.available) {
        setPlayError('The audio player is still loading. Try again in a moment.');
        return;
      }

      const chapters = work.chapters;
      // A chapter-per-file book has one distinct asset per chapter (and every
      // chapter marker starts at 0 s). Single-file books share one asset.
      const distinctAssets = new Set(
        chapters.map((chapter) => chapter.assetId).filter((id): id is string => Boolean(id)),
      );
      const chapterPerFile = distinctAssets.size > 1;
      const progress = work.progress;

      const requestedChapter =
        (options?.chapterId
          ? chapters.find((chapter) => chapter.id === options.chapterId)
          : undefined) ??
        (options?.assetId
          ? chapters.find((chapter) => chapter.assetId === options.assetId)
          : undefined) ??
        null;
      const resumeChapter = progress
        ? chapters.find((chapter) => chapter.id === progress.chapterId) ??
          chapters.find(
            (chapter) => chapter.assetId && chapter.assetId === progress.assetId,
          ) ??
          null
        : null;

      let chapter = requestedChapter;
      let startPosition = options?.positionSeconds;

      if (!chapter && startPosition === undefined) {
        // Resume: prefer the saved chapter/asset, then the first playable one.
        chapter =
          resumeChapter ??
          chapters.find((item) => Boolean(item.assetId)) ??
          chapters[0] ??
          null;
        startPosition = progress?.positionSeconds ?? chapter?.startSeconds ?? 0;
      } else if (!chapter && startPosition === 0) {
        chapter = chapters[0] ?? null;
      } else if (!chapter && startPosition !== undefined) {
        // A position without a chapter (e.g. an old bookmark): locate it.
        chapter =
          chapters.find(
            (item) =>
              startPosition! >= item.startSeconds &&
              (item.endSeconds <= 0 || startPosition! < item.endSeconds),
          ) ?? null;
        if (chapterPerFile && chapter?.assetId && !requestedChapter) {
          // Per-file positions restart at 0 inside the chapter's asset.
          startPosition = Math.max(0, startPosition! - chapter.startSeconds);
        }
      }

      const assetId = chapter?.assetId || work.assetId;
      if (!assetId) {
        setPlayError('This book has no playable audio yet. Check the import status on the Add screen.');
        return;
      }

      const startSeconds = Math.max(0, startPosition ?? 0);
      // Prefer the single-file M4B for broad web/PWA support; HLS is the
      // fallback when only the segmented variant exists. Chapter files are
      // MP3s served by the M4B (original) ticket endpoint.
      const variant = chapterPerFile
        ? 'm4b'
        : work.variants.m4b || !work.variants.hls
          ? 'm4b'
          : 'hls';

      setPlayBusy(true);
      try {
        let ticket;
        try {
          ticket = await api.getTicket(assetId, variant);
        } catch (firstError) {
          if (variant === 'm4b' && (chapterPerFile || work.variants.hls)) {
            ticket = await api.getTicket(assetId, 'hls');
          } else {
            throw firstError;
          }
        }

        await playback.play({
          assetId,
          workId: work.id,
          url: ticket.url,
          title: work.title,
          author: work.author,
          durationSeconds:
            ticket.durationSeconds ||
            (chapter
              ? Math.max(0, chapter.endSeconds - chapter.startSeconds)
              : 0) ||
            work.totalSeconds,
          startPositionSeconds: startSeconds,
          isHls: ticket.url.includes('/hls/'),
          chapters,
        });
      } catch (err) {
        setPlayError(err instanceof Error ? err.message : 'Could not start playback');
      } finally {
        setPlayBusy(false);
      }
    },
    [api, playback, work],
  );

  const addBookmark = useCallback(async () => {
    if (!work?.progress) return;
    try {
      await api.createBookmark(work.id, {
        positionSeconds: work.progress.positionSeconds,
        assetId: work.progress.assetId ?? work.assetId,
        chapterId: work.progress.chapterId,
      });
      await loadBookmarks();
    } catch (err) {
      setPlayError(err instanceof Error ? err.message : 'Could not save that bookmark');
    }
  }, [api, loadBookmarks, work]);

  const deleteBookmark = useCallback(
    async (bookmarkId: string) => {
      try {
        await api.deleteBookmark(bookmarkId);
        setBookmarks((rows) => rows.filter((row) => row.id !== bookmarkId));
      } catch (err) {
        setPlayError(err instanceof Error ? err.message : 'Could not delete that bookmark');
      }
    },
    [api],
  );

  return (
    <main className="min-h-screen flex flex-col max-w-3xl mx-auto w-full px-3 sm:px-6 py-4 sm:py-6 pt-safe pb-safe">
      <nav className="flex items-center justify-between pb-4 sm:pb-6 border-b border-[var(--card-border)] mb-4 sm:mb-6">
        <div className="flex min-w-0 items-center gap-2">
          <Link href="/" className="text-xl font-bold text-potato-600 hover:opacity-80 transition-opacity">
            Potaeto
          </Link>
          <span className="text-[var(--muted)]">/</span>
          <Link href="/library" className="text-sm font-semibold text-[var(--muted)] hover:text-potato-600">
            Audiobooks
          </Link>
        </div>
        <Link href="/library/add" className="btn-secondary text-xs px-3 py-1.5">
          ＋ Add books
        </Link>
      </nav>

      <WorkDetail
        work={work}
        loading={loading}
        error={error}
        onRetry={() => void load()}
        onPlay={(options) => void play(options)}
        playBusy={playBusy}
        playError={playError}
        playerAvailable={playback.available}
        currentChapterIndex={playback.workId === work?.id ? playback.chapterIndex : null}
        bookmarks={bookmarks}
        bookmarksLoading={bookmarksLoading}
        onAddBookmark={() => void addBookmark()}
        onDeleteBookmark={(bookmarkId) => void deleteBookmark(bookmarkId)}
      />
    </main>
  );
}

function WorkPageContent() {
  const { client } = useCore();
  const api = useMemo(() => new LibraryApi(client), [client]);
  return <WorkView api={api} />;
}

function WorkPageFallback() {
  return (
    <main className="min-h-screen flex flex-col items-center justify-center px-6">
      <div className="flex gap-1.5">
        <span className="typing-dot" />
        <span className="typing-dot" style={{ animationDelay: '150ms' }} />
        <span className="typing-dot" style={{ animationDelay: '300ms' }} />
      </div>
      <span className="sr-only">Loading book…</span>
    </main>
  );
}

export default function WorkPage() {
  return (
    <Suspense fallback={<WorkPageFallback />}>
      <WorkPageContent />
    </Suspense>
  );
}
