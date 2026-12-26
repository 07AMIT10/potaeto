import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  SegmentRecorder,
  selectRecorderMimeType,
  type RecorderFactory,
  type RecorderLike,
  type SegmentRecorderOptions,
} from './capture';
import type { SealedSegment } from './types';

class FakeRecorder implements RecorderLike {
  state = 'inactive';
  ondataavailable: ((event: { data: Blob }) => void) | null = null;
  onstop: (() => void) | null = null;
  private chunks = 0;

  constructor(
    readonly instanceId: number,
    readonly mimeType?: string,
  ) {}

  start(): void {
    this.state = 'recording';
  }

  pause(): void {
    this.state = 'paused';
  }

  resume(): void {
    this.state = 'recording';
  }

  requestData(): void {
    this.emit(`seg${this.instanceId}-chunk${this.chunks}`);
    this.chunks += 1;
  }

  stop(): void {
    this.emit(`seg${this.instanceId}-final`);
    this.state = 'inactive';
    this.onstop?.();
  }

  private emit(text: string): void {
    this.ondataavailable?.({ data: new Blob([text], { type: 'video/webm' }) });
  }
}

function fakeFactory(instances: FakeRecorder[]): RecorderFactory {
  return (_stream, opts) => {
    const recorder = new FakeRecorder(instances.length, opts.mimeType);
    instances.push(recorder);
    return recorder;
  };
}

describe('selectRecorderMimeType', () => {
  it('prefers vp9, then vp8, then plain webm, then mp4', () => {
    expect(selectRecorderMimeType(() => true)).toBe('video/webm;codecs=vp9,opus');
    expect(
      selectRecorderMimeType((m) => m !== 'video/webm;codecs=vp9,opus'),
    ).toBe('video/webm;codecs=vp8,opus');
    expect(
      selectRecorderMimeType(
        (m) => m === 'video/webm' || m === 'video/mp4',
      ),
    ).toBe('video/webm');
    expect(selectRecorderMimeType((m) => m === 'video/mp4')).toBe('video/mp4');
    expect(selectRecorderMimeType(() => false)).toBe('');
  });
});

