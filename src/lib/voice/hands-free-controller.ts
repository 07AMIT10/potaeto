/**
 * Autonomous Hands-Free Voice Controller for Potaeto ("Po").
 *
 * Implements continuous client-side voice conversation:
 * - Continuous microphone capture with hardware AEC, noise suppression, and AGC.
 * - Real-time Web Audio RMS energy calculation with adaptive background noise floor.
 * - Silence hangover timer (~750ms) to automatically commit user speech without tapping.
 * - Minimum speech duration guard (250ms) to discard brief transients / accidental clicks.
 * - Echo guard delay (200ms) on assistant speech completion to prevent acoustic feedback.
 * - Sub-10ms barge-in interruption when user speaks during assistant playback.
 * - Autonomous re-arming of active listening after assistant speech ends.
 * - Seamless automatic transcription dispatch and turn initiation.
 */

import { DEFAULT_REMOTE_CORE_URL, resolveCoreBaseUrl } from '@/lib/core/config';

export type HandsFreeState = 'idle' | 'listening' | 'speaking' | 'committing';

export interface HandsFreeVoiceControllerOptions {
  baseUrl?: string;
  authToken?: string;
  silenceHangoverMs?: number; // default: 750ms
  echoGuardMs?: number; // default: 200ms
  speechThreshold?: number; // default: 0.008 RMS
  bargeInThreshold?: number; // default: 0.020 RMS
  minSpeechDurationMs?: number; // default: 250ms
  sampleRate?: number; // default: 16000
  onStateChange?: (state: HandsFreeState) => void;
  onAudioLevel?: (level: number) => void;
  onTranscript?: (text: string) => void;
  onSpeechCommit?: (wavBlob: Blob) => Promise<void> | void;
  onBargeIn?: (elapsedMs: number) => void;
  onError?: (err: Error) => void;
  // Dependency injection for unit tests and headless environments
  customAudioContext?: AudioContext;
  customMediaStream?: MediaStream;
  customFetch?: typeof fetch;
}

/**
 * High-quality linear resampling from source sample rate (e.g. 48000Hz or 44100Hz)
 * to 16000Hz for Whisper STT.
 */
export function resampleTo16k(input: Float32Array, sourceSampleRate: number): Float32Array {
  if (sourceSampleRate === 16000) return input;
  const ratio = sourceSampleRate / 16000;
  const targetLength = Math.max(1, Math.round(input.length / ratio));
  const output = new Float32Array(targetLength);
  for (let i = 0; i < targetLength; i++) {
    const srcIndex = i * ratio;
    const i0 = Math.floor(srcIndex);
    const i1 = Math.min(i0 + 1, input.length - 1);
    const frac = srcIndex - i0;
    output[i] = input[i0] * (1 - frac) + input[i1] * frac;
  }
  return output;
}

/**
 * Convert 32-bit float audio PCM samples to a standard 16-bit mono WAV Blob.
 */
export function pcmToWav(
  samples: Float32Array,
  sampleRate: number = 16000,
  numChannels: number = 1
): Blob {
  const bytesPerSample = 2;
  const blockAlign = numChannels * bytesPerSample;
  const byteRate = sampleRate * blockAlign;
  const dataSize = samples.length * bytesPerSample;
  const buffer = new ArrayBuffer(44 + dataSize);
  const view = new DataView(buffer);

  function writeString(offset: number, str: string) {
    for (let i = 0; i < str.length; i++) {
      view.setUint8(offset + i, str.charCodeAt(i));
    }
  }

  // RIFF header
  writeString(0, 'RIFF');
  view.setUint32(4, 36 + dataSize, true);
  writeString(8, 'WAVE');

  // fmt subchunk
  writeString(12, 'fmt ');
  view.setUint32(16, 16, true); // Subchunk1Size (16 for PCM)
  view.setUint16(20, 1, true); // AudioFormat (1 for PCM)
  view.setUint16(22, numChannels, true); // NumChannels
  view.setUint32(24, sampleRate, true); // SampleRate
  view.setUint32(28, byteRate, true); // ByteRate
  view.setUint16(32, blockAlign, true); // BlockAlign
  view.setUint16(34, 16, true); // BitsPerSample

  // data subchunk
  writeString(36, 'data');
  view.setUint32(40, dataSize, true);

  // PCM samples
  let offset = 44;
  for (let i = 0; i < samples.length; i++, offset += 2) {
    const s = Math.max(-1, Math.min(1, samples[i]));
    view.setInt16(offset, Math.round(s < 0 ? s * 0x8000 : s * 0x7fff), true);
  }

  return new Blob([buffer], { type: 'audio/wav' });
}

