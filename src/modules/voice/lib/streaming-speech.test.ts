import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { StreamingSpeechPlayer } from './streaming-speech';
import { VOICE_AUTH_REQUIRED_MESSAGE } from './auth';
import type { GaplessAudioPlayer } from './gapless-audio';
import type { SpeechPlayer } from './speech';

interface PcmStream {
  body: ReadableStream<Uint8Array>;
  push: (bytes: Uint8Array) => void;
  close: () => void;
}

function makePcmStream(): PcmStream {
  let controller!: ReadableStreamDefaultController<Uint8Array>;
  const body = new ReadableStream<Uint8Array>({
    start(c) {
      controller = c;
    },
  });
  return {
    body,
    push: (bytes) => controller.enqueue(bytes),
    close: () => controller.close(),
  };
}

function pcmBytes(samples: number[]): Uint8Array {
  return new Uint8Array(new Int16Array(samples).buffer);
}

function mockPlayer() {
  return {
    enqueueChunk: vi.fn(),
    isPlaying: vi.fn(() => false),
    interrupt: vi.fn(),
    reset: vi.fn(),
    close: vi.fn(),
    getNextPlayTime: vi.fn(() => 0),
    getActiveSourceCount: vi.fn(() => 0),
  } as unknown as GaplessAudioPlayer & {
    enqueueChunk: ReturnType<typeof vi.fn>;
    interrupt: ReturnType<typeof vi.fn>;
  };
}

function mockFallback() {
  const stream = {
    push: vi.fn(),
    end: vi.fn().mockResolvedValue(true),
    stop: vi.fn(),
  };
  const player = {
    startStream: vi.fn(() => stream),
    stop: vi.fn(),
    speak: vi.fn(),
    isSpeaking: vi.fn(() => false),
  } as unknown as SpeechPlayer;
  return { player, stream };
}

const flushTicks = () => new Promise((resolve) => setTimeout(resolve, 0));

