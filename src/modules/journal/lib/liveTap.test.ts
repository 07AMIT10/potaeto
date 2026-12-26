import { describe, expect, it, vi } from 'vitest';
import { attachLiveTap } from './liveTap';

class FakeProcessor {
  onaudioprocess: ((event: { inputBuffer: { getChannelData: (ch: number) => Float32Array } }) => void) | null =
    null;
  connect = vi.fn();
  disconnect = vi.fn();
}

class FakeSource {
  connect = vi.fn();
  disconnect = vi.fn();
}

class FakeAudioContext {
  sampleRate = 16000;
  destination = {};
  state = 'running';
  source = new FakeSource();
  processor = new FakeProcessor();
  resume = vi.fn(async () => undefined);
  close = vi.fn(async () => undefined);
  createMediaStreamSource = vi.fn(() => this.source);
  createScriptProcessor = vi.fn(() => this.processor);

  feed(samples: Float32Array): void {
    this.processor.onaudioprocess?.({
      inputBuffer: { getChannelData: () => samples },
    });
  }
}

function frames(durationSec: number, amplitude: number, sampleRate = 16000): Float32Array[] {
  const frameSamples = 2048;
  const total = Math.round(durationSec * sampleRate);
  const count = Math.ceil(total / frameSamples);
  const out: Float32Array[] = [];
  for (let i = 0; i < count; i += 1) {
    out.push(new Float32Array(frameSamples).fill(amplitude));
  }
  return out;
}

function feedAll(ctx: FakeAudioContext, list: Float32Array[]): void {
  for (const chunk of list) ctx.feed(chunk);
}

function wavDurationSec(blob: Blob): number {
  // 44-byte header, 16 kHz mono 16-bit PCM.
  return (blob.size - 44) / (16000 * 2);
}

function fakeStream(trackStop: ReturnType<typeof vi.fn>): MediaStream {
  return {
    getTracks: () => [{ stop: trackStop }],
    getAudioTracks: () => [{ stop: trackStop }],
    getVideoTracks: () => [],
  } as unknown as MediaStream;
}

describe('attachLiveTap', () => {
  it('emits one WAV chunk on silence after >=8s speech', () => {
    const ctx = new FakeAudioContext();
    const trackStop = vi.fn();
    const onChunk = vi.fn();
    const tap = attachLiveTap(fakeStream(trackStop), {
      onChunk,
      audioContext: ctx as unknown as AudioContext,
    });

    feedAll(ctx, frames(1, 0));
    feedAll(ctx, frames(9, 0.5));
    expect(onChunk).not.toHaveBeenCalled();
    feedAll(ctx, frames(2, 0));

    expect(onChunk).toHaveBeenCalledTimes(1);
    const blob = onChunk.mock.calls[0][0] as Blob;
    expect(blob.type).toBe('audio/wav');
    expect(wavDurationSec(blob)).toBeGreaterThanOrEqual(8);
    tap.detach();
  });

  it('cuts mid-speech at the 12s ceiling', () => {
    const ctx = new FakeAudioContext();
    const trackStop = vi.fn();
    const onChunk = vi.fn();
    const tap = attachLiveTap(fakeStream(trackStop), {
      onChunk,
      audioContext: ctx as unknown as AudioContext,
    });

    feedAll(ctx, frames(15, 0.5));
    expect(onChunk).toHaveBeenCalledTimes(1);
    const blob = onChunk.mock.calls[0][0] as Blob;
    const duration = wavDurationSec(blob);
    expect(duration).toBeGreaterThanOrEqual(11);
    expect(duration).toBeLessThanOrEqual(13);

    // The 3s remainder is below the 8s speech minimum: trailing silence
    // must not emit a second chunk.
    feedAll(ctx, frames(2, 0));
    expect(onChunk).toHaveBeenCalledTimes(1);
    tap.detach();
  });

  it('does not emit for short speech bursts', () => {
    const ctx = new FakeAudioContext();
    const trackStop = vi.fn();
    const onChunk = vi.fn();
    const tap = attachLiveTap(fakeStream(trackStop), {
      onChunk,
      audioContext: ctx as unknown as AudioContext,
    });

    feedAll(ctx, frames(3, 0.5));
    feedAll(ctx, frames(2, 0));
    expect(onChunk).not.toHaveBeenCalled();
    tap.detach();
  });

  it('never stops shared tracks on detach', () => {
    const ctx = new FakeAudioContext();
    const trackStop = vi.fn();
    const onChunk = vi.fn();
    const tap = attachLiveTap(fakeStream(trackStop), {
      onChunk,
      audioContext: ctx as unknown as AudioContext,
    });

    feedAll(ctx, frames(10, 0.5));
    feedAll(ctx, frames(2, 0));
    tap.detach();
    tap.detach();

    expect(trackStop).not.toHaveBeenCalled();
    expect(ctx.processor.onaudioprocess).toBeNull();
    expect(ctx.source.disconnect).toHaveBeenCalled();
    expect(ctx.processor.disconnect).toHaveBeenCalled();
    expect(onChunk).toHaveBeenCalledTimes(1);
  });
});
