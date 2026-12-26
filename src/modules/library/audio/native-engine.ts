/**
 * Native Android engine backed by the `tauri-plugin-audiobook` Media3 service.
 *
 * The Rust/Kotlin side is the source of truth for playback state and pushes it
 * through an `audiobook` / `state` plugin listener. If the bridge cannot be
 * initialised (plugin missing, capability denied, desktop WebView) every call
 * permanently degrades to `HtmlAudioEngine` so a book still plays.
 */

import {
  AUDIOBOOK_COMMANDS,
  AUDIOBOOK_STATE_EVENT,
  loadAudiobookBridge,
  type AudiobookBridge,
  type AudiobookConfigureArgs,
  type AudiobookNativePlayRequest,
  type AudiobookNativeState,
} from '@/modules/library/native/audiobook';
import { resolveCoreBaseUrl } from '@/lib/core/config';
import { HtmlAudioEngine } from './html-engine';
import {
  clampPosition,
  clampRate,
  idlePlayerState,
  type AudioEngine,
  type PlayRequest,
  type PlayerState,
  type PlayerStatus,
} from './types';

const KNOWN_STATUSES: PlayerStatus[] = [
  'idle',
  'loading',
  'playing',
  'paused',
  'buffering',
  'ended',
  'error',
];

function asRecord(raw: unknown): Record<string, unknown> {
  return typeof raw === 'object' && raw !== null ? (raw as Record<string, unknown>) : {};
}

function firstNumber(record: Record<string, unknown>, keys: string[]): number | null {
  for (const key of keys) {
    const value = record[key];
    if (typeof value === 'number' && Number.isFinite(value)) return value;
    if (typeof value === 'string' && value.trim() && Number.isFinite(Number(value))) {
      return Number(value);
    }
  }
  return null;
}

function firstString(record: Record<string, unknown>, keys: string[]): string | null {
  for (const key of keys) {
    const value = record[key];
    if (typeof value === 'string' && value) return value;
  }
  return null;
}

function firstBoolean(record: Record<string, unknown>, keys: string[]): boolean | null {
  for (const key of keys) {
    const value = record[key];
    if (typeof value === 'boolean') return value;
    if (value === 'true') return true;
    if (value === 'false') return false;
  }
  return null;
}

function normalizeStatus(raw: string | null, previous: PlayerState): PlayerStatus {
  if (!raw) return previous.status;
  const value = raw.toLowerCase();
  if (KNOWN_STATUSES.includes(value as PlayerStatus)) return value as PlayerStatus;
  // Media3/Kotlin state names.
  if (value === 'ready' || value === 'idle') return value === 'ready' ? 'paused' : 'idle';
  if (value === 'preparing' || value === 'initializing') return 'loading';
  if (value === 'ended' || value === 'completed') return 'ended';
  if (value === 'failed' || value === 'error') return 'error';
  return previous.status;
}

/**
 * Map a native `AudioState` JSON payload onto `PlayerState`.
 *
 * Tolerant by design: camelCase and snake_case are both accepted, numbers may
 * arrive as strings from JNI, and missing fields inherit from `previous` so a
 * sparse event cannot reset the scrubber to zero.
 */
export function mapNativeState(raw: unknown, previous?: PlayerState): PlayerState {
  const base = previous ?? idlePlayerState();
  const record = asRecord(raw);
  const status = normalizeStatus(firstString(record, ['status', 'state']), base);

  const position = firstNumber(record, ['positionMs', 'position_ms', 'position']);
  const duration = firstNumber(record, ['durationMs', 'duration_ms', 'duration']);
  const buffered = firstNumber(record, ['bufferedMs', 'buffered_ms', 'buffered']);
  const rate = firstNumber(record, ['rate', 'speed', 'playbackRate', 'playback_rate']);
  const mediaId = firstString(record, ['mediaId', 'media_id']);
  const errorText = firstString(record, ['error', 'errorMessage', 'error_message']);
  const isPlayingRaw = firstBoolean(record, ['isPlaying', 'is_playing']);
  const bufferingRaw = firstBoolean(record, ['buffering', 'isBuffering', 'is_buffering', 'isLoading']);

  const durationMs =
    duration !== null && duration >= 0 ? Math.round(duration) : base.durationMs;
  const positionMs = clampPosition(
    position !== null ? position : base.positionMs,
    durationMs,
  );
  const isPlaying =
    isPlayingRaw ?? (status === 'playing' || status === 'buffering');
  const buffering = bufferingRaw ?? status === 'buffering';

  return {
    status,
    isPlaying,
    buffering,
    positionMs,
    durationMs,
    ...(buffered !== undefined && buffered !== null
      ? { bufferedMs: Math.round(buffered) }
      : base.bufferedMs !== undefined
        ? { bufferedMs: base.bufferedMs }
        : {}),
    rate: rate !== null ? clampRate(rate) : base.rate,
    ...(mediaId ?? base.mediaId ? { mediaId: mediaId ?? base.mediaId } : {}),
    ...(errorText ? { error: errorText } : {}),
  };
}

