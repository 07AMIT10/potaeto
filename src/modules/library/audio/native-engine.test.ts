import { describe, expect, it, vi } from 'vitest';

// The bridge module only needs the platform flag; avoid loading Tauri plugins.
vi.mock('@/lib/native/platform', () => ({
  isTauri: () => false,
}));

vi.mock('@/lib/core/config', () => ({
  resolveCoreBaseUrl: vi.fn(() => ''),
}));

import { resolveCoreBaseUrl } from '@/lib/core/config';
import {
  AUDIOBOOK_COMMANDS,
  type AudiobookBridge,
} from '@/modules/library/native/audiobook';
import type { HtmlAudioEngine } from './html-engine';
import { mapNativeState, NativeAudioEngine, toNativePlayRequest } from './native-engine';
import { idlePlayerState, type PlayRequest, type PlayerState } from './types';
import { makeRequest } from './fake-engine.test-helper';

interface BridgeHarness {
  bridge: AudiobookBridge;
  invoke: ReturnType<typeof vi.fn>;
  addPluginListener: ReturnType<typeof vi.fn>;
  unregister: ReturnType<typeof vi.fn>;
}

function makeBridge(
  handler?: (command: string, args?: Record<string, unknown>) => unknown,
): BridgeHarness {
  const invoke = vi.fn(async (command: string, args?: Record<string, unknown>) => {
    if (handler) return handler(command, args);
    if (command === AUDIOBOOK_COMMANDS.initialize) {
      return { status: 'paused', positionMs: 0, durationMs: 0, rate: 1 };
    }
    if (command === AUDIOBOOK_COMMANDS.play) {
      return {
        status: 'playing',
        positionMs: 42_000,
        durationMs: 600_000,
        rate: 1,
        mediaId: 'asset-1',
      };
    }
    return { status: 'paused', positionMs: 1000, durationMs: 600_000, rate: 1 };
  });
  const unregister = vi.fn(async () => {});
  const addPluginListener = vi.fn(async () => ({ unregister }));
  return {
    // The concrete bridge is generic; the harness keeps the bare mock so
    // assertions can inspect `.mock.calls`.
    bridge: { invoke, addPluginListener } as unknown as AudiobookBridge,
    invoke,
    addPluginListener,
    unregister,
  };
}

function fakeFallback() {
  const paused: PlayerState = { ...idlePlayerState(), status: 'paused' };
  const playing: PlayerState = { ...paused, status: 'playing', isPlaying: true };
  return {
    load: vi.fn(async (_request: PlayRequest) => paused),
    play: vi.fn(async () => playing),
    pause: vi.fn(async () => paused),
    seek: vi.fn(async (_positionMs: number) => paused),
    setRate: vi.fn(async (_rate: number) => paused),
    setSleepTimer: vi.fn(async (_durationMs: number | null) => {}),
    getState: vi.fn(async () => paused),
    onState: vi.fn(() => () => {}),
    dispose: vi.fn(async () => {}),
    getElement: vi.fn(() => ({ src: '' })),
  };
}

function asFallback(value: ReturnType<typeof fakeFallback>): HtmlAudioEngine {
  return value as unknown as HtmlAudioEngine;
}

