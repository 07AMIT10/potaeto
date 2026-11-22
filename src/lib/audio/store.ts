'use client';

/**
 * `PlayerStore`: the single source of truth between an `AudioEngine` and React.
 *
 * Two external-store channels keep a 4 Hz `timeupdate` cheap:
 * - **coarse** — status, duration, rate, chapter-quantised position (1 s);
 * - **position** — exact milliseconds, throttled to 4 Hz.
 *
 * The store also owns resume points, local/server progress persistence and the
 * sleep timer (minute countdown or end-of-chapter). All timing goes through an
 * injectable clock so the throttle maths is deterministic in Vitest.
 */

import { createAudioEngine } from './engine';
import type { ProgressSink } from './progress';
import {
  chapterEndMs,
  chapterIndexAt,
  clampPosition,
  clampRate,
  idlePlayerState,
  nextChapterStart,
  previousChapterStart,
  withChapterBounds,
  INITIAL_PLAYER_STATE,
  type AudioEngine,
  type Book,
  type Chapter,
  type PlayRequest,
  type PlayerState,
} from './types';

export const LOCAL_PROGRESS_INTERVAL_MS = 10_000;
export const SERVER_PROGRESS_INTERVAL_MS = 30_000;
export const POSITION_EMIT_INTERVAL_MS = 250;
const CHAPTER_END_EPSILON_MS = 250;
const RESUME_SAVE_MIN_DELTA_MS = 1000;
const MAX_RESUME_AGE_MS = 30 * 24 * 60 * 60 * 1000;
const ENDED_GRACE_MS = 3000;

export interface StorageLike {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
  removeItem(key: string): void;
}

export interface Bookmark {
  positionMs: number;
  chapterTitle: string | null;
  createdAt: number;
}

export interface SleepTimerState {
  active: boolean;
  /** Epoch milliseconds for a minute-based timer. */
  endsAt: number | null;
  endOfChapter: boolean;
  chapterIndex: number | null;
}

export interface PlayerStoreOptions {
  engine?: AudioEngine;
  progress?: ProgressSink | null;
  onBookmark?: (bookmark: Bookmark) => void;
  now?: () => number;
  storage?: StorageLike | null;
  localIntervalMs?: number;
  serverIntervalMs?: number;
}

type Listener = () => void;

function defaultStorage(): StorageLike | null {
  if (typeof window === 'undefined') return null;
  try {
    return window.localStorage;
  } catch {
    return null;
  }
}

function resumeKey(mediaId: string): string {
  return `potaeto.audiobook.resume.${mediaId}`;
}

function bookmarksKey(mediaId: string): string {
  return `potaeto.audiobook.bookmarks.${mediaId}`;
}

/** Read a saved resume point; `0` when absent, stale, or effectively finished. */
export function readResumePosition(
  storage: StorageLike | null,
  mediaId: string,
  durationMs = 0,
  now = Date.now(),
): number {
  if (!storage) return 0;
  try {
    const raw = storage.getItem(resumeKey(mediaId));
    if (!raw) return 0;
    const parsed = JSON.parse(raw) as {
      positionMs?: unknown;
      updatedAt?: unknown;
    };
    const positionMs = Number(parsed.positionMs);
    const updatedAt = Number(parsed.updatedAt);
    if (!Number.isFinite(positionMs) || positionMs <= 0) return 0;
    if (Number.isFinite(updatedAt) && now - updatedAt > MAX_RESUME_AGE_MS) return 0;
    if (durationMs > 0 && positionMs >= durationMs - ENDED_GRACE_MS) return 0;
    return Math.round(positionMs);
  } catch {
    return 0;
  }
}

/** `true` when enough time elapsed for the next progress write. */
export function isDue(lastAt: number, nowAt: number, intervalMs: number): boolean {
  if (lastAt <= 0) return true;
  return nowAt - lastAt >= intervalMs;
}

