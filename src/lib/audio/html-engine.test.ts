import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { classifyMediaError, HtmlAudioEngine } from './html-engine';
import { makeRequest } from './fake-engine.test-helper';
import type { PlayerState } from './types';

function makeEngine(): HtmlAudioEngine {
  return new HtmlAudioEngine();
}

beforeEach(() => {
  // jsdom has no media pipeline; these events/state are driven manually.
  vi.spyOn(HTMLMediaElement.prototype, 'play').mockResolvedValue(undefined);
  vi.spyOn(HTMLMediaElement.prototype, 'pause').mockImplementation(() => {});
  vi.spyOn(HTMLMediaElement.prototype, 'load').mockImplementation(() => {});
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe('classifyMediaError', () => {
  it('maps MediaError codes to stable strings', () => {
    expect(classifyMediaError({ code: 1 } as MediaError)).toBe('aborted');
    expect(classifyMediaError({ code: 2 } as MediaError)).toBe('network');
    expect(classifyMediaError({ code: 3 } as MediaError)).toBe('decode');
    expect(classifyMediaError({ code: 4 } as MediaError)).toBe('unsupported');
    expect(classifyMediaError(null, 0)).toBe('unknown');
    expect(classifyMediaError(null, 3)).toBe('unsupported');
  });
});

describe('HtmlAudioEngine', () => {
  it('creates exactly one <audio> element per engine and preloads metadata', async () => {
    const createElement = vi.spyOn(document, 'createElement');
    const engine = makeEngine();

    await engine.load(makeRequest());
    await engine.seek(1000);
    await engine.dispose();

    const audioCalls = createElement.mock.calls.filter(([tag]) => tag === 'audio');
    expect(audioCalls).toHaveLength(1);
    expect(engine.getElement().preload).toBe('metadata');
  });

  it('loads the ticketed URL verbatim and reports a loading state', async () => {
    const engine = makeEngine();
    const request = makeRequest({
      url: '/v1/library/hls/path-token/index.m3u8',
      isHls: true,
      startPositionMs: 5000,
      rate: 1.25,
    });

    const state = await engine.load(request);

    expect(state).toMatchObject({
      status: 'loading',
      mediaId: 'asset-1',
      durationMs: 600_000,
      rate: 1.25,
      positionMs: 5000,
    });
    expect(engine.getElement().getAttribute('src')).toBe(
      '/v1/library/hls/path-token/index.m3u8',
    );
    expect(engine.getElement().playbackRate).toBe(1.25);
  });

  it('mirrors media events into player states and notifies subscribers', async () => {
    const engine = makeEngine();
    await engine.load(makeRequest());
    const states: PlayerState[] = [];
    engine.onState((state) => states.push(state));
    const audio = engine.getElement();

    audio.dispatchEvent(new Event('play'));
    expect(await engine.getState()).toMatchObject({ status: 'playing', isPlaying: true });

    audio.dispatchEvent(new Event('waiting'));
    expect(await engine.getState()).toMatchObject({ status: 'buffering', buffering: true });

    audio.dispatchEvent(new Event('pause'));
    expect(await engine.getState()).toMatchObject({ status: 'paused', isPlaying: false });

    audio.dispatchEvent(new Event('ended'));
    expect(await engine.getState()).toMatchObject({ status: 'ended', isPlaying: false });
    expect(states.length).toBeGreaterThanOrEqual(4);
  });

  it('classifies a failed load as an error state', async () => {
    const engine = makeEngine();
    await engine.load(makeRequest());
    const audio = engine.getElement();
    Object.defineProperty(audio, 'error', { configurable: true, value: { code: 3 } });
    Object.defineProperty(audio, 'networkState', { configurable: true, value: 3 });

    audio.dispatchEvent(new Event('error'));

    expect(await engine.getState()).toMatchObject({ status: 'error', error: 'decode' });
  });

  it('clamps seeks and rates', async () => {
    const engine = makeEngine();
    await engine.load(makeRequest({ durationMs: 60_000 }));

    const seekState = await engine.seek(999_000);
    expect(seekState.positionMs).toBe(60_000);
    expect((await engine.seek(-5000)).positionMs).toBe(0);

    expect((await engine.setRate(9)).rate).toBe(3);
    expect((await engine.setRate(0.1)).rate).toBe(0.5);
  });

  it('pauses at the end of a sleep timer', async () => {
    vi.useFakeTimers();
    try {
      const engine = makeEngine();
      await engine.load(makeRequest());
      await engine.setSleepTimer(1000);
      vi.advanceTimersByTime(1000);
      await Promise.resolve();
      expect(await engine.getState()).toMatchObject({ status: 'paused', isPlaying: false });
    } finally {
      vi.useRealTimers();
    }
  });

  it('is idempotent on dispose', async () => {
    const engine = makeEngine();
    await engine.load(makeRequest());
    await engine.dispose();
    await expect(engine.dispose()).resolves.toBeUndefined();
    expect(engine.getElement().getAttribute('src')).toBeNull();
  });
});
