'use client';

import { Suspense, useCallback, useEffect, useMemo, useState } from 'react';
import Link from 'next/link';
import { useSearchParams } from 'next/navigation';
import { useCore } from '@/components/providers/CoreProvider';
import { WorkDetail, type PlayOptions } from '@/components/library/WorkDetail';
import { useLibraryPlayback } from '@/components/library/useLibraryPlayback';
import { LibraryApi } from '@/lib/library/api';
import type { Bookmark, WorkDetail as WorkDetailData } from '@/lib/library/types';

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

      const assetId = work.assetId;
      if (!assetId) {
        setPlayError('This book has no playable audio yet. Check the import status on the Add screen.');
        return;
      }

      const startPosition = Math.max(
        0,
        options?.positionSeconds ?? work.progress?.positionSeconds ?? 0,
      );
      // Prefer the single-file M4B for broad web/PWA support; HLS is the
      // fallback when only the segmented variant exists.
      const variant = work.variants.m4b || !work.variants.hls ? 'm4b' : 'hls';

      setPlayBusy(true);
      try {
        let ticket;
        try {
          ticket = await api.getTicket(assetId, variant);
        } catch (firstError) {
          if (variant === 'm4b' && work.variants.hls) {
            ticket = await api.getTicket(assetId, 'hls');
          } else {
            throw firstError;
          }
        }

        await playback.play({
          assetId,
          url: ticket.url,
          title: work.title,
          author: work.author,
          durationSeconds: ticket.durationSeconds || work.totalSeconds,
          startPositionSeconds: startPosition,
          isHls: ticket.url.includes('/hls/'),
          chapters: work.chapters,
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
