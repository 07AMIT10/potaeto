'use client';

import { useCallback, useMemo, type ReactNode } from 'react';
import { useCore } from '@/components/providers/CoreProvider';
import type { Bookmark } from '@/modules/library/audio/store';
import type { PlayRequest } from '@/modules/library/audio/types';
import { LibraryApi } from '@/modules/library/lib/api';
import { PlayerProvider } from './PlayerProvider';

/**
 * Library-wide player shell.
 *
 * Mounted once by `src/app/library/layout.tsx` so navigating between the
 * library, a book, and the add screen never tears down the audio engine or the
 * mini player. The native Android service keeps playing independently; this
 * shell only keeps the React store and UI attached.
 *
 * Chapter-per-MP3 books need a URL per chapter. The shell owns one `LibraryApi`
 * built from the shared `CoreClient` and resolves each chapter asset's ticket
 * lazily when the player advances. Multi-file assets are MP3s; the `m4b` ticket
 * endpoint serves the original file with its own MIME type, so it is the right
 * call for both formats.
 */
export function LibraryShell({ children }: { children: ReactNode }) {
  const { client } = useCore();
  const api = useMemo(() => new LibraryApi(client), [client]);
  const resolveChapterUrl = useCallback(
    (assetId: string) => api.getTicket(assetId, 'm4b').then((ticket) => ticket.url),
    [api],
  );
  const onBookmark = useCallback(
    (bookmark: Bookmark, request: PlayRequest | null) => {
      const workId = request?.workId;
      if (!workId) return;
      void api
        .createBookmark(workId, {
          positionSeconds: Math.max(0, Math.round(bookmark.positionMs / 1000)),
          assetId: request?.assetId ?? null,
        })
        .catch(() => {
          // Keep the local bookmark when the core is offline.
        });
    },
    [api],
  );

  return (
    <PlayerProvider
      progressClient={client}
      playerClient={client}
      resolveChapterUrl={resolveChapterUrl}
      onBookmark={onBookmark}
    >
      {children}
    </PlayerProvider>
  );
}