describe('StreamingSpeechPlayer', () => {
  beforeEach(() => {
    vi.stubGlobal('fetch', vi.fn());
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it('starts playback before the stream ends', async () => {
    const stream = makePcmStream();
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue({
        ok: true,
        status: 200,
        headers: new Headers({ 'X-Audio-Rate': '24000', 'X-TTS-Engine': 'fallback' }),
        body: stream.body,
      })
    );

    const player = mockPlayer();
    const onEngine = vi.fn();
    const playerUnderTest = new StreamingSpeechPlayer({
      coreBaseUrl: 'http://127.0.0.1:8010',
      player,
      onEngine,
    });

    playerUnderTest.startStream();
    playerUnderTest.push('Hello there friend. ');

    stream.push(pcmBytes([1, 2, 3, 4]));
    await flushTicks();

    // First chunk is already scheduled although the response is still open.
    expect(player.enqueueChunk).toHaveBeenCalledTimes(1);
    expect(onEngine).toHaveBeenCalledWith('fallback');

    stream.push(pcmBytes([5, 6]));
    stream.close();
    await playerUnderTest.flush();

    expect(player.enqueueChunk).toHaveBeenCalledTimes(2);
  });

  it('limits in-flight sentence requests to two', async () => {
    const streams: PcmStream[] = [];
    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation(() => {
        const stream = makePcmStream();
        streams.push(stream);
        return Promise.resolve({
          ok: true,
          status: 200,
          headers: new Headers({ 'X-Audio-Rate': '24000' }),
          body: stream.body,
        });
      })
    );

    const playerUnderTest = new StreamingSpeechPlayer({ player: mockPlayer() });
    playerUnderTest.startStream();
    playerUnderTest.push('One. Two. Three. Four.');

    await flushTicks();
    expect(vi.mocked(fetch)).toHaveBeenCalledTimes(2);

    streams[0].push(pcmBytes([1, 2]));
    streams[0].close();
    await flushTicks();

    expect(vi.mocked(fetch)).toHaveBeenCalledTimes(3);

    streams[1].push(pcmBytes([3, 4]));
    streams[1].close();
    streams[2].close();

    await flushTicks();
    expect(vi.mocked(fetch)).toHaveBeenCalledTimes(4);

    streams[3].close();
    await playerUnderTest.flush();
    expect(vi.mocked(fetch)).toHaveBeenCalledTimes(4);
  });

  it('falls back to the WAV player when the stream endpoint rejects', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue({ ok: false, status: 503, headers: new Headers(), body: null })
    );

    const player = mockPlayer();
    const { player: fallback, stream: fallbackStream } = mockFallback();
    const playerUnderTest = new StreamingSpeechPlayer({ player, fallback });

    playerUnderTest.startStream();
    playerUnderTest.push('A sentence that should fall back. ');
    await playerUnderTest.flush();

    expect(fallback.startStream).toHaveBeenCalled();
    expect(fallbackStream.push).toHaveBeenCalledWith(expect.stringContaining('fall back'));
    expect(player.enqueueChunk).not.toHaveBeenCalled();
  });

  it('restarts streaming after stop()', async () => {
    const streams: PcmStream[] = [];
    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation(() => {
        const stream = makePcmStream();
        streams.push(stream);
        return Promise.resolve({
          ok: true,
          status: 200,
          headers: new Headers(),
          body: stream.body,
        });
      })
    );

    const player = mockPlayer();
    const playerUnderTest = new StreamingSpeechPlayer({ player });
    playerUnderTest.startStream();
    playerUnderTest.push('First turn. ');
    await flushTicks();
    playerUnderTest.stop();

    playerUnderTest.startStream();
    playerUnderTest.push('Second turn. ');
    await flushTicks();
    streams[streams.length - 1].push(pcmBytes([7, 8]));
    streams[streams.length - 1].close();
    await playerUnderTest.flush();

    expect(player.enqueueChunk).toHaveBeenCalled();
  });

  it('aborts the request and purges audio on stop()', async () => {
    const signals: AbortSignal[] = [];
    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((_url: string, init: RequestInit) => {
        signals.push(init.signal as AbortSignal);
        const stream = makePcmStream();
        return Promise.resolve({
          ok: true,
          status: 200,
          headers: new Headers(),
          body: stream.body,
        });
      })
    );

    const player = mockPlayer();
    const playerUnderTest = new StreamingSpeechPlayer({ player });
    playerUnderTest.startStream();
    playerUnderTest.push('One sentence. ');
    await flushTicks();

    playerUnderTest.stop();

    expect(signals[0]?.aborted).toBe(true);
    expect(player.interrupt).toHaveBeenCalled();
  });

  it('ignores text pushed after stop() until the next startStream()', async () => {
    let fetches = 0;
    const emptyStream = () =>
      new ReadableStream<Uint8Array>({
        start(controller) {
          controller.close();
        },
      });
    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation(() => {
        fetches++;
        return Promise.resolve({
          ok: true,
          status: 200,
          headers: new Headers(),
          body: emptyStream(),
        });
      })
    );

    const player = mockPlayer();
    const playerUnderTest = new StreamingSpeechPlayer({ player });

    playerUnderTest.startStream();
    playerUnderTest.push('First sentence. ');
    await flushTicks();
    expect(fetches).toBe(1);

    // Barge-in: the caller stops this turn, but the LLM token loop is still
    // running and keeps pushing the rest of the reply. Those pushes must not
    // restart synthesis/playback behind the user's back.
    playerUnderTest.stop();
    playerUnderTest.push('Second sentence. ');
    await flushTicks();

    expect(fetches).toBe(1);
    await expect(playerUnderTest.flush()).resolves.toBeUndefined();

    // A new turn re-arms the player.
    playerUnderTest.startStream();
    playerUnderTest.push('Third sentence. ');
    await flushTicks();
    expect(fetches).toBe(2);
  });

  it('sends bearer and credentials on every sentence request', async () => {
    localStorage.setItem('potaeto_device_token', 'device-token');
    const emptyStream = () =>
      new ReadableStream<Uint8Array>({
        start(controller) {
          controller.close();
        },
      });
    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation(() =>
        Promise.resolve({
          ok: true,
          status: 200,
          headers: new Headers(),
          body: emptyStream(),
        })
      )
    );

    const playerUnderTest = new StreamingSpeechPlayer({
      player: mockPlayer(),
      coreBaseUrl: 'http://127.0.0.1:8010',
    });
    playerUnderTest.startStream();
    playerUnderTest.push('One. Two.');
    await playerUnderTest.flush();

    const calls = vi.mocked(fetch).mock.calls;
    expect(calls.length).toBeGreaterThanOrEqual(2);
    for (const [, init] of calls) {
      expect(init?.credentials).toBe('include');
      expect(new Headers(init?.headers).get('authorization')).toBe('Bearer device-token');
    }
  });

  it('stops without WAV fallback when the second sentence returns 401', async () => {
    localStorage.setItem('potaeto_device_token', 'device-token');
    let calls = 0;
    const firstStream = makePcmStream();
    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation(() => {
        const call = calls++;
        if (call === 0) {
          return Promise.resolve({
            ok: true,
            status: 200,
            headers: new Headers(),
            body: firstStream.body,
          });
        }
        return Promise.resolve({
          ok: false,
          status: 401,
          headers: new Headers(),
          body: null,
        });
      })
    );

    const player = mockPlayer();
    const { player: fallback, stream: fallbackStream } = mockFallback();
    const onAuthError = vi.fn();
    const playerUnderTest = new StreamingSpeechPlayer({
      player,
      fallback,
      maxPrefetch: 1,
    });

    playerUnderTest.startStream({ onAuthError });
    playerUnderTest.push('First sentence. Second sentence.');
    await flushTicks();

    firstStream.push(pcmBytes([1, 2]));
    firstStream.close();
    await playerUnderTest.flush();

    expect(fallback.startStream).not.toHaveBeenCalled();
    expect(fallbackStream.push).not.toHaveBeenCalled();
    expect(onAuthError).toHaveBeenCalledTimes(1);
    expect(onAuthError).toHaveBeenCalledWith(VOICE_AUTH_REQUIRED_MESSAGE);
  });
});

