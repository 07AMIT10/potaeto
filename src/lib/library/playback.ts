/**
 * Request mapping for the shared audio player.
 *
 * Kept free of React/PlayerProvider imports so the mapping can be unit tested
 * and reused by other library surfaces (e.g. the mini-player). The target
 * shape is the documented `PlayRequest` in `@/lib/audio/types`.
 */

import type { PlayRequest } from '@/lib/audio/types';
import type { Chapter } from './types';

export interface LibraryPlaybackRequest {
  assetId: string;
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
    title: request.title,
    artist: request.author ?? 'Unknown author',
    durationMs: Math.round(request.durationSeconds * 1000),
    startPositionMs: Math.round(request.startPositionSeconds * 1000),
    rate: 1,
    isHls: Boolean(request.isHls),
    chapters: (request.chapters ?? []).map((chapter) => ({
      title: chapter.title,
      startMs: Math.round(chapter.startSeconds * 1000),
      endMs: Math.round(chapter.endSeconds * 1000),
    })),
  };
}