/** Quantise the coarse channel to whole seconds. */
export function quantizePosition(positionMs: number): number {
  if (!Number.isFinite(positionMs) || positionMs <= 0) return 0;
  return Math.floor(positionMs / 1000) * 1000;
}

/**
 * The current request survives route changes because the engine (native
 * service or the `<audio>` element) keeps playing when a page unmounts.
 */
let lastKnownRequest: PlayRequest | null = null;

export function getLastKnownRequest(): PlayRequest | null {
  return lastKnownRequest;
}

/** Test hook: forget the cross-route request cache. */
export function resetLastKnownRequestForTests(): void {
  lastKnownRequest = null;
}

export class PlayerStore {
  private engine: AudioEngine | null;
  private readonly progress: ProgressSink | null;
  private readonly now: () => number;
  private readonly storage: StorageLike | null;
  private readonly localIntervalMs: number;
  private readonly serverIntervalMs: number;
  private readonly onBookmark: ((bookmark: Bookmark) => void) | null;

  private state: PlayerState = idlePlayerState();
  private coarseSnapshot: PlayerState = idlePlayerState();
  private positionSnapshot = 0;
  private request: PlayRequest | null = lastKnownRequest;

  private readonly coarseListeners = new Set<Listener>();
  private readonly positionListeners = new Set<Listener>();
  private readonly sleepListeners = new Set<Listener>();
  private sleepSnapshot: SleepTimerState = {
    active: false,
    endsAt: null,
    endOfChapter: false,
    chapterIndex: null,
  };

  private engineUnsub: (() => void) | null = null;
  private readonly lifecycle = { bound: false };
  private readonly onPageHide = () => {
    void this.flush({ keepalive: true });
  };
  private readonly onVisibilityChange = () => {
    if (typeof document !== 'undefined' && document.visibilityState === 'hidden') {
      void this.flush({ keepalive: true });
    }
  };

  private lastPositionEmitAt = Number.NEGATIVE_INFINITY;
  private lastLocalSaveAt = 0;
  private lastServerSaveAt = 0;
  private lastPersistedPosition = 0;
  private sleepEndsAt: number | null = null;
  private sleepChapterIndex: number | null = null;
  private bookmarks: Bookmark[] = [];
  private disposed = false;

  constructor(options: PlayerStoreOptions = {}) {
    this.engine = options.engine ?? null;
    this.progress = options.progress ?? null;
    this.now = options.now ?? (() => Date.now());
    this.storage = options.storage !== undefined ? options.storage : defaultStorage();
    this.localIntervalMs = options.localIntervalMs ?? LOCAL_PROGRESS_INTERVAL_MS;
    this.serverIntervalMs = options.serverIntervalMs ?? SERVER_PROGRESS_INTERVAL_MS;
    this.onBookmark = options.onBookmark ?? null;

    this.engineUnsub = this.engine
      ? this.engine.onState((state) => this.applyEngineState(state))
      : null;
    if (this.request) this.loadBookmarksFromStorage(this.request.mediaId);
    this.bindLifecycle();
  }

  /** Create the engine on first client use (never during server prerender). */
  private ensureEngine(): AudioEngine {
    if (!this.engine) this.engine = createAudioEngine();
    return this.engine;
  }

  /** Subscribe to the engine again after a provider remount. */
  attach(): void {
    if (this.disposed || this.engineUnsub) return;
    this.engineUnsub = this.ensureEngine().onState((state) => this.applyEngineState(state));
    this.bindLifecycle();
  }

  /** Stop receiving engine updates without tearing playback down. */
  detach(): void {
    this.engineUnsub?.();
    this.engineUnsub = null;
    this.unbindLifecycle();
  }

  // ---------------------------------------------------------------------------
  // External-store channels (useSyncExternalStore)
  // ---------------------------------------------------------------------------

  subscribe = (listener: Listener): (() => void) => {
    this.coarseListeners.add(listener);
    return () => {
      this.coarseListeners.delete(listener);
    };
  };

  getSnapshot = (): PlayerState => this.coarseSnapshot;