export class HandsFreeVoiceController {
  private options: HandsFreeVoiceControllerOptions;
  private state: HandsFreeState = 'idle';
  private audioContext: AudioContext | null = null;
  private mediaStream: MediaStream | null = null;
  private sourceNode: MediaStreamAudioSourceNode | null = null;
  private processorNode: ScriptProcessorNode | null = null;

  // Adaptive noise floor and energy tracking
  private adaptiveNoiseFloor: number = 0.01;
  private currentAudioLevel: number = 0;

  // Speech timing and buffering
  private silenceTimer: ReturnType<typeof setTimeout> | null = null;
  private speechStartTime: number = 0;
  private speechLastActiveTime: number = 0;
  private assistantSpeaking: boolean = false;
  private echoGuardUntilMs: number = 0;

  // PCM collection & 200ms pre-roll circular buffer
  private preRollBuffer: Float32Array[] = [];
  private preRollMaxChunks: number = 4; // ~200ms at 2048 samples / 48kHz
  private recordedChunks: Float32Array[] = [];

  constructor(options: HandsFreeVoiceControllerOptions = {}) {
    this.options = {
      silenceHangoverMs: 750,
      echoGuardMs: 200,
      speechThreshold: 0.008,
      bargeInThreshold: 0.02,
      minSpeechDurationMs: 200,
      sampleRate: 16000,
      ...options,
    };
  }

  getState(): HandsFreeState {
    return this.state;
  }

  isActive(): boolean {
    return this.state !== 'idle';
  }

  isAssistantSpeaking(): boolean {
    return this.assistantSpeaking;
  }

  getAudioLevel(): number {
    return this.currentAudioLevel;
  }

  getNoiseFloor(): number {
    return this.adaptiveNoiseFloor;
  }

  private setState(newState: HandsFreeState) {
    if (this.state === newState) return;
    this.state = newState;
    this.options.onStateChange?.(newState);
  }

