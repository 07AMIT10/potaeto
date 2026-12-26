'use client';

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  useSyncExternalStore,
  type ReactNode,
} from 'react';
import type { CoreClient } from '@/lib/core/client';
import { createProgressSink, type ProgressSink } from '@/modules/library/audio/progress';
import { PlayerStore, type Bookmark, type SleepTimerState } from '@/modules/library/audio/store';
import { type Book, type Chapter, type PlayRequest, type PlayerState } from '@/modules/library/audio/types';
import {
  createPlaybackBridgeApi,
  type PlaybackBridgeApi,
} from '@/modules/library/lib/player-api';
import { MiniPlayer } from './MiniPlayer';
import { PlaybackCommandBridge } from './PlaybackCommandBridge';
import { PlayerSheet } from './PlayerSheet';

export interface PlayerProviderProps {
  children?: ReactNode;
  /** Reuse the core HTTP client so progress uses the same auth/session. */
  progressClient?: Pick<CoreClient, 'fetch'>;
  /** Core client for the player heartbeat/command queue (enables the bridge). */
  playerClient?: CoreClient;
  /** Pre-built bridge API (tests, or a caller that owns one). */
  playerApi?: PlaybackBridgeApi;
  /** Pre-built sink (tests, or a caller that already owns one). */
  progress?: ProgressSink | null;
  onBookmark?: (bookmark: Bookmark, request: PlayRequest | null) => void;
  /**
   * Resolve a chapter asset's ticket URL. Chapter-per-file books need this to
   * advance between files; single-file playback works without it.
   */
  resolveChapterUrl?: (assetId: string) => Promise<string>;
  /** Inject a store (tests and Storybook-like harnesses). */
  store?: PlayerStore;
  /** Disable the built-in mini player + sheet for embedded use. */
  renderPlayers?: boolean;
}

export interface PlayerContextValue {
  store: PlayerStore;
  state: PlayerState;
  book: Book | null;
  chapters: Chapter[];
  chapterIndex: number;
  chapter: Chapter | null;
  sheetOpen: boolean;
  openSheet: () => void;
  closeSheet: () => void;
  play: (request: PlayRequest) => Promise<void>;
  load: (request: PlayRequest) => Promise<void>;
  toggle: () => void;
  pause: () => void;
  resume: () => void;
  seek: (positionMs: number) => void;
  skip: (deltaMs: number) => void;
  setRate: (rate: number) => void;
  nextChapter: () => void;
  previousChapter: () => void;
  playChapter: (index: number) => void;
  setSleepMinutes: (minutes: number | null) => void;
  setSleepEndOfChapter: (enabled: boolean) => void;
  clearSleepTimer: () => void;
  addBookmark: () => void;
  sleep: SleepTimerState;
}

const PlayerContext = createContext<PlayerContextValue | null>(null);

/**
 * Owns the one audio engine for this client and exposes it to the library UI.
 *
 * The provider renders the mini player and full sheet itself, so a page only
 * mounts `<PlayerProvider>` once. The store is kept across route changes via
 * `attach`/`detach`, letting the native service (or the `<audio>` element)
 * continue while another screen is visible.
 */
