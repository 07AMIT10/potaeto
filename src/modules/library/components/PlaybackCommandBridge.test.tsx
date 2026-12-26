import { act, cleanup, render } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { PlayerStore, resetLastKnownRequestForTests } from '@/modules/library/audio/store';
import type { PlayerState } from '@/modules/library/audio/types';
import { FakeEngine, makeRequest, memoryStorage } from '@/modules/library/audio/fake-engine.test-helper';
import {
  type PlaybackBridgeApi,
  type PlayerCommand,
  type PlayerRemoteState,
  type PlayerStateInput,
} from '@/modules/library/lib/player-api';
import { PlaybackCommandBridge } from './PlaybackCommandBridge';

let clock = 1_700_000_000_000;

function command(overrides: Partial<PlayerCommand> = {}): PlayerCommand {
  return {
    id: 'pc1',
    action: 'play',
    workId: 'w1',
    chapterId: null,
    assetId: 'asset-1',
    positionSeconds: 0,
    chapterDelta: null,
    rate: null,
    issuedBy: 'agent',
    createdAt: new Date(clock).toISOString(),
    expiresAt: new Date(clock + 60_000).toISOString(),
    ...overrides,
  };
}

function remoteState(input: PlayerStateInput): PlayerRemoteState {
  return {
    active: true,
    heartbeatAt: null,
    heartbeatAgeSeconds: 0,
    work: null,
    chapter: null,
    asset: null,
    positionSeconds: input.positionSeconds ?? 0,
    status: input.status ?? 'idle',
    rate: input.rate ?? 1,
    volume: 1,
    deviceId: input.deviceId ?? null,
    updatedAt: null,
  };
}

function fakeApi(commands: PlayerCommand[][] = []): {
  api: PlaybackBridgeApi;
  pending: ReturnType<typeof vi.fn>;
  ack: ReturnType<typeof vi.fn>;
  putState: ReturnType<typeof vi.fn>;
  resolvePlay: ReturnType<typeof vi.fn>;
} {
  const pending = vi.fn();
  for (const batch of commands) pending.mockResolvedValueOnce(batch);
  pending.mockResolvedValue([]);

  const ack = vi.fn().mockResolvedValue(undefined);
  const putState = vi.fn(async (input: PlayerStateInput) => remoteState(input));
  const resolvePlay = vi.fn(async () => makeRequest({ workId: 'w1' }));

  return {
    api: { pending, ack, putState, resolvePlay } as PlaybackBridgeApi,
    pending,
    ack,
    putState,
    resolvePlay,
  };
}

const stores: PlayerStore[] = [];

function makeStore(engine = new FakeEngine()) {
  const store = new PlayerStore({
    engine,
    storage: memoryStorage(),
    now: () => clock,
  });
  stores.push(store);
  return { store, engine };
}

