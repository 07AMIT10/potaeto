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
/** Storage key for the cross-route/cross-reload playback request. */
const REQUEST_STORAGE_KEY = 'potaeto.audiobook.request';
const REQUEST_STORAGE_VERSION = 1;
/** A stored request older than this is treated as stale and discarded. */
const MAX_REQUEST_AGE_MS = 7 * 24 * 60 * 60 * 1000;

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
  onBookmark?: (bookmark: Bookmark, request: PlayRequest | null) => void;
  now?: () => number;
  storage?: StorageLike | null;
  localIntervalMs?: number;
  serverIntervalMs?: number;
  /**
   * Resolve a playable ticket URL for another chapter asset. Required for
   * chapter-per-file books; without it the store can only seek within the file
   * it already loaded.
   */
  resolveChapterUrl?: (assetId: string) => Promise<string>;
}

type Listener = () => void;

/**
 * `true` when the chapter list points at more than one asset, i.e. the book is
 * stored as one file per chapter. Single-file books return `false` even when
 * every chapter nominally repeats the work asset id.
 */
export function bookUsesChapterAssets(
  chapters: Chapter[],
  primaryAssetId?: string | null,
): boolean {
  const ids = new Set<string>();
  for (const chapter of chapters) {
    const assetId = chapter.assetId ?? primaryAssetId ?? null;
    if (assetId) ids.add(assetId);
  }
  return ids.size > 1;
}

/** Length of one chapter inside its own asset, used when loading a new file. */
function chapterAssetDurationMs(
  chapters: Chapter[],
  index: number,
  fallbackMs: number,
): number {
  const chapter = chapters[index];
  if (!chapter) return fallbackMs;
  const end = chapterEndMs(chapters, index, fallbackMs);
  if (end === null) return fallbackMs;
  const length = end - chapter.startMs;
  return length > 0 ? length : fallbackMs;
}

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
 * service or the `<audio>` element) keeps playing when a page unmounts. It is
 * also mirrored into storage so a reloaded WebView / restarted app can
 * reconnect to a native session that kept playing (see `readStoredRequest`).
 */
let lastKnownRequest: PlayRequest | null = null;

export function getLastKnownRequest(): PlayRequest | null {
  return lastKnownRequest;
}

/** Test hook: forget the cross-route request cache. */
export function resetLastKnownRequestForTests(): void {
  lastKnownRequest = null;
}

/** Serialize only the fields a restored request needs; unknown extras are dropped. */
function storedRequestPayload(request: PlayRequest, savedAt: number): string {
  return JSON.stringify({
    version: REQUEST_STORAGE_VERSION,
    savedAt,
    request: {
      url: request.url,
      mediaId: request.mediaId,
      ...(request.assetId != null ? { assetId: request.assetId } : {}),
      ...(request.workId ? { workId: request.workId } : {}),
      title: request.title,
      artist: request.artist,
      ...(request.artworkUrl ? { artworkUrl: request.artworkUrl } : {}),
      durationMs: request.durationMs,
      startPositionMs: request.startPositionMs,
      rate: request.rate,
      isHls: request.isHls,
      ...(request.chapterId ? { chapterId: request.chapterId } : {}),
      chapters: request.chapters.map((chapter) => ({
        ...(chapter.id ? { id: chapter.id } : {}),
        title: chapter.title,
        startMs: chapter.startMs,
        ...(chapter.endMs !== undefined ? { endMs: chapter.endMs } : {}),
        ...(chapter.assetId !== undefined ? { assetId: chapter.assetId } : {}),
      })),
    },
  });
}

/**
 * Read a persisted request back. Tolerant by design: unknown versions, a
 * missing/invalid shape, or an entry older than `MAX_REQUEST_AGE_MS` all
 * return `null` so a corrupt or stale write can never break start-up.
 */
