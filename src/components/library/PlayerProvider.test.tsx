import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => ({
  createAudioEngine: vi.fn(() => {
    throw new Error('PlayerProvider created a second engine');
  }),
}));

vi.mock('@/lib/audio/engine', () => ({
  createAudioEngine: mocks.createAudioEngine,
}));

import { PlayerStore } from '@/lib/audio/store';
import { FakeEngine, makeRequest, memoryStorage } from '@/lib/audio/fake-engine.test-helper';
import { PlayerProvider } from './PlayerProvider';

const stores: PlayerStore[] = [];
const engines: FakeEngine[] = [];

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
  mocks.createAudioEngine.mockClear();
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
});