/** Convert a `PlayRequest` into the plugin's `request` payload. */
export function toNativePlayRequest(request: PlayRequest): AudiobookNativePlayRequest {
  return {
    url: request.url,
    mediaId: request.mediaId,
    title: request.title,
    artist: request.artist,
    ...(request.artworkUrl ? { artworkUrl: request.artworkUrl } : {}),
    durationMs: request.durationMs,
    startPositionMs: request.startPositionMs,
    rate: clampRate(request.rate),
    isHls: request.isHls,
    chapters: request.chapters.map((chapter) => ({
      title: chapter.title,
      startMs: chapter.startMs,
    })),
    ...(request.chapterId ? { chapterId: request.chapterId } : {}),
  };
}

const DEVICE_TOKEN_STORAGE_KEY = 'potaeto_device_token';

/**
 * Core access for the native progress reporter. `null` when the WebView has no
 * base URL or device token yet (unpaired, storage blocked, server render): the
 * plugin then runs without background progress reporting.
 */
function buildConfigureArgs(): AudiobookConfigureArgs | null {
  if (typeof window === 'undefined') return null;
  let coreBaseUrl: string | null = null;
  let authToken: string | null = null;
  try {
    coreBaseUrl = resolveCoreBaseUrl() || null;
  } catch {
    coreBaseUrl = null;
  }
  try {
    authToken = window.localStorage.getItem(DEVICE_TOKEN_STORAGE_KEY);
  } catch {
    authToken = null;
  }
  if (!coreBaseUrl || !authToken) return null;
  return { coreBaseUrl, authToken };
}

export interface NativeAudioEngineOptions {
  /** Injection point for tests and for a pre-warmed bridge. */
  loadBridge?: () => Promise<AudiobookBridge>;
  fallback?: HtmlAudioEngine;
  /**
   * Test injection for the `configure` arguments; returning `null` skips the
   * call. Defaults to the core base URL plus the stored device token.
   */
  configureArgsProvider?: () => AudiobookConfigureArgs | null;
}

export class NativeAudioEngine implements AudioEngine {
  private readonly loadBridge: () => Promise<AudiobookBridge>;
  private readonly configureArgsProvider: (() => AudiobookConfigureArgs | null) | null;
  private bridge: AudiobookBridge | null = null;
  private bridgePromise: Promise<boolean> | null = null;
  private fallback: HtmlAudioEngine | null = null;
  private readonly injectedFallback: HtmlAudioEngine | null;
  private listener: { unregister: () => Promise<void> | void } | null = null;
  private readonly listeners = new Set<(state: PlayerState) => void>();
  private state: PlayerState = idlePlayerState();
  private request: PlayRequest | null = null;
  private disposed = false;

  constructor(options: NativeAudioEngineOptions = {}) {
    this.loadBridge = options.loadBridge ?? loadAudiobookBridge;
    this.configureArgsProvider = options.configureArgsProvider ?? null;
    this.injectedFallback = options.fallback ?? null;
  }

  async getState(): Promise<PlayerState> {
    if (this.fallback) return this.fallback.getState();
    // The bridge is usually cold here (no load/play yet, e.g. on mount): warm
    // it so a native session that is already playing is reported. On web or
    // desktop `ensureBridge` degrades to the HTML engine exactly as before.
    if (!this.bridge) {
      const ready = await this.ensureBridge();
      if (!ready) {
        // `this.fallback` may have been set by the degrade inside
        // `ensureBridge`; the assertion defeats the stale null-narrowing.
        const engine = this.fallback as HtmlAudioEngine | null;
        return engine ? engine.getState() : { ...this.state };
      }
    }
    return this.runCommand(AUDIOBOOK_COMMANDS.getState).then((state) => state ?? { ...this.state });
  }

