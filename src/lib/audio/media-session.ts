/**
 * Thin, defensive wrappers around the Media Session API.
 *
 * Safari (and older Chromium) throw for unsupported actions and reject
 * `setPositionState` for invalid durations, so every call is feature-detected
 * and swallowed. The player must keep working when the lock-screen surface is
 * unavailable.
 */

import type { PlayRequest, PlayerState } from './types';

export interface MediaSessionHandlers {
  play?: () => void;
  pause?: () => void;
  stop?: () => void;
  seekbackward?: (offsetMs: number) => void;
  seekforward?: (offsetMs: number) => void;
  seekto?: (positionMs: number) => void;
}

/** The Media Session object, or `null` on unsupported runtimes. */
export function getMediaSession(): MediaSession | null {
  if (typeof navigator === 'undefined') return null;
  const session = (navigator as Navigator & { mediaSession?: MediaSession }).mediaSession;
  return session ?? null;
}

export function isMediaSessionSupported(): boolean {
  return getMediaSession() !== null;
}

function artwork(url: string | undefined): MediaImage[] {
  if (!url) return [];
  return [{ src: url }];
}

/** Publish title/author/cover to the OS lock screen and notification shade. */
export function setMediaMetadata(request: PlayRequest): void {
  const session = getMediaSession();
  if (!session || typeof MediaMetadata === 'undefined') return;
  try {
    session.metadata = new MediaMetadata({
      title: request.title,
      artist: request.artist,
      album: request.title,
      artwork: artwork(request.artworkUrl),
    });
  } catch {
    // Metadata is cosmetic; never break playback.
  }
}

/** `playing` | `paused` | `none`; ignored where unsupported. */
export function setPlaybackStateSafe(state: PlayerState): void {
  const session = getMediaSession();
  if (!session) return;
  try {
    if (state.status === 'playing') {
      session.playbackState = 'playing';
    } else if (
      state.status === 'paused' ||
      state.status === 'buffering' ||
      state.status === 'ended'
    ) {
      session.playbackState = 'paused';
    } else if (state.status === 'idle') {
      session.playbackState = 'none';
    }
  } catch {
    // Ignore unsupported playback states.
  }
}

/**
 * Report the scrubber position. Browsers reject inconsistent values, so clamp
 * everything into `[0, duration]` first and drop reports without a duration.
 */
export function setPositionStateSafe(state: PlayerState): void {
  const session = getMediaSession();
  if (!session || typeof session.setPositionState !== 'function') return;
  const duration = state.durationMs / 1000;
  if (!Number.isFinite(duration) || duration <= 0) return;
  const position = Math.min(Math.max(state.positionMs / 1000, 0), duration);
  const rate = Number.isFinite(state.rate) && state.rate > 0 ? state.rate : 1;
  try {
    session.setPositionState({ duration, position, playbackRate: rate });
  } catch {
    // Ignore invalid state; the next tick will try again.
  }
}

/**
 * Register actions, one try/catch each. Returns a cleanup that clears the
 * actions it managed to install.
 */
export function setActionHandlers(handlers: MediaSessionHandlers): () => void {
  const session = getMediaSession();
  if (!session || typeof session.setActionHandler !== 'function') return () => {};

  const registered: MediaSessionAction[] = [];
  const register = (
    action: MediaSessionAction,
    handler: ((details: MediaSessionActionDetails) => void) | null,
  ) => {
    try {
      session.setActionHandler(action, handler);
      registered.push(action);
    } catch {
      // Action unsupported on this browser.
    }
  };

  if (handlers.play) register('play', () => handlers.play?.());
  if (handlers.pause) register('pause', () => handlers.pause?.());
  if (handlers.stop) register('stop', () => handlers.stop?.());
  if (handlers.seekbackward) {
    register('seekbackward', (details) =>
      handlers.seekbackward?.(details.seekOffset ? details.seekOffset * 1000 : 30_000),
    );
  }
  if (handlers.seekforward) {
    register('seekforward', (details) =>
      handlers.seekforward?.(details.seekOffset ? details.seekOffset * 1000 : 30_000),
    );
  }
  if (handlers.seekto) {
    register('seekto', (details) => {
      if (typeof details.seekTime === 'number') {
        handlers.seekto?.((details.seekTime ?? 0) * 1000);
      }
    });
  }

  return () => {
    for (const action of registered) {
      try {
        session.setActionHandler(action, null);
      } catch {
        // Already gone.
      }
    }
  };
}

/** Drop metadata and actions when the engine is torn down. */
export function clearMediaSession(): void {
  const session = getMediaSession();
  if (!session) return;
  try {
    session.metadata = null;
    session.playbackState = 'none';
  } catch {
    // Ignore.
  }
}
