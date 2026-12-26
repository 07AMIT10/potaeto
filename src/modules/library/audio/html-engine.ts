/**
 * HTML `<audio>` engine for the web/PWA and desktop Tauri.
 *
 * Exactly one element per engine instance, `preload="metadata"`, and no Web
 * Audio / `decodeAudioData`: a 12-hour single file must stream with HTTP Range
 * requests, not be downloaded into memory. The ticketed URL is used verbatim so
 * ranged requests and path-ticket HLS playlists keep working.
 */

import {
  clearMediaSession,
  setActionHandlers,
  setMediaMetadata,
  setPlaybackStateSafe,
  setPositionStateSafe,
} from './media-session';
import {
  clampPosition,
  clampRate,
  idlePlayerState,
  type AudioEngine,
  type PlayRequest,
  type PlayerState,
} from './types';

export interface HtmlAudioEngineOptions {
  /** Injection point for tests; a fresh element is created otherwise. */
  element?: HTMLAudioElement;
}

/** Classify a `MediaError` (plus `networkState`) into a stable code. */
export function classifyMediaError(
  error: MediaError | null,
  networkState: number = 0,
): string {
  if (!error) {
    // NETWORK_NO_SOURCE with no MediaError still means the source is unusable.
    return networkState === 3 ? 'unsupported' : 'unknown';
  }
  switch (error.code) {
    case 1:
      return 'aborted';
    case 2:
      return 'network';
    case 3:
      return 'decode';
    case 4:
      return 'unsupported';
    default:
      return 'unknown';
  }
}

function createAudioElement(): HTMLAudioElement {
  const audio = document.createElement('audio');
  audio.preload = 'metadata';
  // Same-origin tickets and ranged streaming: never force CORS mode.
  audio.setAttribute('playsinline', 'true');
  return audio;
}

export class HtmlAudioEngine implements AudioEngine {
  private readonly audio: HTMLAudioElement;
  private readonly listeners = new Set<(state: PlayerState) => void>();
  private request: PlayRequest | null = null;
  private state: PlayerState = idlePlayerState();
  private pendingSeekMs: number | null = null;
  private sleepTimer: ReturnType<typeof setTimeout> | null = null;
  private lastPositionStateAt = 0;
  private cleanupMediaSession: (() => void) | null = null;
  private disposed = false;
  private readonly handlers: Array<[keyof HTMLMediaElementEventMap, EventListener]> = [];

  constructor(options: HtmlAudioEngineOptions = {}) {
    this.audio = options.element ?? createAudioElement();
    this.audio.preload = 'metadata';
    this.bind();
    this.cleanupMediaSession = setActionHandlers({
      play: () => {
        void this.play();
      },
      pause: () => {
        void this.pause();
      },
      stop: () => {
        void this.pause();
      },
      seekbackward: (offsetMs) => {
        void this.seek(this.state.positionMs - offsetMs);
      },
      seekforward: (offsetMs) => {
        void this.seek(this.state.positionMs + offsetMs);
      },
      seekto: (positionMs) => {
        void this.seek(positionMs);
      },
    });
  }

  /** The single underlying element (tests and diagnostics only). */
  getElement(): HTMLAudioElement {
    return this.audio;
  }

  getState(): Promise<PlayerState> {
    return Promise.resolve({ ...this.state });
  }

  onState(callback: (state: PlayerState) => void): () => void {
    this.listeners.add(callback);
    return () => {
      this.listeners.delete(callback);
    };
  }

  load(request: PlayRequest): Promise<PlayerState> {
    if (this.disposed) return Promise.resolve({ ...this.state });
    this.request = request;
    this.pendingSeekMs = request.startPositionMs > 0 ? request.startPositionMs : null;

    setMediaMetadata(request);
    setPlaybackStateSafe({ ...this.state, status: 'loading' });

    this.update({
      status: 'loading',
      isPlaying: false,
      buffering: false,
      mediaId: request.mediaId,
      durationMs: request.durationMs,
      positionMs: request.startPositionMs,
      rate: clampRate(request.rate),
      error: undefined,
      bufferedMs: undefined,
    });

    try {
      this.audio.pause();
      this.audio.playbackRate = clampRate(request.rate);
      this.audio.defaultPlaybackRate = clampRate(request.rate);
      this.audio.src = request.url;
      this.audio.load();
    } catch (error) {
      this.fail(error instanceof Error ? error.message : 'load-failed');
    }

    return Promise.resolve({ ...this.state });
  }

  async play(): Promise<PlayerState> {
    if (this.disposed || !this.audio.src) return { ...this.state };
    try {
      await this.audio.play();
    } catch (error) {
      // AbortError means a newer load/seek superseded this play() call.
      const name = error instanceof Error ? error.name : '';
      if (name === 'AbortError') return { ...this.state };
      if (name === 'NotAllowedError') {
        this.update({ status: 'paused', isPlaying: false, buffering: false, error: 'autoplay-blocked' });
        return { ...this.state };
      }
      this.fail(name || 'play-failed');
    }
    return { ...this.state };
  }

  pause(): Promise<PlayerState> {
    if (this.disposed) return Promise.resolve({ ...this.state });
    try {
      this.audio.pause();
    } catch {
      // Ignore: pausing a detached element is a no-op.
    }
    this.update({ status: 'paused', isPlaying: false, buffering: false });
    return Promise.resolve({ ...this.state });
  }