  getServerSnapshot = (): PlayerState => INITIAL_PLAYER_STATE;

  subscribePosition = (listener: Listener): (() => void) => {
    this.positionListeners.add(listener);
    return () => {
      this.positionListeners.delete(listener);
    };
  };

  getPosition = (): number => this.positionSnapshot;

  getServerPosition = (): number => 0;

  subscribeSleep = (listener: Listener): (() => void) => {
    this.sleepListeners.add(listener);
    return () => {
      this.sleepListeners.delete(listener);
    };
  };

  getSleepTimer = (): SleepTimerState => this.sleepSnapshot;

  // ---------------------------------------------------------------------------
  // Metadata
  // ---------------------------------------------------------------------------

  getRequest(): PlayRequest | null {
    return this.request;
  }

  getBook(): Book | null {
    const request = this.request;
    if (!request) return null;
    return {
      id: request.mediaId,
      title: request.title,
      author: request.artist,
      ...(request.artworkUrl ? { artworkUrl: request.artworkUrl } : {}),
      durationMs: request.durationMs,
      chapters: request.chapters,
    };
  }

  getChapters(): Chapter[] {
    return this.request?.chapters ?? [];
  }

  getChapterIndex(): number {
    return chapterIndexAt(this.getChapters(), this.positionSnapshot);
  }

  getBookmarks(): Bookmark[] {
    return [...this.bookmarks];
  }

  // ---------------------------------------------------------------------------
  // Transport
  // ---------------------------------------------------------------------------

  /** Load a book and start playing (the library's play button). */
  async start(request: PlayRequest): Promise<PlayerState> {
    await this.load(request, { autoplay: true });
    return this.state;
  }

  /** Load a book without starting playback. */
  async load(
    request: PlayRequest,
    options: { autoplay?: boolean } = {},
  ): Promise<PlayerState> {
    if (this.request && this.request.mediaId !== request.mediaId) {
      // Switching books: persist the old stopping point before it is lost.
      await this.flush();
    }
    const chapters = withChapterBounds(request.chapters, request.durationMs);
    const startPositionMs = this.resolveStartPosition(request);
    const normalized: PlayRequest = {
      ...request,
      chapters,
      rate: clampRate(request.rate),
      startPositionMs,
    };

    this.request = normalized;
    lastKnownRequest = normalized;
    this.lastPersistedPosition = startPositionMs;
    this.lastLocalSaveAt = this.now();
    this.lastServerSaveAt = this.now();
    this.positionSnapshot = startPositionMs;
    this.coarseSnapshot = {
      ...idlePlayerState(),
      status: 'loading',
      mediaId: normalized.mediaId,
      durationMs: normalized.durationMs,
      positionMs: quantizePosition(startPositionMs),
      rate: normalized.rate,
    };
    this.emitCoarse();
    this.emitPosition(true);
    this.loadBookmarksFromStorage(normalized.mediaId);

    const loaded = await this.ensureEngine().load(normalized);
    this.applyEngineState(loaded);

    if (options.autoplay === false) return this.state;
    const playing = await this.ensureEngine().play();
    this.applyEngineState(playing);
    return this.state;
  }

  async play(): Promise<PlayerState> {
    if (!this.request) return this.state;
    this.applyEngineState(await this.ensureEngine().play());
    return this.state;
  }

  async resume(): Promise<PlayerState> {
    return this.play();
  }

  async pause(): Promise<PlayerState> {
    // The playing -> paused transition flushes progress inside `trackProgress`,
    // so no extra write is needed here.
    this.applyEngineState(await this.ensureEngine().pause());
    return this.state;
  }

  async toggle(): Promise<PlayerState> {
    return this.state.isPlaying || this.state.status === 'buffering'
      ? this.pause()
      : this.play();
  }

