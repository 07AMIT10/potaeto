'use client';

/**
 * Adapter between the library UI and the shared `PlayerProvider` owned by the
 * audio-engine agent.
 *
 * The provider exposes one engine per client (native Media3 on Android Tauri,
 * `<audio>` in the web/PWA) and accepts the documented `PlayRequest` produced
 * by `toPlayRequest` in `@/modules/library/lib/playback`.
 *
 * The work page mounts `<PlayerProvider>` once; this hook only consumes it.
 * If its hook/request names change during integration, only this adapter needs
 * to follow.
 */

import { usePlayer } from '@/modules/library/components/PlayerProvider';
import type { Book, Chapter, PlayerState } from '@/modules/library/audio/types';
import type { LibraryPlaybackRequest } from '@/modules/library/lib/playback';
import { toPlayRequest } from '@/modules/library/lib/playback';

export type { LibraryPlaybackRequest };

export interface LibraryPlayback {
  /** True once the provider (and therefore an engine) is mounted. */
  available: true;
  play: (request: LibraryPlaybackRequest) => Promise<void>;
  /** Jump to a chapter in the currently loaded book. */
  playChapter: (index: number) => void;
  state: PlayerState;
  book: Book | null;
  chapters: Chapter[];
  chapterIndex: number;
  chapter: Chapter | null;
  /** Work id of the loaded recording, when the request carried one. */
  workId: string | null;
}

export function useLibraryPlayback(): LibraryPlayback {
  const player = usePlayer();

  const play = async (request: LibraryPlaybackRequest): Promise<void> => {
    await player.play(toPlayRequest(request));
  };

  return {
    available: true,
    play,
    playChapter: player.playChapter,
    state: player.state,
    book: player.book,
    chapters: player.chapters,
    chapterIndex: player.chapterIndex,
    chapter: player.chapter,
    workId: player.store.getRequest()?.workId ?? null,
  };
}
