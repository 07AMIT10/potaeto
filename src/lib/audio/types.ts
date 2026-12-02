/**
 * Shared audiobook player contracts.
 *
 * One engine per client: `NativeAudioEngine` on Android Tauri (Media3 in a
 * foreground service) and `HtmlAudioEngine` everywhere else. Both implement
 * `AudioEngine`, so the store and UI never branch on the runtime.
 */

export type PlayerStatus =
  | 'idle'
  | 'loading'
  | 'playing'
  | 'paused'
  | 'buffering'
  | 'ended'
  | 'error';

/** A logical chapter inside one recording. Times are milliseconds. */
export interface Chapter {
  /** Core chapter id, used when reporting the player's current chapter. */
  id?: string | null;
  title: string;
  startMs: number;
  /** Optional; derived from the next chapter's start (or the duration). */
  endMs?: number;
  /**
   * Asset backing this chapter. Chapter-per-file books use a distinct asset per
   * chapter (all `startMs` are typically 0); single-file books leave it null.
   */
  assetId?: string | null;
}

/** Metadata needed to render the mini player and the full player sheet. */
export interface Book {
  id: string;
  title: string;
  author: string;
  artworkUrl?: string;
  durationMs: number;
  chapters: Chapter[];
}

/**
 * Everything the UI observes about playback.
 *
 * `positionMs` on the coarse snapshot is deliberately quantised to whole
 * seconds (see `store.ts`); the exact position lives on its own channel so a
 * 4 Hz `timeupdate` does not re-render the whole tree.
 */
export interface PlayerState {
  status: PlayerStatus;
  isPlaying: boolean;
  buffering: boolean;
  positionMs: number;
  durationMs: number;
  bufferedMs?: number;
  rate: number;
  mediaId?: string;
  error?: string;
}

/**
 * A playable item. `url` already carries whatever ticket the caller obtained
 * (path-ticket HLS playlist or M4B with a query ticket); the engines pass it
 * through untouched, including Range requests.
 */
export interface PlayRequest {
  url: string;
  mediaId: string;
  /**
   * Asset currently loaded. For chapter-per-file books this changes as
   * playback advances; `mediaId` mirrors it for progress and Media Session.
   */
  assetId?: string | null;
  /** Work owning the recording, used to scope UI state across chapters. */
  workId?: string;
  /**
   * Progress chapter for the native reporter: forwarded in the native play
   * request so the Kotlin-side reporter can write progress for the right
   * chapter while the WebView is backgrounded.
   */
  chapterId?: string | null;
  title: string;
  artist: string;
  artworkUrl?: string;
  durationMs: number;
  /** Resume offset in milliseconds. `0` starts at the beginning. */
  startPositionMs: number;
  rate: number;
  isHls: boolean;
  chapters: Chapter[];
}

export interface AudioEngine {
  load(request: PlayRequest): Promise<PlayerState>;
  play(): Promise<PlayerState>;
  pause(): Promise<PlayerState>;
  seek(positionMs: number): Promise<PlayerState>;
  setRate(rate: number): Promise<PlayerState>;
  setSleepTimer(durationMs: number | null): Promise<void>;
  getState(): Promise<PlayerState>;
  onState(callback: (state: PlayerState) => void): () => void;
  dispose(): Promise<void>;
}

export const INITIAL_PLAYER_STATE: PlayerState = Object.freeze({
  status: 'idle',
  isPlaying: false,
  buffering: false,
  positionMs: 0,
  durationMs: 0,
  rate: 1,
});

/** A fresh idle snapshot; never hand React a mutated frozen object. */
export function idlePlayerState(): PlayerState {
  return { ...INITIAL_PLAYER_STATE };
}

export function clampPosition(positionMs: number, durationMs: number): number {
  if (!Number.isFinite(positionMs) || positionMs < 0) return 0;
  if (durationMs > 0 && positionMs > durationMs) return durationMs;
  return Math.round(positionMs);
}

export function clampRate(rate: number): number {
  if (!Number.isFinite(rate)) return 1;
  return Math.min(3, Math.max(0.5, rate));
}

/** Derive chapters that only carry `startMs` into `[start, end)` ranges. */
export function withChapterBounds(
  chapters: Chapter[] | undefined,
  durationMs: number,
): Chapter[] {
  if (!chapters || chapters.length === 0) return [];
  const sorted = [...chapters].sort((a, b) => a.startMs - b.startMs);
  return sorted.map((chapter, index) => {
    const next = sorted[index + 1];
    const endMs =
      chapter.endMs ??
      (next ? next.startMs : durationMs > chapter.startMs ? durationMs : undefined);
    return {
      ...(chapter.id ? { id: chapter.id } : {}),
      title: chapter.title,
      startMs: chapter.startMs,
      ...(endMs !== undefined ? { endMs } : {}),
      ...(chapter.assetId !== undefined ? { assetId: chapter.assetId } : {}),
    };
  });
}

/** Zero-based index of the chapter containing `positionMs`. */
export function chapterIndexAt(chapters: Chapter[], positionMs: number): number {
  if (chapters.length === 0) return -1;
  let index = 0;
  for (let i = 0; i < chapters.length; i += 1) {
    if (chapters[i].startMs <= positionMs) index = i;
    else break;
  }
  return index;
}

/** End of a chapter, falling back to the next start or the total duration. */
export function chapterEndMs(
  chapters: Chapter[],
  index: number,
  durationMs: number,
): number | null {
  const chapter = chapters[index];
  if (!chapter) return null;
  if (chapter.endMs !== undefined) return chapter.endMs;
  const next = chapters[index + 1];
  if (next) return next.startMs;
  return durationMs > chapter.startMs ? durationMs : null;
}

/** Start of the chapter after `index`, or `null` at the end of the book. */
export function nextChapterStart(chapters: Chapter[], index: number): number | null {
  const next = chapters[index + 1];
  return next ? next.startMs : null;
}

/**
 * Start of the chapter before `index`. Restarts the current chapter when the
 * listener is more than `restartThresholdMs` into it (the familiar behaviour).
 */
export function previousChapterStart(
  chapters: Chapter[],
  index: number,
  positionMs: number,
  restartThresholdMs = 3000,
): number | null {
  const current = chapters[index];
  if (!current) return null;
  if (positionMs - current.startMs > restartThresholdMs) return current.startMs;
  const previous = chapters[index - 1];
  return previous ? previous.startMs : current.startMs;
}