export function readStoredRequest(
  storage: StorageLike | null,
  now = Date.now(),
): PlayRequest | null {
  if (!storage) return null;
  try {
    const raw = storage.getItem(REQUEST_STORAGE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as {
      version?: unknown;
      savedAt?: unknown;
      request?: unknown;
    };
    if (parsed.version !== REQUEST_STORAGE_VERSION) return null;
    if (typeof parsed.savedAt !== 'number' || !Number.isFinite(parsed.savedAt)) {
      return null;
    }
    if (now - parsed.savedAt > MAX_REQUEST_AGE_MS || parsed.savedAt > now) {
      return null;
    }
    const request = parsed.request as Partial<PlayRequest> | null;
    if (
      !request ||
      typeof request !== 'object' ||
      typeof request.url !== 'string' ||
      !request.url ||
      typeof request.mediaId !== 'string' ||
      !request.mediaId ||
      typeof request.title !== 'string' ||
      !request.title ||
      typeof request.artist !== 'string' ||
      !Number.isFinite(Number(request.durationMs)) ||
      !Number.isFinite(Number(request.startPositionMs)) ||
      !Number.isFinite(Number(request.rate)) ||
      typeof request.isHls !== 'boolean' ||
      !Array.isArray(request.chapters)
    ) {
      return null;
    }
    const chapters = request.chapters.map((chapter) => {
      const item = (chapter ?? {}) as Partial<Chapter>;
      const startMs = Number(item.startMs);
      return {
        ...(typeof item.id === 'string' && item.id ? { id: item.id } : {}),
        title: typeof item.title === 'string' ? item.title : '',
        startMs: Number.isFinite(startMs) ? startMs : 0,
        ...(item.endMs !== undefined && Number.isFinite(Number(item.endMs))
          ? { endMs: Number(item.endMs) }
          : {}),
        ...(item.assetId === null || typeof item.assetId === 'string'
          ? { assetId: item.assetId }
          : {}),
      } satisfies Chapter;
    });
    return {
      url: request.url,
      mediaId: request.mediaId,
      ...(request.assetId != null ? { assetId: request.assetId } : {}),
      ...(typeof request.workId === 'string' ? { workId: request.workId } : {}),
      title: request.title,
      artist:
        typeof request.artist === 'string' ? request.artist : 'Unknown author',
      ...(typeof request.artworkUrl === 'string' && request.artworkUrl
        ? { artworkUrl: request.artworkUrl }
        : {}),
      durationMs: Math.max(0, Math.round(Number(request.durationMs))),
      startPositionMs: Math.max(0, Math.round(Number(request.startPositionMs))),
      rate: clampRate(Number(request.rate)),
      isHls: request.isHls,
      ...(typeof request.chapterId === 'string' && request.chapterId
        ? { chapterId: request.chapterId }
        : {}),
      chapters,
    };
  } catch {
    return null;
  }
}

export class PlayerStore {
  private engine: AudioEngine | null;
  private readonly progress: ProgressSink | null;
  private readonly now: () => number;
  private readonly storage: StorageLike | null;
  private readonly localIntervalMs: number;
  private readonly serverIntervalMs: number;
  private readonly onBookmark:
    | ((bookmark: Bookmark, request: PlayRequest | null) => void)
    | null;
  private readonly resolveChapterUrl: ((assetId: string) => Promise<string>) | null;

  private state: PlayerState = idlePlayerState();
  private coarseSnapshot: PlayerState = idlePlayerState();
  private positionSnapshot = 0;
  private request: PlayRequest | null = lastKnownRequest;
  /**
   * Bumped whenever the store itself initiates a load. An in-flight `sync()`
   * snapshot that finishes after a `load()` started is stale and must not be
   * applied (the engine may briefly report the pre-load session).
   */
  private loadEpoch = 0;
  /**
   * Explicit chapter cursor for chapter-per-file books. Position-based lookup
   * fails there because every chapter starts at 0 ms, so the store tracks the
   * loaded asset's chapter directly. `null` means "derive from position".
   */
  private chapterIndexOverride: number | null = null;
  private chapterSwitch: Promise<PlayerState> | null = null;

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
    if (typeof document === 'undefined') return;
    if (document.visibilityState === 'hidden') {
      void this.flush({ keepalive: true });
      return;
    }
    // Foreground again: the WebView may have been frozen while the native
    // service kept playing, so reconnect before the next progress write.
    if (document.visibilityState === 'visible') {
      void this.sync();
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
    this.resolveChapterUrl = options.resolveChapterUrl ?? null;

    this.engineUnsub = this.engine
      ? this.engine.onState((state) => this.applyEngineState(state))
      : null;
    this.restoreStoredRequest();
    if (this.request) {
      this.chapterIndexOverride = this.resolveInitialChapterIndex(this.request);
      this.loadBookmarksFromStorage(this.request.mediaId);
    }
    this.bindLifecycle();
    // A native session may already be playing before this store existed
    // (WebView reload, app restart). Never during server prerender: the store
    // has no window there and `sync` would create an HTML engine.
    if (typeof window !== 'undefined') void this.sync();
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
    if (this.chapterIndexOverride !== null) return this.chapterIndexOverride;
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
    this.chapterIndexOverride = this.resolveInitialChapterIndex(normalized);
    // Stamp the chapter for the native background progress reporter when it is
    // stable for this whole native session (see `nativeChapterId`).
    const nativeChapterId = this.nativeChapterId(normalized, this.chapterIndexOverride);
    if (nativeChapterId) normalized.chapterId = nativeChapterId;

    this.request = normalized;
    lastKnownRequest = normalized;
    this.persistRequest(normalized);
    this.loadEpoch += 1;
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
    const index = this.getChapterIndex();
    if (index < 0 || index + 1 >= chapters.length) return this.state;
    return this.playChapter(index + 1);
  }

  async previousChapter(): Promise<PlayerState> {
    const chapters = this.getChapters();
    const index = this.getChapterIndex();
    const current = chapters[index];
    if (!current) return this.state;

    const multiAsset = this.usesChapterAssets(chapters);
    const chapterStart = multiAsset ? 0 : current.startMs;
    // Restart the current chapter when the listener is already inside it.
    if (this.positionSnapshot - chapterStart > 3000 || index <= 0) {
      if (multiAsset) return this.playChapter(index);
      return this.seek(current.startMs);
    }
    return this.playChapter(index - 1);
  }

  /**
   * Jump to a chapter by index. Chapter-per-file books resolve and load that
   * chapter's asset; single-file books seek within the loaded file.
   */
  async playChapter(
    index: number,
    options: { autoplay?: boolean } = {},
  ): Promise<PlayerState> {
    const chapters = this.getChapters();
    const chapter = chapters[index];
    const request = this.request;
    if (!chapter || !request) return this.state;

    const targetAsset = chapter.assetId ?? null;
    const currentAsset = request.assetId ?? request.mediaId ?? null;
    if (targetAsset && targetAsset !== currentAsset) {
      return this.switchToChapter(index, options.autoplay ?? true);
    }
    if (this.usesChapterAssets(chapters)) this.chapterIndexOverride = index;
    return this.seek(chapter.startMs);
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
      this.sleepChapterIndex = Math.max(0, this.getChapterIndex());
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
    this.onBookmark?.(bookmark, this.request);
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
    const chapterId =
      this.getChapters()[this.getChapterIndex()]?.id ?? undefined;
    try {
      await this.progress.save(
        {
          assetId: request.mediaId,
          positionMs,
          durationMs: this.state.durationMs || request.durationMs,
          completed: this.state.status === 'ended',
          ...(chapterId ? { chapterId } : {}),
        },
        options.keepalive ? { keepalive: true } : {},
      );
    } catch {
      // The sink already swallows network errors; keep React safe regardless.
    }
  }

  /**
   * Re-attach to an engine that kept playing while the provider was unmounted.
   *
   * Also the reconnect path for a native session that outlived this WebView:
   * the stored request is restored first (metadata for the mini player and the
   * progress writer), then the engine state is fetched and adopted.
   */
  async sync(): Promise<void> {
    try {
      let restored = false;
      if (!this.request) restored = this.restoreStoredRequest();
      if (restored && this.request) {
        this.chapterIndexOverride = this.resolveInitialChapterIndex(this.request);
        this.loadBookmarksFromStorage(this.request.mediaId);
      }
      const epoch = this.loadEpoch;
      const native = await this.ensureEngine().getState();
      // A load()/chapter switch that started while the snapshot was in flight
      // supersedes it; applying it would roll the UI back to the old session.
      if (epoch !== this.loadEpoch) return;
      this.adoptNativeState(native);
    } catch {
      // Leave the last known state untouched.
    }
  }

  /**
   * Adopt a native session that is already playing without touching playback.
   *
   * The Media3 service may have kept playing while the WebView was frozen; the
   * store must reconnect (metadata, position, progress writer) with the true
   * position instead of reloading the book. `load`/`play` are never called
   * here. A native `mediaId` that does not match the store's request is left
   * untouched: the store never claims a session for a different book.
   */
  private adoptNativeState(native: PlayerState): void {
    if (!native || this.disposed) return;
    const nativeMediaId = native.mediaId;
    const liveStatus =
      native.status === 'playing' ||
      native.status === 'paused' ||
      native.status === 'buffering';
    const hasLiveSession = Boolean(nativeMediaId) && liveStatus;
    if (this.request) {
      // Mismatch: a different book owns the native session.
      if (nativeMediaId && nativeMediaId !== this.request.mediaId) return;
      this.applyEngineState(native);
      return;
    }
    if (hasLiveSession) {
      // Playing session but no metadata to show it with (nothing stored that
      // matches). Mirror the raw state so at least the position is not lost;
      // the mini player stays hidden until a book is opened normally.
      this.applyEngineState(native);
      return;
    }
    // Idle/error native state with no local request: nothing to adopt.
  }

  /**
   * Restore the persisted cross-reload request when this store has none. Only
   * the module cache and `this.request` are set; chapter cursor and bookmarks
   * are hydrated by the callers.
   */
  private restoreStoredRequest(): boolean {
    if (this.request || this.disposed) return false;
    const restored = readStoredRequest(this.storage, this.now());
    if (!restored) return false;
    lastKnownRequest = restored;
    this.request = restored;
    return true;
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
    this.maybeAdvanceChapter(prev, next);
  }

  /** `true` when the book is stored as one asset per chapter. */
  private usesChapterAssets(chapters?: Chapter[]): boolean {
    const request = this.request;
    return bookUsesChapterAssets(
      chapters ?? this.getChapters(),
      request?.assetId ?? request?.mediaId ?? null,
    );
  }

  /**
   * Chapter id for the native background progress reporter.
   *
   * Stamped only when it is stable for the whole native session: chapter-per-
   * asset books (every native `play` is exactly one chapter) and single-
   * chapter books. Books whose chapters live inside one asset can change
   * chapter without a new native `play`, so the reporter omits it and the
   * core keeps whatever chapter a foreground write stored.
   */
  private nativeChapterId(
    request: PlayRequest,
    index: number | null,
  ): string | undefined {
    const chapters = request.chapters;
    if (chapters.length === 1) return chapters[0]?.id || undefined;
    if (index === null) return undefined;
    if (!this.usesChapterAssets(chapters)) return undefined;
    return chapters[index]?.id || undefined;
  }

  /**
   * Initial chapter cursor after `load`. Multi-asset books resolve the chapter
   * from the requested asset id (every chapter starts at 0 ms); everything
   * else keeps the position-derived index.
   */
  private resolveInitialChapterIndex(request: PlayRequest): number | null {
    const chapters = request.chapters;
    if (chapters.length === 0) return null;
    const primary = request.assetId ?? request.mediaId ?? null;
    if (!bookUsesChapterAssets(chapters, primary)) return null;
    if (request.assetId) {
      const found = chapters.findIndex((chapter) => chapter.assetId === request.assetId);
      if (found >= 0) return found;
    }
    const byPosition = chapterIndexAt(chapters, request.startPositionMs);
    return Math.max(0, Math.min(chapters.length - 1, byPosition));
  }

  /**
   * Load the next/previous chapter's own asset at its start and keep playing.
   * The engine instance is reused; only the source URL changes.
   */
  private async switchToChapter(
    index: number,
    autoplay: boolean,
  ): Promise<PlayerState> {
    const chapters = this.getChapters();
    const chapter = chapters[index];
    const request = this.request;
    if (!chapter || !request) return this.state;

    const assetId = chapter.assetId ?? null;
    if (!assetId) return this.seek(chapter.startMs);
    if (this.chapterSwitch) return this.chapterSwitch;

    const resolveUrl = this.resolveChapterUrl;
    if (!resolveUrl) {
      // No ticket resolver (embedded/test stores): fall back to a seek.
      if (this.usesChapterAssets(chapters)) this.chapterIndexOverride = index;
      return this.seek(chapter.startMs);
    }

    this.chapterSwitch = (async () => {
      try {
        const url = await resolveUrl(assetId);
        if (this.disposed) return this.state;

        // Persist where the outgoing chapter stopped before swapping sources.
        await this.flush();
        const durationMs = chapterAssetDurationMs(chapters, index, request.durationMs);
        const nextRequest: PlayRequest = {
          ...request,
          url,
          mediaId: assetId,
          assetId,
          startPositionMs: 0,
          durationMs,
          // Chapter-per-file books: this load IS the chapter, so the native
          // reporter can name it for the whole asset.
          ...(this.usesChapterAssets(chapters) && chapter.id
            ? { chapterId: chapter.id }
            : {}),
        };

        this.request = nextRequest;
        lastKnownRequest = nextRequest;
        this.persistRequest(nextRequest);
        this.loadEpoch += 1;
        this.chapterIndexOverride = index;
        this.lastPersistedPosition = 0;
        this.lastLocalSaveAt = this.now();
        this.lastServerSaveAt = this.now();
        this.positionSnapshot = 0;
        this.coarseSnapshot = {
          ...idlePlayerState(),
          status: 'loading',
          mediaId: assetId,
          durationMs,
          positionMs: 0,
          rate: nextRequest.rate,
        };
        this.emitCoarse();
        this.emitPosition(true);
        this.loadBookmarksFromStorage(assetId);

        const loaded = await this.ensureEngine().load(nextRequest);
        this.applyEngineState(loaded);
        if (autoplay) {
          const playing = await this.ensureEngine().play();
          this.applyEngineState(playing);
        }
        return this.state;
      } catch (error) {
        this.applyEngineState({
          ...this.state,
          status: 'error',
          isPlaying: false,
          buffering: false,
          error: error instanceof Error ? error.message : 'chapter-load-failed',
        });
        return this.state;
      } finally {
        this.chapterSwitch = null;
      }
    })();

    return this.chapterSwitch;
  }

  /** Continue inside the same asset after `ended` (single-file books). */
  private async advanceWithinAsset(positionMs: number): Promise<PlayerState> {
    await this.seek(positionMs);
    const played = await this.ensureEngine().play();
    this.applyEngineState(played);
    return this.state;
  }

  /**
   * Auto-advance when the engine reports `ended`. Chapter-per-file books load
   * the next asset; single-file books seek to the next chapter marker.
   */
  private maybeAdvanceChapter(prev: PlayerState, next: PlayerState): void {
    if (this.disposed || next.status !== 'ended' || next.isPlaying) return;
    if (prev.status === 'ended' && prev.mediaId === next.mediaId) return;
    if (this.chapterSwitch) return;

    const chapters = this.getChapters();
    const index = this.getChapterIndex();
    const current = chapters[index];
    const following = chapters[index + 1];
    if (!following) return;

    const currentAsset =
      current?.assetId ?? this.request?.assetId ?? this.request?.mediaId ?? null;
    const nextAsset = following.assetId ?? null;
    if (nextAsset && currentAsset && nextAsset !== currentAsset) {
      void this.switchToChapter(index + 1, true);
      return;
    }
    // Guard against malformed all-zero chapter markers looping forever.
    if (following.startMs <= (current?.startMs ?? 0)) return;
    void this.advanceWithinAsset(following.startMs);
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

  /** Mirror the current request into storage for the reload/restart path. */
  private persistRequest(request: PlayRequest): void {
    if (!this.storage) return;
    try {
      this.storage.setItem(
        REQUEST_STORAGE_KEY,
        storedRequestPayload(request, this.now()),
      );
    } catch {
      // Storage full / private mode: the in-memory cache still works.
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
