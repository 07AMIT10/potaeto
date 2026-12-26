/**
 * Sentence-streaming server speech with gapless Web Audio playback.
 *
 * This is the chat auto-speak path for Kokoro: text tokens are split into
 * capped sentences, at most two `POST /v1/voice/stream/tts` requests are in
 * flight at a time, and PCM bytes are scheduled as they arrive (never after the
 * whole reply downloads). When the stream endpoint is unavailable, the browser
 * or server cannot stream, or a request fails, playback falls back to the WAV
 * `SpeechPlayer`.
 */

import { resolveCoreBaseUrl } from '@/lib/core/config';
import { surfaceVoiceAuthError, voiceRequestInit } from './auth';
import { GaplessAudioPlayer } from './gapless-audio';
import {
  ClientSentenceSplitter,
  SpeechPlayer,
  type SpeechOptions,
  type SpeechStream,
} from './speech';

export interface StreamingSpeechOptions extends SpeechOptions {
  /** Override the gapless player (tests, or a caller that owns the audio graph). */
  player?: GaplessAudioPlayer;
  /** Override the WAV fallback player. */
  fallback?: SpeechPlayer;
  /** Maximum simultaneous sentence requests. Defaults to 2. */
  maxPrefetch?: number;
  /** Called when the server reports which engine produced the audio. */
  onEngine?: (engine: string) => void;
}

const ENGINE_LABELS: Record<string, string> = {
  kokoro: 'Kokoro',
  piper: 'Piper',
  supertonic: 'SuperTonic',
  fallback: 'fallback tone',
  'wav-fallback': 'WAV fallback',
};

/** Human-readable label for an `X-TTS-Engine` value. */
export function describeTtsEngine(engine: string): string {
  return ENGINE_LABELS[engine] ?? engine;
}

const DEFAULT_SAMPLE_RATE = 24000;
const DEFAULT_MAX_PREFETCH = 2;

function concatBytes(a: Uint8Array, b: Uint8Array): Uint8Array {
  const merged = new Uint8Array(a.byteLength + b.byteLength);
  merged.set(a, 0);
  merged.set(b, a.byteLength);
  return merged;
}

export class StreamingSpeechPlayer {
  private options: StreamingSpeechOptions = {};
  private splitter = new ClientSentenceSplitter();
  private player: GaplessAudioPlayer | null = null;
  private ownedPlayer: GaplessAudioPlayer | null = null;
  private fallback: SpeechPlayer;
  private fallbackStream: SpeechStream | null = null;
  private abortController: AbortController | null = null;

  private sentences: string[] = [];
  private fetchPromises = new Map<number, Promise<Response | null>>();
  private nextToFetch = 0;
  private nextToConsume = 0;
  private maxPrefetch = DEFAULT_MAX_PREFETCH;

  private consumerRunning = false;
  private consumerStreamId = 0;
  private streamEnded = false;
  private drained = true;
  private drainResolvers: Array<() => void> = [];
  private wakeConsumer: (() => void) | null = null;

  private streamId = 0;
  private stopped = true;
  private usingFallback = false;
  private authFailed = false;
  private playedAny = false;
  private collectedText = '';
  private detectedEngine: string | null = null;
  private playbackDone = true;
  private playbackResolvers: Array<() => void> = [];

  constructor(options: StreamingSpeechOptions = {}) {
    this.options = options;
    this.fallback = options.fallback ?? new SpeechPlayer();
  }

  getPlayer(): GaplessAudioPlayer | null {
    return this.player;
  }

  /** Engine reported by the last response (`X-TTS-Engine`), if any. */
  getLastEngine(): string | null {
    return this.detectedEngine;
  }

  /** True while streamed (or WAV-fallback) audio is actually audible. */
  isSpeaking(): boolean {
    if (this.usingFallback) {
      return this.fallbackStream ? this.fallback.isSpeaking() : false;
    }
    if (this.playbackDone) return false;
    try {
      return this.player?.isPlaying() ?? false;
    } catch {
      return false;
    }
  }

  /** Begin a new stream, discarding any queued or playing audio. */
  startStream(options: StreamingSpeechOptions = {}): void {
    this.stop();
    this.options = { ...this.options, ...options };
    this.maxPrefetch = Math.max(1, this.options.maxPrefetch ?? DEFAULT_MAX_PREFETCH);
    this.streamId++;
    this.splitter = new ClientSentenceSplitter();
    this.sentences = [];
    this.fetchPromises = new Map();
    this.nextToFetch = 0;
    this.nextToConsume = 0;
    this.streamEnded = false;
    this.drained = false;
    this.drainResolvers = [];
    this.usingFallback = false;
    this.authFailed = false;
    this.playedAny = false;
    this.collectedText = '';
    this.detectedEngine = null;
    this.playbackDone = true;
    this.playbackResolvers = [];
    this.abortController = new AbortController();
    this.player = this.options.player ?? this.ensureOwnedPlayer();
    this.stopped = false;
    try {
      // A reused player is still in the interrupted state from the previous
      // turn; reset clears it without discarding the AudioContext.
      this.player.reset();
    } catch {
      // A custom player may not support reset; enqueue will surface issues.
    }

    if (!this.isSupported()) {
      this.activateFallback('unsupported');
    }
  }

