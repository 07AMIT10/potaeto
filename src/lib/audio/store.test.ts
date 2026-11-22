import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  isDue,
  PlayerStore,
  quantizePosition,
  readResumePosition,
} from './store';
import type { ProgressSink } from './progress';
import { FakeEngine, makeRequest, memoryStorage } from './fake-engine.test-helper';

const NOW_START = 1_000_000;

const stores: PlayerStore[] = [];

function setup() {
  const engine = new FakeEngine();
  const storage = memoryStorage();
  const clock = { now: NOW_START };
  const sink: ProgressSink = { save: vi.fn(async () => true) };
  const store = new PlayerStore({
    engine,
    progress: sink,
    storage,
    now: () => clock.now,
  });
  stores.push(store);
  return { engine, storage, clock, sink, store };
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
});
