/**
 * Segmented `MediaRecorder` capture for the Self Journal.
 *
 * A recording is a chain of standalone ~30 s segments: the recorder is
 * stop/started per sealed segment via the injected factory (production:
 * `new MediaRecorder(stream, {mimeType, videoBitsPerSecond: 1_100_000,
 * audioBitsPerSecond: 64_000})`), and chunks are flushed into the open
 * segment every 5 s so a crash loses at most the open segment. The factory
 * is mandatory injection so tests run without a real camera.
 */

import type { SealedSegment } from './types';

export const RECORDER_VIDEO_BITS_PER_SECOND = 1_100_000;
export const RECORDER_AUDIO_BITS_PER_SECOND = 64_000;

/** Ordered codec preference (spec §5): never hardcode one browser's set. */
export const RECORDER_MIME_PREFERENCE = [
  'video/webm;codecs=vp9,opus',
  'video/webm;codecs=vp8,opus',
  'video/webm',
  'video/mp4',
] as const;

/** First supported recorder MIME type, or `''` when none is supported. */
export function selectRecorderMimeType(isSupported: (m: string) => boolean): string {
  for (const mime of RECORDER_MIME_PREFERENCE) {
    if (isSupported(mime)) return mime;
  }
  return '';
}

/** Deterministic segment identity: `deviceId:sessionId:seq` (spec §6.1). */
export function segmentIdFor(deviceId: string, sessionId: string, seq: number): string {
  return `${deviceId}:${sessionId}:${seq}`;
}

export interface RecorderOptions {
  mimeType: string;
  videoBitsPerSecond: number;
  audioBitsPerSecond: number;
}

/** Structural `MediaRecorder` subset the segmenter drives. */
export interface RecorderLike {
  state?: string;
  mimeType?: string;
  ondataavailable: ((event: { data: Blob }) => void) | null;
  onstop: (() => void) | null;
  start(timeslice?: number): void;
  stop(): void;
  pause(): void;
  resume(): void;
  requestData?: () => void;
}

export type RecorderFactory = (
  stream: MediaStream,
  opts: RecorderOptions,
) => RecorderLike;

/** Production factory: a real `MediaRecorder` at the spec bitrates. */
export function defaultRecorderFactory(
  stream: MediaStream,
  opts: RecorderOptions,
): RecorderLike {
  return new MediaRecorder(stream, {
    ...(opts.mimeType ? { mimeType: opts.mimeType } : {}),
    videoBitsPerSecond: RECORDER_VIDEO_BITS_PER_SECOND,
    audioBitsPerSecond: RECORDER_AUDIO_BITS_PER_SECOND,
  }) as unknown as RecorderLike;
}

function probeSupportedMime(): string {
  const recorderCtor = (globalThis as { MediaRecorder?: typeof MediaRecorder })
    .MediaRecorder;
  if (typeof recorderCtor?.isTypeSupported !== 'function') {
    return RECORDER_MIME_PREFERENCE[0];
  }
  return selectRecorderMimeType((m) => recorderCtor.isTypeSupported(m));
}

export interface SegmentRecorderOptions {
  /** Sealed segment length in seconds (default 30). */
  segmentSeconds?: number;
  /** Chunk flush cadence into the open segment, ms (default 5 s). */
  flushMs?: number;
  recorderFactory: RecorderFactory;
  sessionId: string;
  deviceId?: string;
  /** Omit to probe `MediaRecorder.isTypeSupported` in preference order. */
  mimeType?: string;
  /** Millisecond clock; injected in tests alongside fake timers. */
  now?: () => number;
  /** Snapshot of the open segment at every flush tick (crash-safety hook). */
  onFlush?: (snapshot: { seq: number; segmentId: string; blob: Blob }) => void;
}

type RecorderState = 'idle' | 'recording' | 'paused' | 'stopped';

/**
 * Drives one `MediaStream` through standalone sealed segments. Sealed
 * segments are emitted via `onSegment` as they close and also returned by
 * `stop()`; overlapping delivery is intentional (vault writes incrementally,
 * `stop()` reports the full take).
 */
export class SegmentRecorder {
  private readonly segmentMs: number;
  private readonly flushMs: number;
  private readonly mimeType: string;
  private readonly deviceId: string;
  private readonly now: () => number;

  private state: RecorderState = 'idle';
  private recorder: RecorderLike | null = null;
  private parts: Blob[] = [];
  private sealedSegments: SealedSegment[] = [];
  private seq = 0;
  private startedWallIso = '';
  private segmentStartNowMs = 0;
  private remainingMs = 0;
  private segmentTimer: ReturnType<typeof setTimeout> | null = null;
  private flushTimer: ReturnType<typeof setInterval> | null = null;
  private readonly segmentCallbacks = new Set<(seg: SealedSegment) => void>();
  private sealInFlight: Promise<void> | null = null;

  constructor(
    private readonly stream: MediaStream,
    private readonly opts: SegmentRecorderOptions,
  ) {
    this.segmentMs = (opts.segmentSeconds ?? 30) * 1000;
    this.flushMs = opts.flushMs ?? 5000;
    this.mimeType = opts.mimeType ?? probeSupportedMime();
    this.deviceId = opts.deviceId ?? 'unknown-device';
    this.now = opts.now ?? (() => Date.now());
  }

