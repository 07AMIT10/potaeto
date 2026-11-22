import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  bookUsesChapterAssets,
  isDue,
  PlayerStore,
  quantizePosition,
  readResumePosition,
} from './store';
import type { ProgressSink } from './progress';
import type { PlayRequest } from './types';
import { FakeEngine, makeRequest, memoryStorage } from './fake-engine.test-helper';

const NOW_START = 1_000_000;

const stores: PlayerStore[] = [];

function setup(
  options: { resolveChapterUrl?: (assetId: string) => Promise<string> } = {},
) {
  const engine = new FakeEngine();
  const storage = memoryStorage();
  const clock = { now: NOW_START };
  const sink: ProgressSink = { save: vi.fn(async () => true) };
  const store = new PlayerStore({
    engine,
    progress: sink,
    storage,
    now: () => clock.now,
    ...(options.resolveChapterUrl ? { resolveChapterUrl: options.resolveChapterUrl } : {}),
  });
  stores.push(store);
  return { engine, storage, clock, sink, store };
}

/** Chapter-per-MP3 fixture: distinct assets, every chapter starts at 0. */
function chapterRequest(overrides: Partial<PlayRequest> = {}): PlayRequest {
  return makeRequest({
    url: '/media/a1?t=t1',
    mediaId: 'a1',
    assetId: 'a1',
    durationMs: 20_000,
    chapters: [
      { title: 'One', startMs: 0, endMs: 20_000, assetId: 'a1' },
      { title: 'Two', startMs: 0, endMs: 30_000, assetId: 'a2' },
      { title: 'Three', startMs: 0, endMs: 40_000, assetId: 'a3' },
    ],
    ...overrides,
  });
}

afterEach(() => {
  for (const store of stores.splice(0)) store.dispose();
});

describe('progress helpers', () => {
  it('quantises the coarse channel to whole seconds', () => {
    expect(quantizePosition(0)).toBe(0);
    expect(quantizePosition(999)).toBe(0);
    expect(quantizePosition(1000)).toBe(1000);
    expect(quantizePosition(12_345)).toBe(12_000);
  });

  it('applies the 10 s / 30 s windows', () => {
    expect(isDue(0, NOW_START, 10_000)).toBe(true);
    expect(isDue(NOW_START, NOW_START + 9000, 10_000)).toBe(false);
    expect(isDue(NOW_START, NOW_START + 10_000, 10_000)).toBe(true);
    expect(isDue(NOW_START, NOW_START + 29_000, 30_000)).toBe(false);
    expect(isDue(NOW_START, NOW_START + 30_000, 30_000)).toBe(true);
  });

  it('ignores missing, stale, and finished resume points', () => {
    const storage = memoryStorage();
    expect(readResumePosition(storage, 'asset-1')).toBe(0);

    storage.setItem(
      'potaeto.audiobook.resume.asset-1',
      JSON.stringify({ positionMs: 42_000, updatedAt: NOW_START }),
    );
    expect(readResumePosition(storage, 'asset-1', 600_000, NOW_START + 1000)).toBe(42_000);

    // Saved position is effectively the end of the book.
    expect(readResumePosition(storage, 'asset-1', 43_000, NOW_START + 1000)).toBe(0);

    // Older than the 30-day resume window.
    const sixtyDays = 60 * 24 * 60 * 60 * 1000;
    expect(readResumePosition(storage, 'asset-1', 600_000, NOW_START + sixtyDays)).toBe(0);
  });
});

