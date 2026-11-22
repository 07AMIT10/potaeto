'use client';

/**
 * Adapter between the library UI and the shared `PlayerProvider` owned by the
 * audio-engine agent.
 *
 * The provider exposes one engine per client (native Media3 on Android Tauri,
 * `<audio>` in the web/PWA) and accepts the documented `PlayRequest` produced
 * by `toPlayRequest` in `@/lib/library/playback`.
 *
 * The work page mounts `<PlayerProvider>` once; this hook only consumes it.
 * If its hook/request names change during integration, only this adapter needs
 * to follow.
 */

import { usePlayer } from '@/components/library/PlayerProvider';
import type { LibraryPlaybackRequest } from '@/lib/library/playback';
import { toPlayRequest } from '@/lib/library/playback';

export type { LibraryPlaybackRequest };

export interface LibraryPlayback {
  /** True once the provider (and therefore an engine) is mounted. */
  available: true;
  play: (request: LibraryPlaybackRequest) => Promise<void>;
}

export function useLibraryPlayback(): LibraryPlayback {
  const player = usePlayer();

  const play = async (request: LibraryPlaybackRequest): Promise<void> => {
    await player.play(toPlayRequest(request));
  };

  return { available: true, play };
}