  onState(callback: (state: PlayerState) => void): () => void {
    this.listeners.add(callback);
    return () => {
      this.listeners.delete(callback);
    };
  }

  async load(request: PlayRequest): Promise<PlayerState> {
    this.request = request;
    if (!(await this.ensureBridge())) return this.fallbackLoad(request);
    const state = await this.runCommand(AUDIOBOOK_COMMANDS.play, {
      request: toNativePlayRequest(request),
    });
    if (state) return state;
    return this.fallbackLoad(request);
  }

  async play(): Promise<PlayerState> {
    if (!(await this.ensureBridge())) return this.fallbackPlay();
    // Media3 keeps `playWhenReady` false at STATE_ENDED, so play() alone is a
    // no-op after the book finishes. Rewind first, matching <audio>, whose
    // play() restarts an ended element from zero.
    if (this.state.status === 'ended') {
      const rewound = await this.runCommand(AUDIOBOOK_COMMANDS.seekTo, {
        positionMs: 0,
      });
      if (!rewound) return this.fallbackPlay();
    }
    const state = await this.runCommand(AUDIOBOOK_COMMANDS.resume);
    if (state) return state;
    return this.fallbackPlay();
  }

  async resume(): Promise<PlayerState> {
    return this.play();
  }

  async pause(): Promise<PlayerState> {
    if (!(await this.ensureBridge())) return this.fallbackPause();
    const state = await this.runCommand(AUDIOBOOK_COMMANDS.pause);
    if (state) return state;
    return this.fallbackPause();
  }

  async seek(positionMs: number): Promise<PlayerState> {
    if (!(await this.ensureBridge())) return this.fallbackSeek(positionMs);
    const state = await this.runCommand(AUDIOBOOK_COMMANDS.seekTo, {
      positionMs: clampPosition(positionMs, this.state.durationMs),
    });
    if (state) return state;
    return this.fallbackSeek(positionMs);
  }

  async setRate(rate: number): Promise<PlayerState> {
    const next = clampRate(rate);
    if (!(await this.ensureBridge())) return this.fallbackSetRate(next);
    const state = await this.runCommand(AUDIOBOOK_COMMANDS.setRate, { rate: next });
    if (state) return state;
    return this.fallbackSetRate(next);
  }

  async setSleepTimer(durationMs: number | null): Promise<void> {
    if (!(await this.ensureBridge())) {
      await this.fallbackEngine().setSleepTimer(durationMs);
      return;
    }
    try {
      await this.bridge?.invoke(AUDIOBOOK_COMMANDS.setSleepTimer, {
        durationMs: durationMs ?? 0,
      });
    } catch {
      this.degrade();
      await this.fallbackEngine().setSleepTimer(durationMs);
    }
  }

  async dispose(): Promise<void> {
    if (this.disposed) return;
    this.disposed = true;
    try {
      await this.bridge?.invoke(AUDIOBOOK_COMMANDS.dispose);
    } catch {
      // Plugin may already be gone.
    }
    try {
      await this.listener?.unregister();
    } catch {
      // Ignore.
    }
    this.listener = null;
    await this.fallback?.dispose();
    this.fallback = null;
    this.listeners.clear();
    this.bridge = null;
    this.state = idlePlayerState();
  }