describe('SegmentRecorder', () => {
  let nowMs: number;

  beforeEach(() => {
    vi.useFakeTimers();
    nowMs = Date.parse('2026-01-01T21:00:00.000Z');
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  async function advance(ms: number): Promise<void> {
    nowMs += ms;
    await vi.advanceTimersByTimeAsync(ms);
  }

  function makeRecorder(
    instances: FakeRecorder[],
    extra: Partial<SegmentRecorderOptions> = {},
  ): SegmentRecorder {
    return new SegmentRecorder({} as MediaStream, {
      sessionId: 'sess-1',
      deviceId: 'dev-1',
      mimeType: 'video/webm;codecs=vp9,opus',
      recorderFactory: fakeFactory(instances),
      now: () => nowMs,
      ...extra,
    });
  }

  it('passes the selected mime and the spec bitrates to the factory', () => {
    vi.stubGlobal('MediaRecorder', { isTypeSupported: () => true });
    const seen: unknown[] = [];
    const recorder = new SegmentRecorder({} as MediaStream, {
      sessionId: 'sess-1',
      deviceId: 'dev-1',
      recorderFactory: (_stream, opts) => {
        seen.push(opts);
        return new FakeRecorder(0, opts.mimeType);
      },
      now: () => nowMs,
    });
    recorder.start();
    expect(seen[0]).toEqual({
      mimeType: 'video/webm;codecs=vp9,opus',
      videoBitsPerSecond: 1_100_000,
      audioBitsPerSecond: 64_000,
    });
    void recorder.stop();
  });

  it('selects the mime via MediaRecorder.isTypeSupported when none is given', async () => {
    vi.stubGlobal('MediaRecorder', {
      isTypeSupported: (m: string) => m === 'video/mp4',
    });
    const instances: FakeRecorder[] = [];
    const recorder = new SegmentRecorder({} as MediaStream, {
      sessionId: 'sess-1',
      deviceId: 'dev-1',
      recorderFactory: fakeFactory(instances),
      now: () => nowMs,
    });
    recorder.start();
    expect(instances[0].mimeType).toBe('video/mp4');
    await recorder.stop();
  });

  it('seals standalone 30 s segments and restarts the recorder for the next one', async () => {
    const instances: FakeRecorder[] = [];
    const sealed: SealedSegment[] = [];
    const recorder = makeRecorder(instances);
    recorder.onSegment((seg) => sealed.push(seg));

    recorder.start();
    await advance(30_000);

    expect(sealed).toHaveLength(1);
    expect(sealed[0].meta).toMatchObject({
      seq: 0,
      segmentId: 'dev-1:sess-1:0',
      startedWallIso: '2026-01-01T21:00:00.000Z',
      mime: 'video/webm;codecs=vp9,opus',
      durationSec: 30,
    });
    expect(sealed[0].meta.bytes).toBe(sealed[0].blob.size);
    expect(await sealed[0].blob.text()).toContain('seg0-final');
    // A fresh recorder was started for the open segment.
    expect(instances).toHaveLength(2);
    expect(instances[1].state).toBe('recording');

    await advance(30_000);
    expect(sealed).toHaveLength(2);
    expect(sealed[1].meta).toMatchObject({
      seq: 1,
      segmentId: 'dev-1:sess-1:1',
      startedWallIso: '2026-01-01T21:00:30.000Z',
    });
    expect(await sealed[1].blob.text()).toContain('seg1-final');

    // stop() also seals the currently open (third) segment.
    const all = await recorder.stop();
    expect(all.map((s) => s.meta.seq)).toEqual([0, 1, 2]);
    expect(await all[2].blob.text()).toContain('seg2-final');
  });

  it('fires a flush snapshot at every 5 s tick with the chunks so far', async () => {
    const instances: FakeRecorder[] = [];
    const flushes: Array<{ seq: number; text: string }> = [];
    const recorder = makeRecorder(instances, {
      onFlush: async (snapshot) => {
        flushes.push({ seq: snapshot.seq, text: await snapshot.blob.text() });
      },
    });

    recorder.start();
    await advance(5_000);
    expect(flushes).toHaveLength(1);
    expect(flushes[0]).toMatchObject({ seq: 0 });
    expect(flushes[0].text).toContain('seg0-chunk0');

    await advance(5_000);
    expect(flushes).toHaveLength(2);
    expect(flushes[1].text).toContain('seg0-chunk1');

    await recorder.stop();
  });

  it('pause holds the open segment; resume seals it after the remaining time', async () => {
    const instances: FakeRecorder[] = [];
    const sealed: SealedSegment[] = [];
    const recorder = makeRecorder(instances);
    recorder.onSegment((seg) => sealed.push(seg));

    recorder.start();
    await advance(10_000);
    recorder.pause();
    expect(instances[0].state).toBe('paused');

    await advance(60_000);
    expect(sealed).toHaveLength(0);

    recorder.resume();
    await advance(19_000);
    expect(sealed).toHaveLength(0);
    await advance(1_000);
    expect(sealed).toHaveLength(1);
    expect(sealed[0].meta.startedWallIso).toBe('2026-01-01T21:00:00.000Z');

    await recorder.stop();
  });

  it('stop seals the partial open segment and returns every sealed segment', async () => {
    const instances: FakeRecorder[] = [];
    const recorder = makeRecorder(instances);

    recorder.start();
    await advance(7_000);
    const segments = await recorder.stop();

    expect(segments).toHaveLength(1);
    expect(segments[0].meta.seq).toBe(0);
    // The partial tail carries its real recorded extent, not a nominal 30 s.
    expect(segments[0].meta.durationSec).toBe(7);
    expect(await segments[0].blob.text()).toContain('seg0-final');

    // Idempotent: a second stop returns the same sealed list, no new segment.
    await expect(recorder.stop()).resolves.toHaveLength(1);
    await advance(30_000);
    expect(instances).toHaveLength(1);
  });
});