describe('PlayerStore', () => {
  it('restores the saved resume point when the request has none', async () => {
    const { engine, storage, store } = setup();
    storage.setItem(
      'potaeto.audiobook.resume.asset-1',
      JSON.stringify({ positionMs: 42_000, updatedAt: NOW_START }),
    );

    await store.start(makeRequest({ startPositionMs: 0 }));

    expect(engine.loadCalls).toHaveLength(1);
    expect(engine.loadCalls[0].startPositionMs).toBe(42_000);
  });

  it('prefers an explicit start position and clamps it', async () => {
    const { engine, store } = setup();
    await store.start(makeRequest({ startPositionMs: 700_000, durationMs: 600_000 }));
    expect(engine.loadCalls[0].startPositionMs).toBe(600_000);
  });

  it('saves locally every 10 s and to the server every 30 s', async () => {
    const { engine, storage, clock, sink, store } = setup();
    await store.start(makeRequest({ startPositionMs: 0 }));
    vi.mocked(sink.save).mockClear();

    engine.emit({ positionMs: 5000 });
    expect(sink.save).not.toHaveBeenCalled();

    clock.now += 10_000;
    engine.emit({ positionMs: 11_000 });
    const local = JSON.parse(
      storage.getItem('potaeto.audiobook.resume.asset-1') ?? '{}',
    ) as { positionMs?: number };
    expect(local.positionMs).toBe(11_000);
    expect(sink.save).not.toHaveBeenCalled();

    clock.now += 20_000;
    engine.emit({ positionMs: 31_000 });

    expect(sink.save).toHaveBeenCalledTimes(1);
    expect(sink.save).toHaveBeenCalledWith(
      expect.objectContaining({ assetId: 'asset-1', positionMs: 31_000 }),
    );
  });

  it('flushes the exact position on pause', async () => {
    const { engine, clock, sink, store } = setup();
    await store.start(makeRequest({ startPositionMs: 0 }));
    vi.mocked(sink.save).mockClear();

    clock.now += 1000;
    engine.emit({ positionMs: 2000 });
    engine.emit({ status: 'paused', isPlaying: false, positionMs: 2050 });

    await vi.waitFor(() => expect(sink.save).toHaveBeenCalled());
    expect(sink.save).toHaveBeenCalledWith(
      expect.objectContaining({ positionMs: 2050 }),
      {},
    );
  });

  it('includes the current chapter in progress saves', async () => {
    const { engine, sink, store } = setup();
    await store.start(
      makeRequest({
        chapters: [
          { id: 'c1', title: 'One', startMs: 0 },
          { id: 'c2', title: 'Two', startMs: 60_000 },
        ],
      }),
    );
    vi.mocked(sink.save).mockClear();

    engine.emit({ status: 'paused', isPlaying: false, positionMs: 75_000 });

    await vi.waitFor(() => expect(sink.save).toHaveBeenCalled());
    expect(sink.save).toHaveBeenCalledWith(
      expect.objectContaining({ positionMs: 75_000, chapterId: 'c2' }),
      {},
    );
  });

  it('flushes with keepalive on pagehide', async () => {
    const { engine, sink, store } = setup();
    await store.start(makeRequest({ startPositionMs: 0 }));
    vi.mocked(sink.save).mockClear();

    engine.emit({ positionMs: 4000 });
    window.dispatchEvent(new Event('pagehide'));

    await vi.waitFor(() => expect(sink.save).toHaveBeenCalled());
    expect(sink.save).toHaveBeenCalledWith(
      expect.objectContaining({ positionMs: 4000 }),
      { keepalive: true },
    );
  });

  it('pauses at the end of the current chapter for a chapter sleep timer', async () => {
    const { engine, store } = setup();
    await store.start(makeRequest());

    store.setSleepEndOfChapter(true);
    expect(store.getSleepTimer()).toMatchObject({ active: true, endOfChapter: true });

    engine.emit({ status: 'playing', isPlaying: true, positionMs: 30_000 });
    engine.emit({ positionMs: 60_100 });

    expect(engine.pauseCalls).toBe(1);
    expect(store.getSleepTimer().active).toBe(false);
  });

  it('does not fire the chapter sleep timer when seeking backwards', async () => {
    const { engine, store } = setup();
    await store.start(makeRequest());

    store.setSleepEndOfChapter(true);
    engine.emit({ positionMs: 30_000 });
    engine.emit({ positionMs: 10_000 });

    expect(engine.pauseCalls).toBe(0);
    expect(store.getSleepTimer().active).toBe(true);
  });

  it('delegates a minute sleep timer to the engine and clears it', async () => {
    const { engine, store } = setup();
    await store.start(makeRequest());

    store.setSleepMinutes(15);
    expect(engine.sleepCalls.at(-1)).toBe(900_000);
    expect(store.getSleepTimer()).toMatchObject({
      active: true,
      endOfChapter: false,
      endsAt: NOW_START + 900_000,
    });

    store.setSleepMinutes(null);
    expect(engine.sleepCalls.at(-1)).toBeNull();
    expect(store.getSleepTimer().active).toBe(false);
  });

  it('computes next/previous chapter seeks', async () => {
    const { engine, store } = setup();
    await store.start(
      makeRequest({
        durationMs: 600_000,
        chapters: [
          { title: 'One', startMs: 0 },
          { title: 'Two', startMs: 60_000 },
          { title: 'Three', startMs: 120_000 },
        ],
      }),
    );

    engine.emit({ positionMs: 65_000 });
    await store.nextChapter();
    expect(engine.seekCalls.at(-1)).toBe(120_000);

    engine.emit({ positionMs: 65_000 });
    await store.previousChapter();
    expect(engine.seekCalls.at(-1)).toBe(60_000);

    engine.emit({ positionMs: 61_000 });
    await store.previousChapter();
    expect(engine.seekCalls.at(-1)).toBe(0);
  });

  it('clamps seeks and reports position without waiting for the engine', async () => {
    const { engine, store } = setup();
    await store.start(makeRequest({ durationMs: 60_000 }));

    await store.seek(90_000);
    expect(engine.seekCalls.at(-1)).toBe(60_000);
    expect(store.getPosition()).toBe(60_000);

    await store.skip(-120_000);
    expect(engine.seekCalls.at(-1)).toBe(0);
  });

  it('adds bookmarks at the current position and keeps them locally', async () => {
    const { engine, storage, store } = setup();
    await store.start(makeRequest());
    engine.emit({ positionMs: 75_000 });

    const bookmark = store.addBookmark();

    expect(bookmark).toMatchObject({ positionMs: 75_000, chapterTitle: 'Two' });
    expect(store.getBookmarks()).toHaveLength(1);
    expect(storage.getItem('potaeto.audiobook.bookmarks.asset-1')).toContain('75000');
  });

  it('exposes a book view derived from the request', async () => {
    const { store } = setup();
    await store.start(makeRequest());

    expect(store.getBook()).toMatchObject({
      id: 'asset-1',
      title: 'Test Book',
      author: 'Test Author',
      durationMs: 600_000,
    });
    expect(store.getChapters().map((chapter) => chapter.title)).toEqual(['One', 'Two']);
  });

  it('detects chapter-per-file books but not single-file ones', () => {
    expect(
      bookUsesChapterAssets(
        [
          { title: 'One', startMs: 0, assetId: 'a1' },
          { title: 'Two', startMs: 0, assetId: 'a2' },
        ],
        'a1',
      ),
    ).toBe(true);
    expect(
      bookUsesChapterAssets(
        [
          { title: 'One', startMs: 0, assetId: null },
          { title: 'Two', startMs: 60_000, assetId: null },
        ],
        'a1',
      ),
    ).toBe(false);
  });

  it('starts a chapter-per-file book on the requested chapter asset', async () => {
    const { engine, store } = setup();
    await store.start(chapterRequest({ assetId: 'a2', mediaId: 'a2' }));

    expect(engine.loadCalls[0]).toMatchObject({
      mediaId: 'a2',
      assetId: 'a2',
      startPositionMs: 0,
    });
    expect(store.getChapterIndex()).toBe(1);
  });

  it('auto-advances to the next asset when the chapter file ends', async () => {
    const resolveChapterUrl = vi.fn(async (assetId: string) => `/media/${assetId}?t=t`);
    const { engine, store } = setup({ resolveChapterUrl });
    await store.start(chapterRequest());

    engine.emit({ status: 'ended', isPlaying: false, positionMs: 20_000 });

    await vi.waitFor(() => expect(engine.loadCalls).toHaveLength(2));
    expect(resolveChapterUrl).toHaveBeenCalledWith('a2');
    expect(engine.loadCalls[1]).toMatchObject({
      url: '/media/a2?t=t',
      mediaId: 'a2',
      assetId: 'a2',
      startPositionMs: 0,
      durationMs: 30_000,
    });
    expect(engine.seekCalls).toHaveLength(0);
    expect(engine.playCalls).toBeGreaterThan(0);
    expect(store.getChapterIndex()).toBe(1);
  });

  it('stays ended after the final chapter file', async () => {
    const resolveChapterUrl = vi.fn(async (assetId: string) => `/media/${assetId}?t=t`);
    const { engine, store } = setup({ resolveChapterUrl });
    await store.start(chapterRequest({ assetId: 'a3', mediaId: 'a3' }));

    engine.emit({ status: 'ended', isPlaying: false, positionMs: 40_000 });

    expect(resolveChapterUrl).not.toHaveBeenCalled();
    expect(engine.loadCalls).toHaveLength(1);
    expect(store.getSnapshot().status).toBe('ended');
    expect(store.getChapterIndex()).toBe(2);
  });

  it('loads the next URL from nextChapter when assets differ', async () => {
    const resolveChapterUrl = vi.fn(async (assetId: string) => `/media/${assetId}?t=t`);
    const { engine, store } = setup({ resolveChapterUrl });
    await store.start(chapterRequest());

    await store.nextChapter();

    expect(resolveChapterUrl).toHaveBeenCalledWith('a2');
    expect(engine.loadCalls.at(-1)).toMatchObject({
      mediaId: 'a2',
      startPositionMs: 0,
    });
    expect(store.getChapterIndex()).toBe(1);
  });

  it('returns to the previous chapter asset at 0', async () => {
    const resolveChapterUrl = vi.fn(async (assetId: string) => `/media/${assetId}?t=t`);
    const { engine, store } = setup({ resolveChapterUrl });
    await store.start(chapterRequest({ assetId: 'a2', mediaId: 'a2' }));

    await store.previousChapter();

    expect(resolveChapterUrl).toHaveBeenCalledWith('a1');
    expect(engine.loadCalls.at(-1)).toMatchObject({
      mediaId: 'a1',
      startPositionMs: 0,
    });
  });

  it('still seeks for same-asset chapters when a file ends', async () => {
    const { engine, store } = setup();
    await store.start(
      makeRequest({
        durationMs: 600_000,
        chapters: [
          { title: 'One', startMs: 0 },
          { title: 'Two', startMs: 60_000 },
        ],
      }),
    );

    engine.emit({ status: 'ended', isPlaying: false, positionMs: 30_000 });

    await vi.waitFor(() => expect(engine.seekCalls).toContain(60_000));
    expect(engine.loadCalls).toHaveLength(1);
    expect(engine.playCalls).toBeGreaterThan(0);
  });

  it('plays a chapter directly without creating another engine', async () => {
    const resolveChapterUrl = vi.fn(async (assetId: string) => `/media/${assetId}?t=t`);
    const { engine, store } = setup({ resolveChapterUrl });
    await store.start(chapterRequest());

    await store.playChapter(2);

    expect(resolveChapterUrl).toHaveBeenCalledWith('a3');
    // The same FakeEngine instance receives every load.
    expect(engine.loadCalls).toHaveLength(2);
    expect(engine.loadCalls[1]).toMatchObject({ mediaId: 'a3', assetId: 'a3' });
    expect(store.getChapterIndex()).toBe(2);
  });
});