  async seek(positionMs: number): Promise<PlayerState> {
    const target = clampPosition(positionMs, this.state.durationMs);
    // Paint the new position immediately; the engine confirms asynchronously.
    this.applyEngineState({ ...this.state, positionMs: target });
    this.emitPosition(true);
    this.applyEngineState(await this.ensureEngine().seek(target));
    await this.flush();
    return this.state;
  }

  async skip(deltaMs: number): Promise<PlayerState> {
    return this.seek(this.positionSnapshot + deltaMs);
  }

  async setRate(rate: number): Promise<PlayerState> {
    this.applyEngineState(await this.ensureEngine().setRate(clampRate(rate)));
    return this.state;
  }

  async nextChapter(): Promise<PlayerState> {
    const chapters = this.getChapters();
    const start = nextChapterStart(chapters, this.getChapterIndex());
    if (start === null) return this.state;
    return this.seek(start);
  }

  async previousChapter(): Promise<PlayerState> {
    const chapters = this.getChapters();
    const start = previousChapterStart(
      chapters,
      this.getChapterIndex(),
      this.positionSnapshot,
    );
    if (start === null) return this.state;
    return this.seek(start);
  }

  // ---------------------------------------------------------------------------
  // Sleep timer
  // ---------------------------------------------------------------------------

  setSleepMinutes(minutes: number | null): void {
    this.setSleepState(null, null);
    if (minutes === null || !Number.isFinite(minutes) || minutes <= 0) {
      void this.ensureEngine().setSleepTimer(null);
      return;
    }
    const durationMs = Math.round(minutes * 60_000);
    this.sleepEndsAt = this.now() + durationMs;
    this.emitSleep();
    void this.ensureEngine().setSleepTimer(durationMs);
  }

  setSleepEndOfChapter(enabled: boolean): void {
    this.setSleepState(null, null);
    void this.ensureEngine().setSleepTimer(null);
    if (!enabled) return;
    const chapters = this.getChapters();
    if (chapters.length === 0) {
      // Without chapters, the end of the book is the only boundary.
      this.sleepChapterIndex = 0;
    } else {
      this.sleepChapterIndex = Math.max(0, chapterIndexAt(chapters, this.positionSnapshot));
    }
    this.emitSleep();
  }

  clearSleepTimer(): void {
    this.setSleepState(null, null);
    void this.ensureEngine().setSleepTimer(null);
  }

  // ---------------------------------------------------------------------------
  // Bookmarks
  // ---------------------------------------------------------------------------

  addBookmark(): Bookmark | null {
    if (!this.request) return null;
    const chapters = this.getChapters();
    const index = this.getChapterIndex();
    const bookmark: Bookmark = {
      positionMs: this.positionSnapshot,
      chapterTitle: chapters[index]?.title ?? null,
      createdAt: this.now(),
    };
    this.bookmarks = [...this.bookmarks, bookmark];
    this.saveBookmarksToStorage(this.request.mediaId);
    this.onBookmark?.(bookmark);
    return bookmark;
  }

  // ---------------------------------------------------------------------------
  // Persistence
  // ---------------------------------------------------------------------------

  /** Save local + server progress now (pause, hide, seek, unload). */
  async flush(options: { keepalive?: boolean } = {}): Promise<void> {
    const request = this.request;
    if (!request) return;
    const positionMs = this.positionSnapshot;
    if (positionMs <= 0) return;

    const now = this.now();
    this.saveLocalPosition(positionMs, now);
    this.lastPersistedPosition = positionMs;
    this.lastLocalSaveAt = now;

    if (!this.progress) return;
    this.lastServerSaveAt = now;
    try {
      await this.progress.save(
        {
          assetId: request.mediaId,
          positionMs,
          durationMs: this.state.durationMs || request.durationMs,
          completed: this.state.status === 'ended',
        },
        options.keepalive ? { keepalive: true } : {},
      );
    } catch {
      // The sink already swallows network errors; keep React safe regardless.
    }
  }

  /**
   * Re-attach to an engine that kept playing while the provider was unmounted.
   */
  async sync(): Promise<void> {
    try {
      this.applyEngineState(await this.ensureEngine().getState());
    } catch {
      // Leave the last known state untouched.
    }
  }

