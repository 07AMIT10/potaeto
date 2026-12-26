import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => ({
  createAudioEngine: vi.fn(() => {
    throw new Error('PlayerProvider created a second engine');
  }),
}));

vi.mock('@/modules/library/audio/engine', () => ({
  createAudioEngine: mocks.createAudioEngine,
}));

import { PlayerStore } from '@/modules/library/audio/store';
import type { PlayRequest } from '@/modules/library/audio/types';
import { FakeEngine, makeRequest, memoryStorage } from '@/modules/library/audio/fake-engine.test-helper';
import { PlayerProvider, usePlayer } from './PlayerProvider';

const stores: PlayerStore[] = [];
const engines: FakeEngine[] = [];

function StartButton({ request }: { request: PlayRequest }) {
  const { play } = usePlayer();
  return (
    <button type="button" onClick={() => void play(request)}>
      start chapter book
    </button>
  );
}

function setup() {
  const engine = new FakeEngine();
  const store = new PlayerStore({
    engine,
    storage: memoryStorage(),
    now: () => 1_000_000,
  });
  stores.push(store);
  engines.push(engine);
  return { engine, store };
}

afterEach(() => {
  cleanup();
  for (const store of stores.splice(0)) store.dispose();
  engines.splice(0);
  mocks.createAudioEngine.mockReset();
  mocks.createAudioEngine.mockImplementation(() => {
    throw new Error('PlayerProvider created a second engine');
  });
});

describe('PlayerProvider', () => {
  it('uses the injected store instead of creating another engine', async () => {
    const { store } = setup();
    await act(async () => {
      await store.start(makeRequest());
    });

    render(
      <PlayerProvider store={store}>
        <p>Library page</p>
      </PlayerProvider>,
    );

    expect(mocks.createAudioEngine).not.toHaveBeenCalled();
    expect(screen.getByText('Library page')).toBeInTheDocument();
    expect(screen.getByText('Test Book')).toBeInTheDocument();
  });

  it('shows the mini player and opens the full sheet', async () => {
    const { store } = setup();
    await act(async () => {
      await store.start(makeRequest());
    });

    render(<PlayerProvider store={store} renderPlayers />);

    fireEvent.click(screen.getByRole('button', { name: /open player/i }));

    const dialog = screen.getByRole('dialog', { name: 'Now playing' });
    expect(dialog).toBeInTheDocument();
    expect(screen.getByRole('slider', { name: 'Seek Test Book' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Back 30 seconds' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Forward 30 seconds' })).toBeInTheDocument();
  });

  it('changes speed and seeks from the chapter list', async () => {
    const { engine, store } = setup();
    await act(async () => {
      await store.start(
        makeRequest({
          chapters: [
            { title: 'One', startMs: 0 },
            { title: 'Two', startMs: 60_000 },
          ],
        }),
      );
    });

    render(<PlayerProvider store={store} renderPlayers />);
    fireEvent.click(screen.getByRole('button', { name: /open player/i }));

    fireEvent.click(screen.getByRole('button', { name: /speed/i }));
    fireEvent.click(screen.getByRole('button', { name: '1.5×' }));
    expect(engine.rateCalls).toContain(1.5);

    fireEvent.click(screen.getByRole('button', { name: /Two/ }));
    expect(engine.seekCalls).toContain(60_000);
  });

  it('toggles playback from the mini player', async () => {
    const { engine, store } = setup();
    await act(async () => {
      await store.start(makeRequest());
    });

    render(<PlayerProvider store={store} renderPlayers />);

    fireEvent.click(screen.getByRole('button', { name: 'Pause' }));
    expect(engine.pauseCalls).toBe(1);

    fireEvent.click(screen.getByRole('button', { name: 'Play' }));
    expect(engine.playCalls).toBeGreaterThan(0);
  });

  it('wires resolveChapterUrl into the store for chapter files', async () => {
    const engine = new FakeEngine();
    mocks.createAudioEngine.mockImplementation(() => engine as never);
    const resolveChapterUrl = vi.fn(async (assetId: string) => `/media/${assetId}?t=t`);
    const request = makeRequest({
      url: '/media/a1?t=t1',
      mediaId: 'a1',
      assetId: 'a1',
      durationMs: 20_000,
      chapters: [
        { title: 'One', startMs: 0, endMs: 20_000, assetId: 'a1' },
        { title: 'Two', startMs: 0, endMs: 30_000, assetId: 'a2' },
      ],
    });

    render(
      <PlayerProvider resolveChapterUrl={resolveChapterUrl} renderPlayers={false}>
        <StartButton request={request} />
      </PlayerProvider>,
    );

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'start chapter book' }));
    });
    await act(async () => {
      await vi.waitFor(() => expect(engine.loadCalls).toHaveLength(1));
    });

    await act(async () => {
      engine.emit({ status: 'ended', isPlaying: false, positionMs: 20_000 });
      await vi.waitFor(() => expect(engine.loadCalls).toHaveLength(2));
    });

    expect(resolveChapterUrl).toHaveBeenCalledWith('a2');
    expect(engine.loadCalls[1]).toMatchObject({ mediaId: 'a2', startPositionMs: 0 });
  });
});