  seek(positionMs: number): Promise<PlayerState> {
    if (this.disposed) return Promise.resolve({ ...this.state });
    const target = clampPosition(positionMs, this.state.durationMs);
    if (this.audio.readyState === 0) {
      this.pendingSeekMs = target;
    } else {
      try {
        this.audio.currentTime = target / 1000;
      } catch {
        this.pendingSeekMs = target;
      }
    }
    this.update({ positionMs: target });
    return Promise.resolve({ ...this.state });
  }

  setRate(rate: number): Promise<PlayerState> {
    if (this.disposed) return Promise.resolve({ ...this.state });
    const next = clampRate(rate);
    try {
      this.audio.playbackRate = next;
      this.audio.defaultPlaybackRate = next;
    } catch {
      // Ignore unsupported rates.
    }
    this.update({ rate: next });
    return Promise.resolve({ ...this.state });
  }

  setSleepTimer(durationMs: number | null): Promise<void> {
    if (this.sleepTimer !== null) {
      clearTimeout(this.sleepTimer);
      this.sleepTimer = null;
    }
    if (durationMs === null || !Number.isFinite(durationMs) || durationMs <= 0) {
      return Promise.resolve();
    }
    this.sleepTimer = setTimeout(() => {
      this.sleepTimer = null;
      void this.pause();
    }, durationMs);
    return Promise.resolve();
  }

  async dispose(): Promise<void> {
    if (this.disposed) return;
    this.disposed = true;
    if (this.sleepTimer !== null) {
      clearTimeout(this.sleepTimer);
      this.sleepTimer = null;
    }
    this.unbind();
    this.cleanupMediaSession?.();
    this.cleanupMediaSession = null;
    clearMediaSession();
    try {
      this.audio.pause();
      this.audio.removeAttribute('src');
      this.audio.load();
    } catch {
      // Ignore.
    }
    this.listeners.clear();
    this.state = idlePlayerState();
  }

  private bind(): void {
    this.on('loadedmetadata', () => {
      this.readDuration();
      const pending = this.pendingSeekMs;
      this.pendingSeekMs = null;
      if (pending !== null && pending > 0) {
        try {
          this.audio.currentTime = clampPosition(pending, this.state.durationMs) / 1000;
        } catch {
          // The next seek() retries once the element accepts a position.
        }
      }
      this.update({ positionMs: this.audio.currentTime * 1000 });
    });

    this.on('durationchange', () => this.readDuration());

    this.on('timeupdate', () => {
      this.update({
        positionMs: this.audio.currentTime * 1000,
        buffering: false,
      });
      this.refreshPositionState();
    });

    this.on('progress', () => {
      const buffered = this.audio.buffered;
      if (buffered.length === 0) return;
      this.update({ bufferedMs: buffered.end(buffered.length - 1) * 1000 });
    });

    this.on('loadstart', () => {
      if (this.state.status === 'idle') return;
      this.update({ status: 'loading', isPlaying: false, buffering: false });
    });

    this.on('play', () => {
      this.update({ status: 'playing', isPlaying: true, buffering: false, error: undefined });
    });

    this.on('playing', () => {
      this.update({ status: 'playing', isPlaying: true, buffering: false });
    });

    this.on('waiting', () => {
      this.update({ status: 'buffering', buffering: true });
    });

    this.on('canplay', () => {
      if (this.state.status === 'buffering') {
        this.update({
          status: this.audio.paused ? 'paused' : 'playing',
          buffering: false,
          isPlaying: !this.audio.paused,
        });
      }
    });

    this.on('pause', () => {
      if (this.state.status === 'error') return;
      this.update({ status: 'paused', isPlaying: false, buffering: false });
    });

    this.on('ended', () => {
      this.update({ status: 'ended', isPlaying: false, buffering: false });
    });

    this.on('ratechange', () => {
      this.update({ rate: this.audio.playbackRate });
    });

    this.on('error', () => {
      const error = this.audio.error;
      const code = classifyMediaError(error, this.audio.networkState);
      // ABORTED comes from swapping `src` while a request is in flight.
      if (code === 'aborted') return;
      this.fail(code);
    });
  }

  private on(type: keyof HTMLMediaElementEventMap, listener: EventListener): void {
    this.audio.addEventListener(type, listener);
    this.handlers.push([type, listener]);
  }

  private unbind(): void {
    for (const [type, listener] of this.handlers) {
      this.audio.removeEventListener(type, listener);
    }
    this.handlers.length = 0;
  }

  private readDuration(): void {
    const seconds = this.audio.duration;
    if (Number.isFinite(seconds) && seconds > 0) {
      this.update({ durationMs: seconds * 1000 });
    }
  }

  /** Media Session gets at most one scrubber update per second. */
  private refreshPositionState(): void {
    const now = Date.now();
    if (now - this.lastPositionStateAt < 1000) return;
    this.lastPositionStateAt = now;
    setPositionStateSafe(this.state);
  }

  private update(patch: Partial<PlayerState>): void {
    this.state = { ...this.state, ...patch };
    setPlaybackStateSafe(this.state);
    for (const listener of [...this.listeners]) {
      try {
        listener(this.state);
      } catch {
        // A broken subscriber must not stop audio.
      }
    }
  }

  private fail(code: string): void {
    this.update({ status: 'error', isPlaying: false, buffering: false, error: code });
  }
}