async function flush(ms = 0): Promise<void> {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

function mount(store: PlayerStore, api: PlaybackBridgeApi) {
  return render(
    <PlaybackCommandBridge
      store={store}
      api={api}
      pollMs={1_000}
      heartbeatMs={5_000}
      reportThrottleMs={1_000}
      now={() => clock}
      deviceId="test-device"
    />,
  );
}

beforeEach(() => {
  vi.useFakeTimers();
  clock = 1_700_000_000_000;
  resetLastKnownRequestForTests();
});

afterEach(() => {
  cleanup();
  for (const store of stores.splice(0)) store.dispose();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe('PlaybackCommandBridge', () => {
  it('resolves and starts a play command, then acks it', async () => {
    const { store, engine } = makeStore();
    const { api, ack, resolvePlay, putState } = fakeApi([[command()]]);

    mount(store, api);
    await flush();

    expect(resolvePlay).toHaveBeenCalledWith(
      expect.objectContaining({ id: 'pc1', action: 'play' }),
    );
    expect(engine.loadCalls).toHaveLength(1);
    expect(engine.playCalls).toBe(1);
    expect(ack).toHaveBeenCalledWith('pc1', 'applied', undefined);

    expect(putState).toHaveBeenCalled();
    expect(
      putState.mock.calls.some(
        ([input]) =>
          (input as PlayerStateInput).status === 'playing' &&
          (input as PlayerStateInput).assetId === 'asset-1',
      ),
    ).toBe(true);
  });

  it('applies pause and seek commands to the store', async () => {
    const { store, engine } = makeStore();
    await store.start(makeRequest());
    const { api, ack } = fakeApi([
      [command({ id: 'pc-pause', action: 'pause' })],
      [command({ id: 'pc-seek', action: 'seek', positionSeconds: 30 })],
    ]);

    mount(store, api);
    await flush();
    expect(engine.pauseCalls).toBe(1);
    expect(ack).toHaveBeenCalledWith('pc-pause', 'applied', undefined);

    await flush(1_000);
    expect(engine.seekCalls).toContain(30_000);
    expect(ack).toHaveBeenCalledWith('pc-seek', 'applied', undefined);
  });

  it('publishes the new position after a command on a book-less surface', async () => {
    // The chat page has the bridge but no loaded book; a remote seek must still
    // update the core's player state, not just refresh the heartbeat.
    const { store, engine } = makeStore();
    const { api, putState } = fakeApi([
      [command({ id: 'pc-seek', action: 'seek', positionSeconds: 30 })],
    ]);

    mount(store, api);
    await flush();
    await flush(1_000);

    expect(engine.seekCalls).toContain(30_000);
    expect(
      putState.mock.calls.some(
        ([input]) =>
          (input as PlayerStateInput).positionSeconds === 30 &&
          (input as PlayerStateInput).assetId === undefined,
      ),
    ).toBe(true);
  });

  it('reports the current chapter id with player state', async () => {
    const { store } = makeStore();
    await store.start(
      makeRequest({
        chapters: [
          { id: 'c1', title: 'One', startMs: 0 },
          { id: 'c2', title: 'Two', startMs: 60_000 },
        ],
      }),
    );
    const { api, putState } = fakeApi([]);

    mount(store, api);
    await flush();

    expect(
      putState.mock.calls.some(
        ([input]) => (input as PlayerStateInput).chapterId === 'c1',
      ),
    ).toBe(true);
  });

  it('acks a failed play as autoplay_blocked', async () => {
    class BlockedEngine extends FakeEngine {
      async play(): Promise<PlayerState> {
        const error = new Error('blocked');
        error.name = 'NotAllowedError';
        throw error;
      }
    }

    const { store } = makeStore(new BlockedEngine());
    const { api, ack } = fakeApi([[command()]]);

    mount(store, api);
    await flush();

    expect(ack).toHaveBeenCalledWith('pc1', 'failed', {
      error: 'autoplay_blocked',
    });
  });

  it('applies a command id only once and acks it once', async () => {
    const { store, engine } = makeStore();
    const duplicate = command();
    const { api, ack, pending } = fakeApi([[duplicate], [duplicate]]);

    mount(store, api);
    await flush();
    await flush(1_000);

    expect(pending).toHaveBeenCalledTimes(2);
    expect(engine.loadCalls).toHaveLength(1);
    expect(ack).toHaveBeenCalledTimes(1);
  });

  it('ignores expired commands without acking', async () => {
    const { store, engine } = makeStore();
    const expired = command({ expiresAt: new Date(clock - 1_000).toISOString() });
    const { api, ack, resolvePlay } = fakeApi([[expired]]);

    mount(store, api);
    await flush();

    expect(resolvePlay).not.toHaveBeenCalled();
    expect(engine.loadCalls).toHaveLength(0);
    expect(ack).not.toHaveBeenCalled();
  });

  it('writes a heartbeat on mount and periodically while playing', async () => {
    const { store } = makeStore();
    await store.start(makeRequest());
    const { api, putState } = fakeApi([]);

    mount(store, api);
    await flush();
    const initial = putState.mock.calls.length;
    expect(initial).toBeGreaterThan(0);
    const last = putState.mock.calls[initial - 1][0] as PlayerStateInput;
    expect(last).toMatchObject({
      assetId: 'asset-1',
      status: 'playing',
      deviceId: 'test-device',
    });

    await flush(5_000);
    expect(putState.mock.calls.length).toBeGreaterThan(initial);
  });
});