describe('StreamingSpeechPlayer lifecycle and fallback', () => {
  beforeEach(() => {
    vi.stubGlobal('fetch', vi.fn());
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it('reuses one gapless player across turns and closes it only on dispose', () => {
    const playerUnderTest = new StreamingSpeechPlayer();

    playerUnderTest.startStream();
    const firstPlayer = playerUnderTest.getPlayer();
    expect(firstPlayer).not.toBeNull();

    playerUnderTest.stop();
    playerUnderTest.startStream();

    expect(playerUnderTest.getPlayer()).toBe(firstPlayer);

    const closeSpy = vi.spyOn(firstPlayer!, 'close');
    playerUnderTest.dispose();
    expect(closeSpy).toHaveBeenCalledTimes(1);
    expect(playerUnderTest.getPlayer()).toBeNull();
  });

  it('reports isSpeaking while streamed audio is scheduled and stops after stop()', async () => {
    const stream = makePcmStream();
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue({
        ok: true,
        status: 200,
        headers: new Headers({ 'X-TTS-Engine': 'kokoro' }),
        body: stream.body,
      })
    );

    const player = mockPlayer();
    vi.mocked(player.isPlaying).mockReturnValue(true);
    const playerUnderTest = new StreamingSpeechPlayer({ player });

    playerUnderTest.startStream();
    expect(playerUnderTest.isSpeaking()).toBe(false);

    playerUnderTest.push('A sentence to speak. ');
    await flushTicks();
    stream.push(pcmBytes([1, 2, 3, 4]));
    await flushTicks();

    expect(playerUnderTest.isSpeaking()).toBe(true);

    playerUnderTest.stop();
    expect(playerUnderTest.isSpeaking()).toBe(false);
    expect(player.interrupt).toHaveBeenCalled();
  });

  it('interrupts gapless audio and replays the failed sentence as WAV', async () => {
    let firstStream: PcmStream | null = null;
    let calls = 0;
    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation(() => {
        const call = calls++;
        if (call === 0) {
          firstStream = makePcmStream();
          return Promise.resolve({
            ok: true,
            status: 200,
            headers: new Headers({ 'X-TTS-Engine': 'kokoro' }),
            body: firstStream.body,
          });
        }
        return Promise.resolve({ ok: false, status: 503, headers: new Headers(), body: null });
      })
    );

    const player = mockPlayer();
    vi.mocked(player.isPlaying).mockReturnValue(true);
    const { player: fallback, stream: fallbackStream } = mockFallback();
    const playerUnderTest = new StreamingSpeechPlayer({ player, fallback });

    playerUnderTest.startStream();
    playerUnderTest.push('First sentence works. Second sentence fails. Third sentence follows.');
    await flushTicks();

    firstStream!.push(pcmBytes([1, 2, 3, 4]));
    firstStream!.close();
    await flushTicks();

    expect(player.interrupt).toHaveBeenCalled();
    expect(fallback.startStream).toHaveBeenCalled();
    expect(fallbackStream.push).toHaveBeenCalled();
    const spoken = String(fallbackStream.push.mock.calls[0][0]);
    expect(spoken).toContain('Second sentence fails.');
    expect(spoken).not.toContain('First sentence works.');
  });
});