  dispose(options: { disposeEngine?: boolean } = {}): void {
    if (this.disposed) return;
    this.disposed = true;
    this.detach();
    // The engine may keep playing (native foreground service, or an <audio>
    // element owned by the next provider); only drop the store's timer view.
    this.sleepEndsAt = null;
    this.sleepChapterIndex = null;
    this.coarseListeners.clear();
    this.positionListeners.clear();
    this.sleepListeners.clear();
    if (options.disposeEngine) {
      this.engine?.dispose();
    }
  }

  // ---------------------------------------------------------------------------
  // Internals
  // ---------------------------------------------------------------------------

  private applyEngineState(next: PlayerState): void {
    if (this.disposed || !next) return;
    const prev = this.state;
    this.state = { ...next };

    if (next.positionMs !== this.positionSnapshot) {
      const jumped = Math.abs(next.positionMs - this.positionSnapshot) >= 1000;
      this.positionSnapshot = next.positionMs;
      this.emitPosition(jumped);
    }

    const coarse = { ...next, positionMs: quantizePosition(next.positionMs) };
    if (this.coarseDiffers(coarse)) {
      this.coarseSnapshot = coarse;
      this.emitCoarse();
    }

    this.evaluateSleep(prev, next);
    this.trackProgress(prev, next);
  }

  private coarseDiffers(next: PlayerState): boolean {
    const prev = this.coarseSnapshot;
    return (
      prev.status !== next.status ||
      prev.isPlaying !== next.isPlaying ||
      prev.buffering !== next.buffering ||
      prev.durationMs !== next.durationMs ||
      prev.rate !== next.rate ||
      prev.mediaId !== next.mediaId ||
      prev.error !== next.error ||
      prev.positionMs !== next.positionMs
    );
  }

  private evaluateSleep(prev: PlayerState, next: PlayerState): void {
    if (this.sleepEndsAt !== null && this.now() >= this.sleepEndsAt) {
      this.setSleepState(null, null);
      void this.pause();
      return;
    }

    if (this.sleepChapterIndex === null) return;
    if (!next.isPlaying || next.status !== 'playing') return;

    const chapters = this.getChapters();
    const end =
      chapters.length === 0
        ? next.durationMs > 0
          ? next.durationMs
          : null
        : chapterEndMs(chapters, this.sleepChapterIndex, next.durationMs);
    if (end === null) return;
    if (prev.positionMs < end && next.positionMs >= end - CHAPTER_END_EPSILON_MS) {
      this.setSleepState(null, null);
      void this.pause();
    }
  }

  private trackProgress(prev: PlayerState, next: PlayerState): void {
    const request = this.request;
    if (!request) return;
    const now = this.now();
    const moved =
      Math.abs(next.positionMs - this.lastPersistedPosition) >= RESUME_SAVE_MIN_DELTA_MS;

    if (moved && isDue(this.lastLocalSaveAt, now, this.localIntervalMs)) {
      this.saveLocalPosition(next.positionMs, now);
      this.lastLocalSaveAt = now;
      this.lastPersistedPosition = next.positionMs;
    }

    if (
      moved &&
      next.isPlaying &&
      this.progress &&
      isDue(this.lastServerSaveAt, now, this.serverIntervalMs)
    ) {
      this.lastServerSaveAt = now;
      this.lastPersistedPosition = next.positionMs;
      void this.progress
        .save({
          assetId: request.mediaId,
          positionMs: next.positionMs,
          durationMs: next.durationMs || request.durationMs,
          completed: next.status === 'ended',
        })
        .catch(() => undefined);
    }

    if (prev.isPlaying && !next.isPlaying) {
      // Pause, end of book, or the native sleep timer fired: persist the exact
      // stopping point regardless of the throttle windows.
      void this.flush();
    }
  }