  /**
   * Release the owned AudioContext. Call on unmount: mobile browsers cap the
   * number of live AudioContexts, so a per-turn player eventually goes silent.
   */
  dispose(): void {
    this.stop();
    try {
      this.ownedPlayer?.close();
    } catch {
      // Ignore audio teardown errors.
    }
    this.ownedPlayer = null;
    this.player = null;
  }

  private ensureOwnedPlayer(): GaplessAudioPlayer {
    if (!this.ownedPlayer) {
      this.ownedPlayer = new GaplessAudioPlayer({
        sampleRate: DEFAULT_SAMPLE_RATE,
        onEnded: () => this.markPlaybackDone(),
      });
    }
    return this.ownedPlayer;
  }

  /** Push an LLM token (or any text chunk). Completed sentences start streaming. */
  push(token: string): void {
    if (!token || this.stopped) return;
    this.collectedText += token;

    if (this.usingFallback) {
      this.fallbackStream?.push(token);
      return;
    }

    const units = this.splitter.push(token);
    if (units.length) {
      this.sentences.push(...units);
      this.fillPrefetch();
      this.ensureConsumer();
      this.wakeConsumer?.();
    }
  }

  /** Flush trailing text and resolve once every sentence has been enqueued. */
  async flush(): Promise<void> {
    if (this.stopped) return;

    if (!this.usingFallback) {
      const units = this.splitter.flush();
      if (units.length) {
        this.sentences.push(...units);
        this.fillPrefetch();
      }
      this.streamEnded = true;
      if (this.drained) {
        // Nothing was ever queued (empty reply).
      } else {
        this.ensureConsumer();
        this.wakeConsumer?.();
        if (!this.drained) {
          await new Promise<void>((resolve) => {
            if (this.drained) resolve();
            else this.drainResolvers.push(resolve);
          });
        }
      }
    }

    if (this.usingFallback) {
      try {
        await this.fallbackStream?.end();
      } catch {
        // The WAV fallback already best-effort failed; do not throw at the caller.
      }
      return;
    }

    // Wait for scheduled audio to finish when we own the gapless player, so
    // hands-free turns do not start listening over our own speech.
    if (!this.options.player && this.player && !this.playbackDone) {
      await new Promise<void>((resolve) => {
        if (this.playbackDone) resolve();
        else this.playbackResolvers.push(resolve);
      });
    }
  }

  /** Stop immediately: abort fetches, purge scheduled audio, and stop fallback speech. */
  stop(): void {
    this.stopped = true;
    this.streamId++;
    this.abortController?.abort();
    this.abortController = null;
    this.fetchPromises.clear();
    this.sentences = [];
    this.nextToFetch = 0;
    this.nextToConsume = 0;
    this.streamEnded = false;
    this.drained = true;
    this.wakeConsumer = null;
    this.resolveDrain();
    this.usingFallback = false;
    this.authFailed = false;
    this.collectedText = '';
    this.markPlaybackDone();

    try {
      this.player?.interrupt();
    } catch {
      // Ignore audio teardown errors.
    }

    try {
      this.fallbackStream?.stop();
    } catch {
      // Ignore fallback teardown errors.
    }
    this.fallbackStream = null;
  }

  private isSupported(): boolean {
    if (this.options.player) return true;
    if (typeof window === 'undefined') return false;
    const audioCtx =
      typeof AudioContext !== 'undefined' ||
      typeof (window as unknown as { webkitAudioContext?: unknown }).webkitAudioContext !==
        'undefined';
    return audioCtx && typeof fetch !== 'undefined' && typeof ReadableStream !== 'undefined';
  }

  private resolveDrain(): void {
    this.drained = true;
    const resolvers = this.drainResolvers;
    this.drainResolvers = [];
    for (const resolve of resolvers) resolve();
  }

  private fillPrefetch(): void {
    if (this.usingFallback || this.authFailed) return;
    while (
      this.fetchPromises.size < this.maxPrefetch &&
      this.nextToFetch < this.sentences.length
    ) {
      const index = this.nextToFetch++;
      this.fetchPromises.set(index, this.requestSentence(this.sentences[index]));
    }
  }

  private ensureConsumer(): void {
    if (this.usingFallback) return;
    if (this.consumerRunning && this.consumerStreamId === this.streamId) return;
    this.consumerRunning = true;
    this.consumerStreamId = this.streamId;
    void this.consumeLoop();
  }