describe('mapNativeState', () => {
  it('maps camelCase Media3 state', () => {
    const state = mapNativeState({
      status: 'PLAYING',
      positionMs: 5000,
      durationMs: 600_000,
      rate: 1.25,
      mediaId: 'asset-1',
      buffering: false,
    });

    expect(state).toMatchObject({
      status: 'playing',
      isPlaying: true,
      buffering: false,
      positionMs: 5000,
      durationMs: 600_000,
      rate: 1.25,
      mediaId: 'asset-1',
    });
  });

  it('accepts snake_case fields and numeric strings from JNI', () => {
    const state = mapNativeState({
      status: 'buffering',
      position_ms: '12000',
      duration_ms: '600000',
      buffered_ms: '20000',
      is_playing: false,
      speed: 1.5,
      media_id: 'asset-2',
    });

    expect(state.status).toBe('buffering');
    expect(state.isPlaying).toBe(false);
    expect(state.positionMs).toBe(12_000);
    expect(state.durationMs).toBe(600_000);
    expect(state.bufferedMs).toBe(20_000);
    expect(state.rate).toBe(1.5);
    expect(state.mediaId).toBe('asset-2');
  });

  it('inherits missing fields from the previous state', () => {
    const previous: PlayerState = {
      ...idlePlayerState(),
      status: 'playing',
      isPlaying: true,
      positionMs: 30_000,
      durationMs: 600_000,
      rate: 1.25,
      mediaId: 'asset-9',
    };

    const state = mapNativeState({}, previous);

    expect(state.positionMs).toBe(30_000);
    expect(state.durationMs).toBe(600_000);
    expect(state.rate).toBe(1.25);
    expect(state.mediaId).toBe('asset-9');
    expect(state.status).toBe('playing');
  });

  it('clamps positions and normalises Kotlin status names', () => {
    expect(
      mapNativeState({ status: 'completed', positionMs: 700_000, durationMs: 600_000 }),
    ).toMatchObject({ status: 'ended', positionMs: 600_000 });

    expect(mapNativeState({ status: 'preparing' }).status).toBe('loading');
    expect(mapNativeState({ status: 'failed', error: 'decoder' })).toMatchObject({
      status: 'error',
      error: 'decoder',
    });
  });

  it('survives a non-object payload', () => {
    const previous = { ...idlePlayerState(), positionMs: 1000 };
    expect(mapNativeState(null, previous)).toEqual(previous);
  });
});

describe('toNativePlayRequest', () => {
  it('drops derived chapter bounds and keeps the ticket URL verbatim', () => {
    const request: PlayRequest = makeRequest({
      chapters: [
        { title: 'One', startMs: 0, endMs: 60_000 },
        { title: 'Two', startMs: 60_000 },
      ],
      isHls: true,
      url: '/v1/library/hls/token/index.m3u8',
    });

    const payload = toNativePlayRequest(request);

    expect(payload.url).toBe('/v1/library/hls/token/index.m3u8');
    expect(payload.isHls).toBe(true);
    expect(payload.chapters).toEqual([
      { title: 'One', startMs: 0 },
      { title: 'Two', startMs: 60_000 },
    ]);
  });

  it('forwards the progress chapter id only when one is set', () => {
    expect(toNativePlayRequest(makeRequest({ chapterId: 'c2' })).chapterId).toBe('c2');
    expect('chapterId' in toNativePlayRequest(makeRequest())).toBe(false);
  });
});