  private saveLocalPosition(positionMs: number, now: number): void {
    const request = this.request;
    if (!request || !this.storage) return;
    try {
      this.storage.setItem(
        resumeKey(request.mediaId),
        JSON.stringify({
          positionMs: Math.round(positionMs),
          durationMs: this.state.durationMs || request.durationMs,
          updatedAt: now,
        }),
      );
    } catch {
      // Storage full / private mode: playback continues.
    }
  }

  private loadBookmarksFromStorage(mediaId: string): void {
    this.bookmarks = [];
    if (!this.storage) return;
    try {
      const raw = this.storage.getItem(bookmarksKey(mediaId));
      if (!raw) return;
      const parsed: unknown = JSON.parse(raw);
      if (!Array.isArray(parsed)) return;
      this.bookmarks = parsed
        .filter(
          (item): item is Bookmark =>
            typeof item === 'object' &&
            item !== null &&
            Number.isFinite(Number((item as Bookmark).positionMs)),
        )
        .map((item) => ({
          positionMs: Math.max(0, Math.round(Number(item.positionMs))),
          chapterTitle:
            typeof item.chapterTitle === 'string' ? item.chapterTitle : null,
          createdAt: Number.isFinite(Number(item.createdAt))
            ? Number(item.createdAt)
            : this.now(),
        }));
    } catch {
      this.bookmarks = [];
    }
  }

  private saveBookmarksToStorage(mediaId: string): void {
    if (!this.storage) return;
    try {
      this.storage.setItem(bookmarksKey(mediaId), JSON.stringify(this.bookmarks));
    } catch {
      // Ignore quota errors.
    }
  }

  private resolveStartPosition(request: PlayRequest): number {
    if (request.startPositionMs > 0) {
      return clampPosition(request.startPositionMs, request.durationMs);
    }
    const saved = readResumePosition(
      this.storage,
      request.mediaId,
      request.durationMs,
      this.now(),
    );
    return clampPosition(saved, request.durationMs);
  }

  private setSleepState(endsAt: number | null, chapterIndex: number | null): void {
    this.sleepEndsAt = endsAt;
    this.sleepChapterIndex = chapterIndex;
    this.emitSleep();
  }

  private emitSleep(): void {
    const next: SleepTimerState = {
      active: this.sleepEndsAt !== null || this.sleepChapterIndex !== null,
      endsAt: this.sleepEndsAt,
      endOfChapter: this.sleepChapterIndex !== null,
      chapterIndex: this.sleepChapterIndex,
    };
    const prev = this.sleepSnapshot;
    if (
      prev.active === next.active &&
      prev.endsAt === next.endsAt &&
      prev.endOfChapter === next.endOfChapter &&
      prev.chapterIndex === next.chapterIndex
    ) {
      return;
    }
    this.sleepSnapshot = next;
    this.emit(this.sleepListeners);
  }

  private emitCoarse(): void {
    this.emit(this.coarseListeners);
  }

  private emitPosition(force = false): void {
    const now = this.now();
    if (!force && now - this.lastPositionEmitAt < POSITION_EMIT_INTERVAL_MS) {
      return;
    }
    this.lastPositionEmitAt = now;
    this.emit(this.positionListeners);
  }

  private emit(listeners: Set<Listener>): void {
    for (const listener of [...listeners]) {
      try {
        listener();
      } catch {
        // A broken subscriber must not stop playback.
      }
    }
  }

  private bindLifecycle(): void {
    if (this.lifecycle.bound || typeof window === 'undefined') return;
    this.lifecycle.bound = true;
    window.addEventListener('pagehide', this.onPageHide);
    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', this.onVisibilityChange);
    }
  }

  private unbindLifecycle(): void {
    if (!this.lifecycle.bound || typeof window === 'undefined') return;
    this.lifecycle.bound = false;
    window.removeEventListener('pagehide', this.onPageHide);
    if (typeof document !== 'undefined') {
      document.removeEventListener('visibilitychange', this.onVisibilityChange);
    }
  }
}
