/**
 * Request mapping for the shared audio player.
 *
 * Kept free of React/PlayerProvider imports so the mapping can be unit tested
 * and reused by other library surfaces (e.g. the mini-player). The target
 * shape is the documented `PlayRequest` in `@/modules/library/audio/types`.
 */

import type { PlayRequest } from '@/modules/library/audio/types';
import type { Chapter } from './types';

export interface LibraryPlaybackRequest {
  /** Asset to start with: the requested chapter's file, or the work asset. */
  assetId: string;
  /** Work id, so the UI can tell which book the player is showing. */
  workId?: string;
  /** Same-origin M4B or HLS playlist URL from the ticket endpoint. */
  url: string;
  title: string;
  author?: string | null;
  durationSeconds: number;
  startPositionSeconds: number;
  isHls?: boolean;
  chapters?: Chapter[];
}

/** Convert the library's request to the engine's `PlayRequest`. */
export function toPlayRequest(request: LibraryPlaybackRequest): PlayRequest {
  return {
    url: request.url,
    mediaId: request.assetId,
    assetId: request.assetId,
    ...(request.workId ? { workId: request.workId } : {}),
    title: request.title,
    artist: request.author ?? 'Unknown author',
    durationMs: Math.round(request.durationSeconds * 1000),
    startPositionMs: Math.round(request.startPositionSeconds * 1000),
    rate: 1,
    isHls: Boolean(request.isHls),
    chapters: (request.chapters ?? []).map((chapter) => ({
      ...(chapter.id ? { id: chapter.id } : {}),
      title: chapter.title,
      startMs: Math.round(chapter.startSeconds * 1000),
      endMs: Math.round(chapter.endSeconds * 1000),
      assetId: chapter.assetId ?? null,
    })),
  };
}