  start(): void {
    if (this.state !== 'idle') return;
    this.state = 'recording';
    this.beginSegment();
  }

  pause(): void {
    if (this.state !== 'recording') return;
    this.state = 'paused';
    this.remainingMs = Math.max(0, this.segmentMs - (this.now() - this.segmentStartNowMs));
    this.clearTimers();
    this.recorder?.pause();
  }

  resume(): void {
    if (this.state !== 'paused') return;
    this.state = 'recording';
    this.segmentStartNowMs = this.now() - (this.segmentMs - this.remainingMs);
    this.recorder?.resume();
    this.scheduleSegmentTimer(this.remainingMs);
    this.startFlushTimer();
  }

  async stop(): Promise<SealedSegment[]> {
    if (this.state === 'stopped') return [...this.sealedSegments];
    const wasRunning = this.state === 'recording' || this.state === 'paused';
    this.state = 'stopped';
    this.clearTimers();
    if (wasRunning && this.recorder) {
      await this.sealCurrentSegment();
    }
    return [...this.sealedSegments];
  }

  /**
   * The shared capture stream, handed to the live-helper tap (Task 8)
   * so the tap fans out from the same `getUserMedia` — no second call,
   * and the tap never stops tracks it does not own.
   */
  getStream(): MediaStream {
    return this.stream;
  }

  /** Register a sealed-segment callback; returns an unsubscribe function. */
  onSegment(cb: (seg: SealedSegment) => void): () => void {
    this.segmentCallbacks.add(cb);
    return () => {
      this.segmentCallbacks.delete(cb);
    };
  }

  private beginSegment(): void {
    this.parts = [];
    this.startedWallIso = new Date(this.now()).toISOString();
    this.segmentStartNowMs = this.now();
    this.remainingMs = this.segmentMs;

    const recorder = this.opts.recorderFactory(this.stream, {
      mimeType: this.mimeType,
      videoBitsPerSecond: RECORDER_VIDEO_BITS_PER_SECOND,
      audioBitsPerSecond: RECORDER_AUDIO_BITS_PER_SECOND,
    });
    this.recorder = recorder;
    recorder.ondataavailable = (event) => {
      if (event.data && event.data.size > 0) this.parts.push(event.data);
    };
    recorder.start();
    this.scheduleSegmentTimer(this.segmentMs);
    this.startFlushTimer();
  }

  private scheduleSegmentTimer(ms: number): void {
    if (this.segmentTimer) clearTimeout(this.segmentTimer);
    this.segmentTimer = setTimeout(() => {
      void this.sealAndContinue();
    }, ms);
  }

  private startFlushTimer(): void {
    this.stopFlushTimer();
    if (this.flushMs <= 0) return;
    this.flushTimer = setInterval(() => this.flushTick(), this.flushMs);
  }

  private flushTick(): void {
    this.recorder?.requestData?.();
    if (!this.opts.onFlush || this.parts.length === 0) return;
    const blob = new Blob(this.parts, {
      type: this.mimeType || this.parts[0]?.type || '',
    });
    this.opts.onFlush({
      seq: this.seq,
      segmentId: segmentIdFor(this.deviceId, this.opts.sessionId, this.seq),
      blob,
    });
  }

  private async sealAndContinue(): Promise<void> {
    if (this.state !== 'recording') return;
    this.clearTimers();
    await this.sealCurrentSegment();
    if (this.state === 'recording') this.beginSegment();
  }

  /** Stop the live recorder and seal whatever chunks it produced. */
  private async sealCurrentSegment(): Promise<void> {
    if (this.sealInFlight) return this.sealInFlight;
    this.sealInFlight = this.sealCurrentSegmentOnce().finally(() => {
      this.sealInFlight = null;
    });
    return this.sealInFlight;
  }

  private async sealCurrentSegmentOnce(): Promise<void> {
    const recorder = this.recorder;
    if (!recorder) return;
    const stopped = new Promise<void>((resolve) => {
      recorder.onstop = () => resolve();
      try {
        recorder.stop();
      } catch {
        resolve();
      }
    });
    await stopped;
    this.recorder = null;

    if (this.parts.length === 0) return;
    const mime =
      this.mimeType || recorder.mimeType || this.parts[0]?.type || 'video/webm';
    const blob = new Blob(this.parts, { type: mime });
    const segment: SealedSegment = {
      meta: {
        seq: this.seq,
        segmentId: segmentIdFor(this.deviceId, this.opts.sessionId, this.seq),
        startedWallIso: this.startedWallIso,
        mime,
        bytes: blob.size,
        // Real recorded extent: segmentStartNowMs is pause-adjusted on
        // resume, so a partial tail reports its actual length.
        durationSec: Math.max(0, (this.now() - this.segmentStartNowMs) / 1000),
      },
      blob,
    };
    this.seq += 1;
    this.parts = [];
    this.sealedSegments.push(segment);
    for (const cb of this.segmentCallbacks) cb(segment);
  }

  private clearTimers(): void {
    if (this.segmentTimer) {
      clearTimeout(this.segmentTimer);
      this.segmentTimer = null;
    }
    this.stopFlushTimer();
  }

  private stopFlushTimer(): void {
    if (this.flushTimer) {
      clearInterval(this.flushTimer);
      this.flushTimer = null;
    }
  }
}
