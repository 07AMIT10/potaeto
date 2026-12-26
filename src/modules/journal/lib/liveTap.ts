/**
 * Live-helper audio tap for the Self Journal (spec §7.1).
 *
 * Taps the recording's existing `MediaStream` (never a second
 * `getUserMedia`) through one `AudioContext.createMediaStreamSource`,
 * chunks audio with RMS VAD reusing the hands-free thresholds, and
 * emits 16 kHz WAV blobs sized for the batch Whisper endpoint on the
 * user's own voice worker. `detach()` disconnects only the nodes this
 * tap created — it never stops tracks it does not own.
 */

import {
  HANDS_FREE_SPEECH_THRESHOLD,
  pcmToWav,
  resampleTo16k,
} from '@/modules/voice';

export interface LiveTapOptions {
  onChunk: (wav: Blob) => void;
  /** Silence after speech that commits a chunk, ms (default 1500). */
  silenceMs?: number;
  /** Minimum accumulated speech before a pause commits, ms (default 8000). */
  minSpeechMs?: number;
  /** Hard ceiling that cuts a chunk mid-speech, ms (default 12000). */
  maxChunkMs?: number;
  /** RMS speech threshold; defaults to the hands-free threshold. */
  speechThreshold?: number;
  /** Injected clock for activity callbacks/tests. */
  now?: () => number;
  /** Injected context (tests); production resolves `window.AudioContext`. */
  audioContext?: AudioContext;
  /** Fires on speech/silence transitions; drives the 60s silence warning. */
  onActivity?: (speaking: boolean, atMs: number) => void;
}

export interface LiveTapHandle {
  detach(): void;
}

function resolveAudioContext(injected?: AudioContext): AudioContext {
  if (injected) return injected;
  const win = typeof window !== 'undefined' ? (window as unknown as {
    AudioContext?: typeof AudioContext;
    webkitAudioContext?: typeof AudioContext;
  }) : {};
  const Ctor = win.AudioContext ?? win.webkitAudioContext;
  if (!Ctor) throw new Error('Web Audio API (AudioContext) is not available');
  return new Ctor();
}

function rms(samples: Float32Array): number {
  let sum = 0;
  for (let i = 0; i < samples.length; i += 1) sum += samples[i] * samples[i];
  return Math.sqrt(sum / (samples.length || 1));
}

export function attachLiveTap(stream: MediaStream, opts: LiveTapOptions): LiveTapHandle {
  const silenceMs = opts.silenceMs ?? 1500;
  const minSpeechMs = opts.minSpeechMs ?? 8000;
  const maxChunkMs = opts.maxChunkMs ?? 12000;
  const threshold = opts.speechThreshold ?? HANDS_FREE_SPEECH_THRESHOLD;
  const now = opts.now ?? (() => Date.now());
  const ctx = resolveAudioContext(opts.audioContext);
  const ownsContext = !opts.audioContext;

  const source = ctx.createMediaStreamSource(stream);
  // ScriptProcessor path, mirroring `streaming-stt.ts`'s fallback: a
  // capture processor feeding the VAD below (the diary recorder keeps
  // its own sink on the same stream).
  const processor = ctx.createScriptProcessor(2048, 1, 1);

  let detached = false;
  let buffered: Float32Array[] = [];
  let bufferedSamples = 0;
  let speechSamples = 0;
  let silenceRunSamples = 0;
  let speaking = false;

  const emit = (pauseTriggered: boolean): void => {
    if (bufferedSamples === 0) return;
    const merged = new Float32Array(bufferedSamples);
    let offset = 0;
    for (const part of buffered) {
      merged.set(part, offset);
      offset += part.length;
    }
    buffered = [];
    bufferedSamples = 0;
    speechSamples = 0;
    silenceRunSamples = 0;
    // A ceiling cut mid-speech is not a silence transition.
    if (pauseTriggered && speaking) {
      speaking = false;
      opts.onActivity?.(false, now());
    }
    const resampled = resampleTo16k(merged, ctx.sampleRate);
    opts.onChunk(pcmToWav(resampled, 16000, 1));
  };

  processor.onaudioprocess = (event: AudioProcessingEvent) => {
    if (detached) return;
    const input = new Float32Array(event.inputBuffer.getChannelData(0));
    const isSpeech = rms(input) >= threshold;
    if (isSpeech) {
      if (!speaking) {
        speaking = true;
        opts.onActivity?.(true, now());
      }
      speechSamples += input.length;
      silenceRunSamples = 0;
    } else {
      silenceRunSamples += input.length;
    }
    buffered.push(input);
    bufferedSamples += input.length;

    const speechMs = (speechSamples / ctx.sampleRate) * 1000;
    const silenceRunMs = (silenceRunSamples / ctx.sampleRate) * 1000;
    const bufferedMs = (bufferedSamples / ctx.sampleRate) * 1000;
    if (speechMs >= minSpeechMs && silenceRunMs >= silenceMs) {
      emit(true);
    } else if (bufferedMs >= maxChunkMs && speechMs > 0) {
      emit(false);
    } else if (!isSpeech && speaking && silenceRunMs >= silenceMs) {
      // Short burst ended without a commit: still a silence transition.
      speaking = false;
      opts.onActivity?.(false, now());
    }
  };

  source.connect(processor);
  processor.connect(ctx.destination);
  if (ctx.state === 'suspended') {
    void ctx.resume().catch(() => undefined);
  }

  return {
    detach(): void {
      if (detached) return;
      detached = true;
      try {
        processor.onaudioprocess = null;
      } catch {
        // Processor already torn down.
      }
      try {
        processor.disconnect();
      } catch {
        // Already disconnected.
      }
      try {
        source.disconnect();
      } catch {
        // Already disconnected.
      }
      // Only a context created here is closed; shared tracks are never
      // stopped — the diary recorder and preview keep using the stream.
      if (ownsContext) {
        try {
          if (ctx.state !== 'closed') void ctx.close().catch(() => undefined);
        } catch {
          // Context already closed by the browser.
        }
      }
      buffered = [];
      bufferedSamples = 0;
      speechSamples = 0;
      silenceRunSamples = 0;
      speaking = false;
    },
  };
}