  /**
   * Lazily initialise the plugin. Returns `false` once the engine has degraded,
   * which sends every subsequent call to the HTML engine.
   */
  private ensureBridge(): Promise<boolean> {
    if (this.fallback) return Promise.resolve(false);
    if (this.bridgePromise) return this.bridgePromise;
    this.bridgePromise = (async () => {
      let bridge: AudiobookBridge;
      try {
        bridge = await this.loadBridge();
      } catch {
        this.degrade();
        return false;
      }

      // The plugin bridge is not always ready on a fast start-up. Retry with a
      // short backoff before falling back to the HTML engine.
      for (let attempt = 0; attempt < 6; attempt += 1) {
        try {
          const raw = await bridge.invoke(AUDIOBOOK_COMMANDS.initialize);
          this.bridge = bridge;
          this.publish(mapNativeState(raw, this.state));
          await this.attachListener(bridge);
          await this.configureBridge(bridge);
          return true;
        } catch {
          if (attempt < 5) {
            await new Promise((resolve) =>
              setTimeout(resolve, 120 * (attempt + 1)),
            );
            continue;
          }
          this.degrade();
          return false;
        }
      }
      return false;
    })();
    return this.bridgePromise;
  }

  /**
   * Hand the plugin the core base URL and device token once, so the native
   * reporter can persist progress while the WebView is backgrounded. The token
   * is only passed as a command argument and is never logged. Best-effort: a
   * rejected `configure` must not fail the (already successful) initialization.
   */
  private async configureBridge(bridge: AudiobookBridge): Promise<void> {
    const args = this.configureArgsProvider?.() ?? buildConfigureArgs();
    if (!args) return;
    try {
      await bridge.invoke(AUDIOBOOK_COMMANDS.configure, { ...args });
    } catch {
      // Background progress reporting is optional; playback continues.
    }
  }

  private async attachListener(bridge: AudiobookBridge): Promise<void> {
    try {
      this.listener = await bridge.addPluginListener<AudiobookNativeState>(
        'audiobook',
        AUDIOBOOK_STATE_EVENT,
        (payload) => {
          if (this.fallback) return;
          this.publish(mapNativeState(payload, this.state));
        },
      );
    } catch {
      // A listener is nice-to-have; commands still return state.
      this.listener = null;
    }
  }

  /** Run a plugin command; `null` means "degrade and let the caller fall back". */
  private async runCommand(
    command: string,
    args?: Record<string, unknown>,
  ): Promise<PlayerState | null> {
    try {
      const raw = await this.bridge?.invoke(command, args);
      return this.publish(mapNativeState(raw, this.state));
    } catch {
      this.degrade();
      return null;
    }
  }

  private degrade(): void {
    if (this.fallback) return;
    const fallback = this.injectedFallback ?? new HtmlAudioEngine();
    fallback.onState((state) => {
      if (this.fallback === fallback) this.publish(state);
    });
    this.fallback = fallback;
    this.bridge = null;
    this.listener = null;
  }

  private fallbackEngine(): HtmlAudioEngine {
    if (!this.fallback) this.degrade();
    return this.fallback as HtmlAudioEngine;
  }

  private fallbackRequest(): PlayRequest | null {
    if (!this.request) return null;
    return { ...this.request, startPositionMs: this.state.positionMs };
  }

  private async fallbackLoad(request: PlayRequest): Promise<PlayerState> {
    const engine = this.fallbackEngine();
    const state = await engine.load({ ...request, startPositionMs: request.startPositionMs });
    this.publish(state);
    return state;
  }

  private async fallbackPlay(): Promise<PlayerState> {
    const engine = this.fallbackEngine();
    const pending = this.fallbackRequest();
    if (pending) {
      // The plugin failed after load() succeeded; re-seed the element at the
      // last known position so playback continues instead of restarting.
      await engine.load(pending);
    }
    const state = await engine.play();
    this.publish(state);
    return state;
  }

  private async fallbackPause(): Promise<PlayerState> {
    const state = await this.fallbackEngine().pause();
    this.publish(state);
    return state;
  }

  private async fallbackSeek(positionMs: number): Promise<PlayerState> {
    const engine = this.fallbackEngine();
    if (this.request && !engine.getElement().src) {
      await engine.load({ ...this.request, startPositionMs: positionMs });
    }
    const state = await engine.seek(positionMs);
    this.publish(state);
    return state;
  }

  private async fallbackSetRate(rate: number): Promise<PlayerState> {
    const state = await this.fallbackEngine().setRate(rate);
    this.publish(state);
    return state;
  }

  private publish(state: PlayerState): PlayerState {
    this.state = state;
    for (const listener of [...this.listeners]) {
      try {
        listener(state);
      } catch {
        // Never let a subscriber break playback.
      }
    }
    return state;
  }
}