export function PlayerProvider({
  children,
  progressClient,
  playerClient,
  playerApi,
  progress,
  onBookmark,
  resolveChapterUrl,
  store: injectedStore,
  renderPlayers = true,
}: PlayerProviderProps) {
  const [store] = useState<PlayerStore>(() => {
    if (injectedStore) return injectedStore;
    return new PlayerStore({
      progress: progress ?? (progressClient ? createProgressSink(progressClient) : null),
      onBookmark: (bookmark, request) => onBookmark?.(bookmark, request),
      ...(resolveChapterUrl ? { resolveChapterUrl } : {}),
    });
  });

  const [sheetOpen, setSheetOpen] = useState(false);

  const bridgeApi = useMemo<PlaybackBridgeApi | null>(() => {
    if (playerApi) return playerApi;
    if (playerClient) return createPlaybackBridgeApi(playerClient);
    return null;
  }, [playerApi, playerClient]);

  useEffect(() => {
    store.attach();
    void store.sync();
    return () => store.detach();
  }, [store]);

  const state = useSyncExternalStore(store.subscribe, store.getSnapshot, store.getServerSnapshot);
  const sleep = useSyncExternalStore(store.subscribeSleep, store.getSleepTimer, store.getSleepTimer);

  const chapters = store.getChapters();
  const chapterIndex = store.getChapterIndex();
  const book = store.getBook();

  const openSheet = useCallback(() => setSheetOpen(true), []);
  const closeSheet = useCallback(() => setSheetOpen(false), []);

  const play = useCallback(
    async (next: PlayRequest) => {
      await store.start(next);
      setSheetOpen(false);
    },
    [store],
  );
  const load = useCallback(
    async (next: PlayRequest) => {
      await store.load(next, { autoplay: false });
    },
    [store],
  );
  const toggle = useCallback(() => {
    void store.toggle();
  }, [store]);
  const pause = useCallback(() => {
    void store.pause();
  }, [store]);
  const resume = useCallback(() => {
    void store.resume();
  }, [store]);
  const seek = useCallback(
    (positionMs: number) => {
      void store.seek(positionMs);
    },
    [store],
  );
  const skip = useCallback(
    (deltaMs: number) => {
      void store.skip(deltaMs);
    },
    [store],
  );
  const setRate = useCallback(
    (rate: number) => {
      void store.setRate(rate);
    },
    [store],
  );
  const nextChapter = useCallback(() => {
    void store.nextChapter();
  }, [store]);
  const previousChapter = useCallback(() => {
    void store.previousChapter();
  }, [store]);
  const playChapter = useCallback(
    (index: number) => {
      void store.playChapter(index);
    },
    [store],
  );
  const setSleepMinutes = useCallback(
    (minutes: number | null) => store.setSleepMinutes(minutes),
    [store],
  );
  const setSleepEndOfChapter = useCallback(
    (enabled: boolean) => store.setSleepEndOfChapter(enabled),
    [store],
  );
  const clearSleepTimer = useCallback(() => store.clearSleepTimer(), [store]);
  const addBookmark = useCallback(() => {
    store.addBookmark();
  }, [store]);

  const value = useMemo<PlayerContextValue>(
    () => ({
      store,
      state,
      book,
      chapters,
      chapterIndex,
      chapter: chapters[chapterIndex] ?? null,
      sheetOpen,
      openSheet,
      closeSheet,
      play,
      load,
      toggle,
      pause,
      resume,
      seek,
      skip,
      setRate,
      nextChapter,
      previousChapter,
      playChapter,
      setSleepMinutes,
      setSleepEndOfChapter,
      clearSleepTimer,
      addBookmark,
      sleep,
    }),
    [
      store,
      state,
      book,
      chapters,
      chapterIndex,
      sheetOpen,
      openSheet,
      closeSheet,
      play,
      load,
      toggle,
      pause,
      resume,
      seek,
      skip,
      setRate,
      nextChapter,
      previousChapter,
      playChapter,
      setSleepMinutes,
      setSleepEndOfChapter,
      clearSleepTimer,
      addBookmark,
      sleep,
    ],
  );

  return (
    <PlayerContext.Provider value={value}>
      {bridgeApi ? <PlaybackCommandBridge store={store} api={bridgeApi} /> : null}
      {children}
      {renderPlayers ? (
        <>
          <MiniPlayer />
          <PlayerSheet />
        </>
      ) : null}
    </PlayerContext.Provider>
  );
}

export function usePlayer(): PlayerContextValue {
  const context = useContext(PlayerContext);
  if (!context) {
    throw new Error('usePlayer must be used inside <PlayerProvider>');
  }
  return context;
}

/** Subscribe to the exact position channel (not the coarse snapshot). */
export function usePlayerPosition(): number {
  const { store } = usePlayer();
  return useSyncExternalStore(
    store.subscribePosition,
    store.getPosition,
    store.getServerPosition,
  );
}