  private async requestSentence(text: string): Promise<Response | null> {
    const baseUrl = resolveCoreBaseUrl(this.options.coreBaseUrl);

    try {
      return await fetch(
        `${baseUrl}/v1/voice/stream/tts`,
        voiceRequestInit(
          {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              text,
              voice: this.options.voice || 'kokoro:af_bella+af_heart',
              speed: this.options.rate ?? 1.0,
            }),
            signal: this.abortController?.signal,
          },
          this.options.authToken
        )
      );
    } catch {
      return null;
    }
  }

  private async consumeLoop(): Promise<void> {
    const streamId = this.streamId;
    try {
      while (this.streamId === streamId && !this.authFailed) {
        if (this.nextToConsume >= this.sentences.length) {
          if (this.streamEnded) {
            this.resolveDrain();
            break;
          }
          await new Promise<void>((resolve) => {
            this.wakeConsumer = resolve;
          });
          this.wakeConsumer = null;
          continue;
        }

        this.fillPrefetch();
        const index = this.nextToConsume++;
        const responsePromise = this.fetchPromises.get(index);
        this.fetchPromises.delete(index);
        const response = responsePromise ? await responsePromise : null;

        if (this.streamId !== streamId) return;

        // A 401 means the device must re-pair. Stop cleanly: never fall back
        // to WAV/device TTS and never overlap the sentence that already played.
        if (response?.status === 401) {
          this.authFailed = true;
          surfaceVoiceAuthError(this.options.onAuthError);
          this.resolveDrain();
          return;
        }

        if (!response || !response.ok || !response.body) {
          this.activateFallback(response ? `http ${response.status}` : 'network');
          return;
        }

        this.noteEngine(response.headers.get('x-tts-engine'));
        await this.pipeResponse(response, streamId);
        if (this.usingFallback) return;
        this.fillPrefetch();
      }
    } finally {
      if (this.consumerStreamId === streamId) this.consumerRunning = false;
    }
  }

  private async pipeResponse(response: Response, streamId: number): Promise<void> {
    if (!response.body) return;
    const reader = response.body.getReader();
    let carry: Uint8Array | null = null;

    try {
      while (true) {
        const { done, value } = await reader.read();
        if (this.streamId !== streamId) {
          try {
            await reader.cancel();
          } catch {
            // Reader may already be closed.
          }
          return;
        }
        if (done) break;
        if (!value || value.byteLength === 0) continue;

        let bytes: Uint8Array = value;
        if (carry) {
          bytes = concatBytes(carry, bytes);
          carry = null;
        }
        if (bytes.byteLength % 2 !== 0) {
          carry = bytes.slice(bytes.byteLength - 1);
          bytes = bytes.slice(0, bytes.byteLength - 1);
        }
        if (bytes.byteLength === 0) continue;

        const aligned = bytes.byteOffset % 2 === 0 ? bytes : bytes.slice();
        this.enqueuePcm(
          new Int16Array(aligned.buffer, aligned.byteOffset, aligned.byteLength / 2)
        );
        if (this.usingFallback) return;
      }
    } catch {
      if (this.streamId === streamId) this.activateFallback('stream');
      return;
    } finally {
      try {
        reader.releaseLock();
      } catch {
        // Ignore release errors.
      }
    }
  }

  private enqueuePcm(samples: Int16Array): void {
    if (this.stopped || this.usingFallback || !this.player || samples.length === 0) return;
    try {
      this.playbackDone = false;
      this.player.enqueueChunk(samples);
      this.playedAny = true;
    } catch {
      this.activateFallback('audio');
    }
  }

  private markPlaybackDone(): void {
    this.playbackDone = true;
    const resolvers = this.playbackResolvers;
    this.playbackResolvers = [];
    for (const resolve of resolvers) resolve();
  }

  private noteEngine(engine: string | null): void {
    if (!engine || engine === this.detectedEngine) return;
    this.detectedEngine = engine;
    this.options.onEngine?.(engine);
  }

  private activateFallback(reason: string): void {
    if (this.stopped || this.usingFallback) return;
    this.usingFallback = true;
    this.abortController?.abort();
    this.abortController = null;
    this.fetchPromises.clear();
    this.resolveDrain();
    this.noteEngine('wav-fallback');

    // Halt already-scheduled PCM so the WAV fallback never overlaps it, and
    // release any flush() waiter that was waiting for gapless playback.
    try {
      this.player?.interrupt();
    } catch {
      // Ignore audio teardown errors.
    }
    this.markPlaybackDone();

    if (typeof console !== 'undefined') {
      console.info(`[speech] streaming unavailable (${reason}); using WAV fallback`);
    }

    try {
      this.fallbackStream = this.fallback.startStream(this.options);
    } catch {
      this.fallbackStream = null;
      return;
    }

    if (!this.fallbackStream) return;
    if (!this.playedAny) {
      if (this.collectedText) this.fallbackStream.push(this.collectedText);
    } else {
      // nextToConsume has already advanced past the in-flight sentence, so
      // replay from that sentence (not after it) to avoid skipping audio.
      const resumeIndex = Math.max(0, this.nextToConsume - 1);
      const remaining = this.sentences.slice(resumeIndex).join(' ');
      if (remaining) this.fallbackStream.push(remaining);
    }
  }
}

export const streamingSpeechPlayer = new StreamingSpeechPlayer();