describe('NativeAudioEngine', () => {
  it('initializes the plugin, loads, and listens for state pushes', async () => {
    const harness = makeBridge();
    const engine = new NativeAudioEngine({ loadBridge: async () => harness.bridge });
    const states: PlayerState[] = [];
    engine.onState((state) => states.push(state));

    const loaded = await engine.load(makeRequest());

    expect(harness.invoke).toHaveBeenCalledWith(AUDIOBOOK_COMMANDS.initialize);
    expect(harness.invoke).toHaveBeenCalledWith(
      AUDIOBOOK_COMMANDS.play,
      expect.objectContaining({
        request: expect.objectContaining({ mediaId: 'asset-1', isHls: false }),
      }),
    );
    expect(harness.addPluginListener).toHaveBeenCalledWith(
      'audiobook',
      'state',
      expect.any(Function),
    );
    expect(loaded.status).toBe('playing');
    expect(loaded.positionMs).toBe(42_000);

    const callback = harness.addPluginListener.mock.calls[0][2] as (payload: unknown) => void;
    callback({ status: 'paused', positionMs: 9000, durationMs: 600_000, rate: 1 });

    expect(states.at(-1)?.positionMs).toBe(9000);
    expect(states.at(-1)?.status).toBe('paused');
  });

  it('passes seek/rate/sleep commands with the documented argument names', async () => {
    const harness = makeBridge();
    const engine = new NativeAudioEngine({ loadBridge: async () => harness.bridge });
    await engine.load(makeRequest());

    await engine.seek(123_000);
    await engine.setRate(1.5);
    await engine.setSleepTimer(90_000);

    expect(harness.invoke).toHaveBeenCalledWith(AUDIOBOOK_COMMANDS.seekTo, {
      positionMs: 123_000,
    });
    expect(harness.invoke).toHaveBeenCalledWith(AUDIOBOOK_COMMANDS.setRate, { rate: 1.5 });
    expect(harness.invoke).toHaveBeenCalledWith(AUDIOBOOK_COMMANDS.setSleepTimer, {
      durationMs: 90_000,
    });
  });

  it('rewinds before resuming when the book has ended', async () => {
    const harness = makeBridge((command) => {
      if (command === AUDIOBOOK_COMMANDS.initialize) {
        return { status: 'paused', positionMs: 0, durationMs: 600_000, rate: 1 };
      }
      if (command === AUDIOBOOK_COMMANDS.play) {
        return { status: 'playing', positionMs: 0, durationMs: 600_000, rate: 1 };
      }
      if (command === AUDIOBOOK_COMMANDS.seekTo) {
        return { status: 'paused', positionMs: 0, durationMs: 600_000, rate: 1 };
      }
      return { status: 'playing', positionMs: 1000, durationMs: 600_000, rate: 1 };
    });
    const engine = new NativeAudioEngine({ loadBridge: async () => harness.bridge });
    await engine.load(makeRequest());

    const callback = harness.addPluginListener.mock.calls[0][2] as (payload: unknown) => void;
    callback({ status: 'ended', positionMs: 600_000, durationMs: 600_000, rate: 1 });
    await engine.play();

    const commands = harness.invoke.mock.calls.map(([command]) => command);
    const seekAt = commands.lastIndexOf(AUDIOBOOK_COMMANDS.seekTo);
    const resumeAt = commands.lastIndexOf(AUDIOBOOK_COMMANDS.resume);
    expect(seekAt).toBeGreaterThan(-1);
    expect(resumeAt).toBeGreaterThan(seekAt);
    expect(harness.invoke).toHaveBeenCalledWith(AUDIOBOOK_COMMANDS.seekTo, {
      positionMs: 0,
    });
  });

  it('falls back to the HTML engine when initialization fails', async () => {
    const fallback = fakeFallback();
    const engine = new NativeAudioEngine({
      loadBridge: async () => {
        throw new Error('plugin missing');
      },
      fallback: asFallback(fallback),
    });

    const state = await engine.pause();

    expect(fallback.pause).toHaveBeenCalledTimes(1);
    expect(state.status).toBe('paused');
  });

  it('falls back when the play command fails mid-session', async () => {
    const fallback = fakeFallback();
    const harness = makeBridge((command) => {
      if (command === AUDIOBOOK_COMMANDS.initialize) {
        return { status: 'idle' };
      }
      throw new Error('native crash');
    });
    const engine = new NativeAudioEngine({
      loadBridge: async () => harness.bridge,
      fallback: asFallback(fallback),
    });

    await engine.load(makeRequest());

    expect(fallback.load).toHaveBeenCalledTimes(1);
    expect(fallback.load.mock.calls[0][0]).toMatchObject({ mediaId: 'asset-1' });
  });

  it('unregisters the listener and disposes the plugin', async () => {
    const harness = makeBridge();
    const engine = new NativeAudioEngine({ loadBridge: async () => harness.bridge });
    await engine.load(makeRequest());
    await engine.dispose();

    expect(harness.unregister).toHaveBeenCalledTimes(1);
    expect(harness.invoke).toHaveBeenCalledWith(AUDIOBOOK_COMMANDS.dispose);
  });

  it('getState warms the bridge and reports a session that is already playing', async () => {
    const harness = makeBridge((command) => {
      if (command === AUDIOBOOK_COMMANDS.initialize) {
        return { status: 'idle' };
      }
      if (command === AUDIOBOOK_COMMANDS.getState) {
        return {
          status: 'playing',
          positionMs: 5_000_000,
          durationMs: 7_200_000,
          rate: 1,
          mediaId: 'asset-9',
        };
      }
      return { status: 'paused', positionMs: 0, durationMs: 0, rate: 1 };
    });
    const engine = new NativeAudioEngine({ loadBridge: async () => harness.bridge });

    const state = await engine.getState();

    expect(harness.invoke).toHaveBeenCalledWith(AUDIOBOOK_COMMANDS.initialize);
    expect(
      harness.invoke.mock.calls.some(
        ([command]) => command === AUDIOBOOK_COMMANDS.getState,
      ),
    ).toBe(true);
    expect(state).toMatchObject({
      status: 'playing',
      isPlaying: true,
      positionMs: 5_000_000,
      mediaId: 'asset-9',
    });
  });

  it('sends configure once after initialization with the injected args', async () => {
    const harness = makeBridge((command) => {
      if (command === AUDIOBOOK_COMMANDS.initialize) return { status: 'idle' };
      if (command === AUDIOBOOK_COMMANDS.getState) {
        return { status: 'paused', positionMs: 0, durationMs: 0, rate: 1 };
      }
      return { status: 'idle' };
    });
    const configureArgsProvider = vi.fn(() => ({
      coreBaseUrl: 'https://core.example',
      authToken: 'device-token',
    }));
    const engine = new NativeAudioEngine({
      loadBridge: async () => harness.bridge,
      configureArgsProvider,
    });

    await engine.getState();
    // ensureBridge is memoised: a second call must not re-configure.
    await engine.getState();

    const configureCalls = harness.invoke.mock.calls.filter(
      ([command]) => command === AUDIOBOOK_COMMANDS.configure,
    );
    expect(configureCalls).toHaveLength(1);
    expect(harness.invoke).toHaveBeenCalledWith(AUDIOBOOK_COMMANDS.configure, {
      coreBaseUrl: 'https://core.example',
      authToken: 'device-token',
    });
  });

  it('builds the default configure args from core config and the device token', async () => {
    vi.mocked(resolveCoreBaseUrl).mockReturnValue('https://core.example');
    window.localStorage.setItem('potaeto_device_token', 'device-token');
    const harness = makeBridge((command) => {
      if (command === AUDIOBOOK_COMMANDS.getState) {
        return { status: 'paused', positionMs: 0, durationMs: 0, rate: 1 };
      }
      return { status: 'idle' };
    });
    const engine = new NativeAudioEngine({ loadBridge: async () => harness.bridge });

    try {
      await engine.getState();
      expect(harness.invoke).toHaveBeenCalledWith(AUDIOBOOK_COMMANDS.configure, {
        coreBaseUrl: 'https://core.example',
        authToken: 'device-token',
      });
    } finally {
      vi.mocked(resolveCoreBaseUrl).mockReturnValue('');
      window.localStorage.removeItem('potaeto_device_token');
    }
  });

  it('skips configure when the core URL or token is missing', async () => {
    vi.mocked(resolveCoreBaseUrl).mockReturnValue('');
    const harness = makeBridge((command) => {
      if (command === AUDIOBOOK_COMMANDS.getState) {
        return { status: 'paused', positionMs: 0, durationMs: 0, rate: 1 };
      }
      return { status: 'idle' };
    });
    const engine = new NativeAudioEngine({ loadBridge: async () => harness.bridge });

    await engine.getState();
    // No token in storage either.
    expect(
      harness.invoke.mock.calls.some(
        ([command]) => command === AUDIOBOOK_COMMANDS.configure,
      ),
    ).toBe(false);

    // Token present but still no core URL.
    window.localStorage.setItem('potaeto_device_token', 'device-token');
    const second = new NativeAudioEngine({ loadBridge: async () => harness.bridge });
    try {
      await second.getState();
      expect(
        harness.invoke.mock.calls.some(
          ([command]) => command === AUDIOBOOK_COMMANDS.configure,
        ),
      ).toBe(false);
    } finally {
      window.localStorage.removeItem('potaeto_device_token');
    }
  });

  it('ignores a rejected configure and still reports state', async () => {
    const harness = makeBridge((command) => {
      if (command === AUDIOBOOK_COMMANDS.configure) {
        throw new Error('configure rejected');
      }
      if (command === AUDIOBOOK_COMMANDS.getState) {
        return { status: 'playing', positionMs: 1_000, durationMs: 600_000, rate: 1 };
      }
      return { status: 'idle' };
    });
    const engine = new NativeAudioEngine({
      loadBridge: async () => harness.bridge,
      configureArgsProvider: () => ({
        coreBaseUrl: 'https://core.example',
        authToken: 'device-token',
      }),
    });

    const state = await engine.getState();

    expect(state.status).toBe('playing');
    expect(harness.invoke).toHaveBeenCalledWith(
      AUDIOBOOK_COMMANDS.configure,
      expect.objectContaining({ authToken: 'device-token' }),
    );
  });
});