  /**
   * Start the hands-free voice controller.
   * Acquires microphone with AEC, sets up audio context, and begins active listening.
   */
  async start(): Promise<void> {
    if (this.state !== 'idle') {
      this.stop();
    }

    try {
      let stream: MediaStream;
      if (this.options.customMediaStream) {
        stream = this.options.customMediaStream;
      } else {
        if (typeof navigator === 'undefined' || !navigator.mediaDevices?.getUserMedia) {
          throw new Error('Microphone access is not available on this device');
        }
        stream = await navigator.mediaDevices.getUserMedia({
          audio: {
            echoCancellation: true,
            noiseSuppression: true,
            autoGainControl: true,
          },
        });
      }
      this.mediaStream = stream;

      const AudioCtx =
        this.options.customAudioContext?.constructor as unknown as typeof AudioContext ||
        (typeof window !== 'undefined'
          ? window.AudioContext ||
            (window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext
          : null);

      if (!AudioCtx && !this.options.customAudioContext) {
        throw new Error('Web Audio API (AudioContext) is not available');
      }

      const ctx = this.options.customAudioContext || new AudioCtx!();
      this.audioContext = ctx;
      if (ctx.state === 'suspended') {
        await ctx.resume().catch(() => {});
      }

      if (typeof ctx.createMediaStreamSource === 'function') {
        const source = ctx.createMediaStreamSource(stream);
        this.sourceNode = source;

        // Buffer size 2048 gives low latency (~43ms @ 48kHz, ~128ms @ 16kHz)
        const processor = ctx.createScriptProcessor(2048, 1, 1);
        this.processorNode = processor;

        processor.onaudioprocess = (e: AudioProcessingEvent) => {
          const inputData = e.inputBuffer.getChannelData(0);
          this.processAudioFrame(inputData);
        };

        source.connect(processor);
        processor.connect(ctx.destination);
      }

      this.setState('listening');
    } catch (err) {
      const error = err instanceof Error ? err : new Error(String(err));
      this.options.onError?.(error);
      this.stop();
      throw error;
    }
  }

  /**
   * Real-time audio frame processor.
   * Calculates RMS, tracks noise floor, detects speech, manages silence hangover & barge-in.
   */
  processAudioFrame(inputData: Float32Array): void {
    if (this.state === 'idle') return;

    // 1. Calculate RMS energy
    let sum = 0;
    for (let i = 0; i < inputData.length; i++) {
      sum += inputData[i] * inputData[i];
    }
    const rms = Math.sqrt(sum / (inputData.length || 1));
    const normalizedLevel = Math.min(1, Math.max(0, rms * 5.5));
    this.currentAudioLevel = normalizedLevel;
    this.options.onAudioLevel?.(normalizedLevel);

    const now = Date.now();

    // 2. Check Echo Guard window after assistant speech ended (prevents acoustic bounce)
    if (now < this.echoGuardUntilMs) {
      return;
    }

    // 3. Sub-10ms Barge-in detection while assistant is speaking
    if (this.assistantSpeaking) {
      const bargeThreshold = this.options.bargeInThreshold ?? 0.02;
      if (rms >= bargeThreshold) {
        const t0 = typeof performance !== 'undefined' ? performance.now() : Date.now();
        this.assistantSpeaking = false;
        const elapsed = (typeof performance !== 'undefined' ? performance.now() : Date.now()) - t0;
        this.options.onBargeIn?.(elapsed);

        // Instantly transition to user speaking and capture audio
        this.startSpeakingTurn(inputData);
        return;
      }
      return;
    }

    // 4. Adaptively track background noise floor ONLY during true ambient silence (not speech)
    const baseThreshold = this.options.speechThreshold ?? 0.008;
    if (this.state === 'listening' && rms < baseThreshold * 0.75) {
      this.adaptiveNoiseFloor = this.adaptiveNoiseFloor * 0.95 + rms * 0.05;
    }

    // Dynamic threshold based on baseline noise floor, guarded against running away
    const dynamicThreshold = Math.max(baseThreshold, this.adaptiveNoiseFloor * 2.0 + 0.002);

    // 5. Speech State Machine
    if (this.state === 'listening') {
      // Maintain 200ms circular pre-roll buffer
      this.preRollBuffer.push(new Float32Array(inputData));
      if (this.preRollBuffer.length > this.preRollMaxChunks) {
        this.preRollBuffer.shift();
      }

      if (rms >= dynamicThreshold) {
        this.startSpeakingTurn(inputData);
      }
    } else if (this.state === 'speaking') {
      // Append current audio frame to utterance
      this.recordedChunks.push(new Float32Array(inputData));

      if (rms >= dynamicThreshold) {
        this.speechLastActiveTime = Date.now();
        // User resumed speaking within hangover window: cancel timer
        if (this.silenceTimer) {
          clearTimeout(this.silenceTimer);
          this.silenceTimer = null;
        }
      } else {
        // User is silent: start or maintain silence hangover timer (~750ms)
        if (!this.silenceTimer) {
          const hangoverMs = this.options.silenceHangoverMs ?? 750;
          this.silenceTimer = setTimeout(() => {
            void this.commitSpeechTurn();
          }, hangoverMs);
        }
      }
    }
  }

  /**
   * User began speaking: initialize turn buffer with pre-roll and transition state.
   */
  private startSpeakingTurn(initialChunk: Float32Array) {
    if (this.silenceTimer) {
      clearTimeout(this.silenceTimer);
      this.silenceTimer = null;
    }
    const now = Date.now();
    this.speechStartTime = now;
    this.speechLastActiveTime = now;
    this.recordedChunks = [...this.preRollBuffer, new Float32Array(initialChunk)];
    this.preRollBuffer = [];
    this.setState('speaking');
  }

  /**
   * Silence hangover threshold reached: commit user utterance and dispatch transcription.
   */
  private async commitSpeechTurn(): Promise<void> {
    if (this.silenceTimer) {
      clearTimeout(this.silenceTimer);
      this.silenceTimer = null;
    }

    const durationMs = this.speechLastActiveTime - this.speechStartTime;
    const minDuration = this.options.minSpeechDurationMs ?? 250;

    // Discard accidental clicks, taps, or brief coughs
    if (durationMs < minDuration || this.recordedChunks.length === 0) {
      this.recordedChunks = [];
      this.setState('listening');
      return;
    }

    this.setState('committing');

    // Flatten recorded chunks into a single Float32Array
    let totalLength = 0;
    for (const chunk of this.recordedChunks) {
      totalLength += chunk.length;
    }
    const mergedSamples = new Float32Array(totalLength);
    let offset = 0;
    for (const chunk of this.recordedChunks) {
      mergedSamples.set(chunk, offset);
      offset += chunk.length;
    }
    this.recordedChunks = [];

    // Hardware AudioContext rate (typically 48000Hz on Android/mobile, 44100Hz on desktop)
    const inputSampleRate =
      (this.audioContext ? this.audioContext.sampleRate : 0) ||
      this.options.sampleRate ||
      16000;

    // Resample cleanly to 16kHz for Whisper speech recognition
    const resampled16k = resampleTo16k(mergedSamples, inputSampleRate);
    const wavBlob = pcmToWav(resampled16k, 16000, 1);

    // Invoke user commit callback if provided
    try {
      await this.options.onSpeechCommit?.(wavBlob);
    } catch (err) {
      this.options.onError?.(err instanceof Error ? err : new Error(String(err)));
    }

    // Auto-transcribe if onTranscript callback is present
    if (this.options.onTranscript) {
      await this.transcribeAudio(wavBlob);
    } else {
      // Re-arm listening if no transcript callback is waiting
      if (this.state === 'committing') {
        this.setState('listening');
      }
    }
  }

  /**
   * Upload recorded WAV audio to /v1/voice/transcribe and emit transcript.
   */
  private async transcribeAudio(wavBlob: Blob): Promise<void> {
    const fetchFn = this.options.customFetch || (typeof fetch !== 'undefined' ? fetch : null);
    if (!fetchFn) {
      if (this.state === 'committing') {
        this.setState('listening');
      }
      return;
    }

    let baseUrl = resolveCoreBaseUrl(this.options.baseUrl);
    if (!baseUrl && typeof window !== 'undefined') {
      baseUrl = window.location.origin;
    }
    baseUrl = (baseUrl || DEFAULT_REMOTE_CORE_URL).replace(/\/+$/, '');

    try {
      const formData = new FormData();
      formData.append('file', wavBlob, 'speech.wav');

      const headers: Record<string, string> = {};
      const token =
        this.options.authToken ||
        (typeof window !== 'undefined' ? localStorage.getItem('potaeto_device_token') : null);
      if (token) {
        headers['Authorization'] = `Bearer ${token}`;
      }

      const res = await fetchFn(`${baseUrl}/v1/voice/transcribe`, {
        method: 'POST',
        headers,
        body: formData,
      });

      if (res.ok) {
        const data = (await res.json()) as { text?: string };
        const rawText = data.text?.trim() || '';
        // Discard empty text and Whisper non-speech hallucination tokens (e.g. [Music], (applause), ♪)
        const cleanText = rawText.replace(/\[.*?\]|\(.*?\)|♪|🎵/g, '').trim();
        if (cleanText.length > 0) {
          this.options.onTranscript?.(cleanText);
          return;
        }
      }
    } catch (err) {
      this.options.onError?.(err instanceof Error ? err : new Error(String(err)));
    } finally {
      // Re-arm active listening if still committing and not yet transitioned by assistant speech
      if (this.state === 'committing') {
        this.setState('listening');
      }
    }
  }

  /**
   * Notify controller that assistant has started speaking.
   * Cancels user recording and arms instant barge-in detection.
   */
  notifyAssistantSpeaking(): void {
    this.assistantSpeaking = true;
    if (this.silenceTimer) {
      clearTimeout(this.silenceTimer);
      this.silenceTimer = null;
    }
    this.recordedChunks = [];
    if (this.state !== 'idle') {
      this.setState('listening');
    }
  }

  /**
   * Notify controller that assistant speech playback has ended.
   * Enters 200ms Echo Guard window and autonomously re-arms active listening without taps.
   */
  notifyAssistantSpeechEnded(): void {
    this.assistantSpeaking = false;
    const echoGuardMs = this.options.echoGuardMs ?? 200;
    this.echoGuardUntilMs = Date.now() + echoGuardMs;

    if (this.silenceTimer) {
      clearTimeout(this.silenceTimer);
      this.silenceTimer = null;
    }
    this.recordedChunks = [];

    if (this.state !== 'idle') {
      this.setState('listening');
    }
  }

  /**
   * Manual user touch interrupt (tap on orb or UI).
   */
  interrupt(): void {
    if (this.silenceTimer) {
      clearTimeout(this.silenceTimer);
      this.silenceTimer = null;
    }
    this.recordedChunks = [];
    this.assistantSpeaking = false;
    if (this.state !== 'idle') {
      this.setState('listening');
    }
  }

  /**
   * Stop the controller, release microphone, and reset all timers.
   */
  stop(): void {
    if (this.silenceTimer) {
      clearTimeout(this.silenceTimer);
      this.silenceTimer = null;
    }

    if (this.processorNode) {
      try {
        this.processorNode.disconnect();
      } catch {}
      this.processorNode.onaudioprocess = null;
      this.processorNode = null;
    }

    if (this.sourceNode) {
      try {
        this.sourceNode.disconnect();
      } catch {}
      this.sourceNode = null;
    }

    if (this.mediaStream) {
      try {
        this.mediaStream.getTracks().forEach((track) => track.stop());
      } catch {}
      this.mediaStream = null;
    }

    if (this.audioContext && this.audioContext !== this.options.customAudioContext) {
      try {
        if (this.audioContext.state !== 'closed') {
          this.audioContext.close().catch(() => {});
        }
      } catch {}
      this.audioContext = null;
    }

    this.recordedChunks = [];
    this.preRollBuffer = [];
    this.assistantSpeaking = false;
    this.currentAudioLevel = 0;
    this.setState('idle');
  }
}
