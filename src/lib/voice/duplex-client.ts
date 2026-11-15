/**
 * Full-Duplex Conversational Voice Client for Potaeto ("Po").
 *
 * Implements bidirectional continuous streaming over a single WebSocket (/v1/voice/duplex):
 * - Captures mic audio with AEC (acoustic echo cancellation), noise suppression & AGC.
 * - Resamples & frames upstream audio into 16kHz 16-bit mono PCM chunks (20ms-40ms).
 * - Schedules downstream 16kHz PCM audio into an AudioContext jitter buffer player.
 * - Instant Barge-in Purge: Immediately purges all playing and scheduled Web Audio buffers
 *   in <10ms upon receiving `barge_in_halt`.
 * - Manages turn-taking state: 'idle' | 'listening' | 'po_speaking' | 'overlapping' | 'interrupted'.
 */

import { DEFAULT_REMOTE_CORE_URL, resolveCoreBaseUrl } from '@/lib/core/config';

export type DuplexState = 'idle' | 'listening' | 'po_speaking' | 'overlapping' | 'interrupted';

export interface BackchannelEvent {
  text?: string;
  duration?: number;
}

export interface DuplexVoiceClientOptions {
  baseUrl?: string;
  wsUrl?: string;
  authToken?: string;
  voice?: string;
  sampleRate?: number; // target sample rate, default 16000
  chunkSizeSamples?: number; // default 320 samples (20ms at 16kHz)
  aecEnabled?: boolean; // default true
  noiseSuppression?: boolean; // default true
  autoGainControl?: boolean; // default true
  onStateChange?: (state: DuplexState) => void;
  onTranscriptPartial?: (text: string) => void;
  onTranscriptFinal?: (text: string) => void;
  onSpeakingStart?: (text: string, index?: number) => void;
  onSpeakingEnd?: (index?: number) => void;
  onBackchannel?: (event: BackchannelEvent) => void;
  onBargeIn?: (elapsedMs: number) => void;
  onError?: (error: Error | string) => void;
  onAudioLevel?: (level: number) => void;
  // Dependency injection for testing and non-browser runtimes
  customAudioContext?: AudioContext;
  customWebSocketClass?: typeof WebSocket;
  customMediaStream?: MediaStream;
}

/**
 * Resample arbitrary sample rate audio to signed 16-bit mono PCM.
 */
export function resampleAudio(
  input: Float32Array,
  inputSampleRate: number,
  targetSampleRate: number = 24000
): Int16Array {
  if (inputSampleRate === targetSampleRate) {
    const output = new Int16Array(input.length);
    for (let i = 0; i < input.length; i++) {
      const s = Math.max(-1, Math.min(1, input[i]));
      output[i] = Math.round(s < 0 ? s * 0x8000 : s * 0x7fff);
    }
    return output;
  }

  const ratio = inputSampleRate / targetSampleRate;
  const newLength = Math.max(1, Math.round(input.length / ratio));
  const output = new Int16Array(newLength);

  let offsetResult = 0;
  let offsetInput = 0;

  while (offsetResult < output.length) {
    const nextOffsetInput = Math.round((offsetResult + 1) * ratio);
    let accum = 0;
    let count = 0;
    for (let i = offsetInput; i < nextOffsetInput && i < input.length; i++) {
      accum += input[i];
      count++;
    }
    const sample = count > 0 ? accum / count : 0;
    const clamped = Math.max(-1, Math.min(1, sample));
    output[offsetResult] = Math.round(clamped < 0 ? clamped * 0x8000 : clamped * 0x7fff);
    offsetResult++;
    offsetInput = nextOffsetInput;
  }

  return output;
}

/**
 * Resample arbitrary sample rate audio to 16kHz 16-bit signed mono PCM (backwards-compatible alias).
 */
export function downsampleTo16kMono(
  input: Float32Array,
  inputSampleRate: number,
  targetSampleRate: number = 16000
): Int16Array {
  return resampleAudio(input, inputSampleRate, targetSampleRate);
}

/**
 * Resolve the duplex WebSocket endpoint from base URL and device token.
 */
export function resolveDuplexWsUrl(baseUrl?: string, authToken?: string): string {
  let base = baseUrl;
  if (!base) {
    base = resolveCoreBaseUrl();
    if (!base && typeof window !== 'undefined') {
      base = window.location.origin;
    }
  }
  base = base || DEFAULT_REMOTE_CORE_URL;

  let wsUrl = base.replace(/^http:\/\//, 'ws://').replace(/^https:\/\//, 'wss://').replace(/\/+$/, '');
  if (!wsUrl.includes('/v1/voice/duplex')) {
    wsUrl += '/v1/voice/duplex';
  }

  const token = authToken || (typeof window !== 'undefined' ? localStorage.getItem('potaeto_device_token') : null);
  if (token) {
    const separator = wsUrl.includes('?') ? '&' : '?';
    wsUrl += `${separator}token=${encodeURIComponent(token)}`;
  }
  return wsUrl;
}

export class DuplexVoiceClient {
  private options: DuplexVoiceClientOptions;
  private state: DuplexState = 'idle';
  private ws: WebSocket | null = null;
  private inputContext: AudioContext | null = null;
  private playbackContext: AudioContext | null = null;
  private mediaStream: MediaStream | null = null;
  private processorNode: ScriptProcessorNode | null = null;
  private sourceNode: MediaStreamAudioSourceNode | null = null;
  private nextPlayTime: number = 0;
  private activeSources: Set<AudioBufferSourceNode> = new Set();
  private leftoverSamples: Int16Array | null = null;
  private interruptedTimer: ReturnType<typeof setTimeout> | null = null;
  private negotiatedSampleRate: number | null = null;

  constructor(options: DuplexVoiceClientOptions = {}) {
    this.options = {
      sampleRate: 16000,
      chunkSizeSamples: 320, // 20ms at 16kHz
      aecEnabled: true,
      noiseSuppression: true,
      autoGainControl: true,
      ...options,
    };
  }

  getState(): DuplexState {
    return this.state;
  }

  isConnected(): boolean {
    return this.ws !== null && this.ws.readyState === (typeof WebSocket !== 'undefined' ? WebSocket.OPEN : 1);
  }

  isRecording(): boolean {
    return this.mediaStream !== null;
  }

  getActiveSourcesCount(): number {
    return this.activeSources.size;
  }

  getNextPlayTime(): number {
    return this.nextPlayTime;
  }

  getSampleRate(): number {
    return this.negotiatedSampleRate || this.options.sampleRate || 16000;
  }

  setSampleRate(rate: number): void {
    this.negotiatedSampleRate = rate;
  }

  private setState(newState: DuplexState) {
    if (this.state === newState) return;
    this.state = newState;
    this.options.onStateChange?.(newState);
  }

  private getAudioContextConstructor(): typeof AudioContext {
    if (this.options.customAudioContext) {
      return this.options.customAudioContext.constructor as unknown as typeof AudioContext;
    }
    if (typeof window !== 'undefined') {
      const AudioCtx =
        window.AudioContext ||
        (window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext;
      if (AudioCtx) return AudioCtx;
    }
    throw new Error('Web Audio API (AudioContext) is not available in this environment');
  }

  private getPlaybackContext(): AudioContext {
    if (this.options.customAudioContext) {
      return this.options.customAudioContext;
    }
    if (!this.playbackContext || this.playbackContext.state === 'closed') {
      const AudioCtx = this.getAudioContextConstructor();
      this.playbackContext = new AudioCtx();
    }
    if (this.playbackContext.state === 'suspended') {
      this.playbackContext.resume().catch(() => {});
    }
    return this.playbackContext;
  }

  /**
   * Start the duplex session: connects WebSocket and initiates microphone capture.
   */
  async start(): Promise<void> {
    if (this.state !== 'idle') {
      this.stop();
    }

    // 1. Establish WebSocket connection
    await this.connectWebSocket();

    // 2. Acquire microphone with AEC and start audio processing
    try {
      await this.startMicrophone();
      this.setState('listening');
    } catch (err) {
      this.options.onError?.(err instanceof Error ? err : new Error(String(err)));
      this.stop();
      throw err;
    }
  }

  /**
   * Connect the persistent WebSocket to /v1/voice/duplex.
   */
  private connectWebSocket(): Promise<void> {
    return new Promise((resolve, reject) => {
      const wsUrl = this.options.wsUrl || resolveDuplexWsUrl(this.options.baseUrl, this.options.authToken);
      const WS = this.options.customWebSocketClass || (typeof WebSocket !== 'undefined' ? WebSocket : null);

      if (!WS) {
        const err = new Error('WebSocket is not available in this environment');
        this.options.onError?.(err);
        reject(err);
        return;
      }

      try {
        const ws = new WS(wsUrl);
        ws.binaryType = 'arraybuffer';
        this.ws = ws;

        let opened = false;

        ws.onopen = () => {
          opened = true;
          // Send initial config payload
          this.sendConfig({
            voice: this.options.voice || 'en_US-lessac-medium',
            aec_enabled: this.options.aecEnabled !== false,
            sample_rate: this.getSampleRate(),
          });
          resolve();
        };

        ws.onmessage = (event: MessageEvent) => {
          this.handleServerMessage(event.data);
        };

        ws.onerror = (event: Event) => {
          const err = new Error('Duplex WebSocket error');
          this.options.onError?.(err);
          if (!opened) {
            reject(err);
          }
        };

        ws.onclose = () => {
          if (this.state !== 'idle') {
            this.setState('idle');
          }
        };
      } catch (err) {
        this.options.onError?.(err instanceof Error ? err : new Error(String(err)));
        reject(err);
      }
    });
  }

  /**
   * Acquire microphone with AEC3 / noise suppression and hook Web Audio processor.
   */
  private async startMicrophone(): Promise<void> {
    let stream: MediaStream;

    if (this.options.customMediaStream) {
      stream = this.options.customMediaStream;
    } else {
      if (typeof navigator === 'undefined' || !navigator.mediaDevices?.getUserMedia) {
        throw new Error('Microphone access is not supported on this device/browser');
      }

      stream = await navigator.mediaDevices.getUserMedia({
        audio: {
          echoCancellation: this.options.aecEnabled !== false,
          noiseSuppression: this.options.noiseSuppression !== false,
          autoGainControl: this.options.autoGainControl !== false,
        },
      });
    }

    this.mediaStream = stream;

    const ctx = this.options.customAudioContext || this.getPlaybackContext();
    this.inputContext = ctx;

    const source = ctx.createMediaStreamSource(stream);
    this.sourceNode = source;

    // Buffer size 2048 gives low latency (~43ms @ 48kHz or ~128ms @ 16kHz)
    const processor = ctx.createScriptProcessor(2048, 1, 1);
    this.processorNode = processor;

    processor.onaudioprocess = (e: AudioProcessingEvent) => {
      this.handleAudioProcess(e);
    };

    source.connect(processor);
    processor.connect(ctx.destination);
  }

  /**
   * Real-time audio processing: level metering, overlap detection, downsampling & chunking.
   */
  private handleAudioProcess(e: AudioProcessingEvent) {
    if (this.state === 'idle') return;

    const inputData = e.inputBuffer.getChannelData(0);

    // 1. Calculate audio RMS energy level
    let sum = 0;
    for (let i = 0; i < inputData.length; i++) {
      sum += inputData[i] * inputData[i];
    }
    const rms = Math.sqrt(sum / inputData.length);
    const normalizedLevel = Math.min(1, Math.max(0, rms * 5.5));
    this.options.onAudioLevel?.(normalizedLevel);

    // 2. Overlap detection: if user speaks while Po is speaking
    if (this.state === 'po_speaking' && normalizedLevel > 0.22) {
      this.setState('overlapping');
    }

    // 3. Resample to target sample rate (16kHz or 24kHz) 16-bit mono PCM
    const inputSampleRate = e.inputBuffer.sampleRate || (this.inputContext ? this.inputContext.sampleRate : 16000);
    const pcm16 = resampleAudio(inputData, inputSampleRate, this.getSampleRate());

    // 4. Chunk into fixed frames (e.g. 320 samples = 20ms) and dispatch upstream
    this.accumulateAndSendChunks(pcm16);
  }

  /**
   * Slice incoming PCM data into fixed chunk sizes (e.g. 20ms/320 samples) and send over WebSocket.
   */
  private accumulateAndSendChunks(newSamples: Int16Array) {
    const chunkSize = this.options.chunkSizeSamples || 320;
    let combined: Int16Array;

    if (this.leftoverSamples && this.leftoverSamples.length > 0) {
      combined = new Int16Array(this.leftoverSamples.length + newSamples.length);
      combined.set(this.leftoverSamples, 0);
      combined.set(newSamples, this.leftoverSamples.length);
    } else {
      combined = newSamples;
    }

    let offset = 0;
    while (offset + chunkSize <= combined.length) {
      const chunk = combined.subarray(offset, offset + chunkSize);
      this.sendAudioChunk(chunk);
      offset += chunkSize;
    }

    if (offset < combined.length) {
      this.leftoverSamples = combined.slice(offset);
    } else {
      this.leftoverSamples = null;
    }
  }

  /**
   * Send binary 16-bit PCM chunk over WebSocket.
   */
  sendAudioChunk(chunk: Int16Array): void {
    if (this.ws && this.ws.readyState === (typeof WebSocket !== 'undefined' ? WebSocket.OPEN : 1)) {
      this.ws.send(chunk.buffer);
    }
  }

  /**
   * Send JSON control message to server.
   */
  sendConfig(config: Record<string, unknown>): void {
    if (this.ws && this.ws.readyState === (typeof WebSocket !== 'undefined' ? WebSocket.OPEN : 1)) {
      this.ws.send(JSON.stringify({ type: 'config', ...config }));
    }
  }

  /**
   * Enqueue downstream raw 16-bit PCM chunk (16kHz mono) to be played gaplessly.
   */
  enqueuePlaybackChunk(chunk: ArrayBuffer | Uint8Array | Int16Array): void {
    let int16Data: Int16Array;
    if (chunk instanceof Int16Array) {
      int16Data = chunk;
    } else if (chunk instanceof Uint8Array) {
      int16Data = new Int16Array(chunk.buffer, chunk.byteOffset, chunk.byteLength / 2);
    } else if (chunk instanceof ArrayBuffer) {
      int16Data = new Int16Array(chunk);
    } else {
      return;
    }

    if (int16Data.length === 0) return;

    const ctx = this.getPlaybackContext();
    const targetRate = this.getSampleRate();
    const numSamples = int16Data.length;

    // Convert Int16 [-32768, 32767] to Float32 [-1.0, 1.0]
    const audioBuffer = ctx.createBuffer(1, numSamples, targetRate);
    const channelData = audioBuffer.getChannelData(0);
    for (let i = 0; i < numSamples; i++) {
      channelData[i] = int16Data[i] / (int16Data[i] < 0 ? 32768.0 : 32767.0);
    }

    // Schedule gapless playback
    const now = ctx.currentTime;
    const startTime = Math.max(now, this.nextPlayTime);
    const source = ctx.createBufferSource();
    source.buffer = audioBuffer;
    source.connect(ctx.destination);

    source.start(startTime);
    this.nextPlayTime = startTime + audioBuffer.duration;
    this.activeSources.add(source);

    if (this.state !== 'po_speaking' && this.state !== 'overlapping') {
      this.setState('po_speaking');
    }

    source.onended = () => {
      this.activeSources.delete(source);
      if (this.activeSources.size === 0 && this.state === 'po_speaking') {
        this.setState('listening');
      }
    };
  }

  /**
   * **Instant Barge-in Purge (<10ms)**:
   * Immediately stops all active and scheduled AudioBufferSourceNodes, dumps the buffer queue,
   * resets the playback timeline, switches state to 'interrupted', and alerts callbacks.
   */
  purgeAudioBuffer(): number {
    const t0 = typeof performance !== 'undefined' ? performance.now() : Date.now();

    for (const source of this.activeSources) {
      try {
        source.stop();
      } catch {
        // Source may already have ended or been closed
      }
      try {
        source.disconnect();
      } catch {
        // Source disconnect fallback
      }
    }
    this.activeSources.clear();
    this.nextPlayTime = 0;

    this.setState('interrupted');

    const elapsed = (typeof performance !== 'undefined' ? performance.now() : Date.now()) - t0;
    this.options.onBargeIn?.(elapsed);

    // If recording is active, transition back to listening after user interruption
    if (this.interruptedTimer) {
      clearTimeout(this.interruptedTimer);
    }
    this.interruptedTimer = setTimeout(() => {
      if (this.state === 'interrupted' && this.isRecording()) {
        this.setState('listening');
      }
    }, 280);

    return elapsed;
  }

  /**
   * User touch interrupt (manual tap on orb/avatar):
   * Signals server immediately and executes instant local purge.
   */
  interrupt(): void {
    if (this.ws && this.ws.readyState === (typeof WebSocket !== 'undefined' ? WebSocket.OPEN : 1)) {
      this.ws.send(JSON.stringify({ type: 'user_touch_interrupt' }));
    }
    this.purgeAudioBuffer();
  }

  /**
   * Handle incoming WebSocket frames (binary PCM audio or JSON control messages).
   */
  handleServerMessage(data: unknown): void {
    if (data instanceof ArrayBuffer || data instanceof Uint8Array || data instanceof Int16Array) {
      this.enqueuePlaybackChunk(data);
      return;
    }

    if (typeof Blob !== 'undefined' && data instanceof Blob) {
      data.arrayBuffer().then((buf) => {
        this.enqueuePlaybackChunk(buf);
      }).catch((err) => {
        this.options.onError?.(err instanceof Error ? err : new Error(String(err)));
      });
      return;
    }

    if (typeof data === 'string') {
      try {
        const payload = JSON.parse(data) as {
          type?: string;
          text?: string;
          sentence_index?: number;
          duration?: number;
          message?: string;
          sample_rate?: number;
        };

        switch (payload.type) {
          case 'config':
          case 'ready':
            if (typeof payload.sample_rate === 'number' && payload.sample_rate > 0) {
              this.negotiatedSampleRate = payload.sample_rate;
            }
            break;

          case 'transcript_partial':
            if (payload.text !== undefined) {
              this.options.onTranscriptPartial?.(payload.text);
            }
            break;

          case 'transcript_final':
            if (payload.text !== undefined) {
              this.options.onTranscriptFinal?.(payload.text);
            }
            break;

          case 'po_speaking_start':
            this.setState('po_speaking');
            this.options.onSpeakingStart?.(payload.text || '', payload.sentence_index);
            break;

          case 'po_speaking_end':
            this.options.onSpeakingEnd?.(payload.sentence_index);
            if (this.activeSources.size === 0) {
              this.setState('listening');
            }
            break;

          case 'backchannel_detected':
            // Po keeps speaking! Acknowledge user feedback with subtle mascot nod
            this.options.onBackchannel?.({
              text: payload.text,
              duration: payload.duration,
            });
            break;

          case 'barge_in_halt':
            // Instantly dump scheduled Web Audio buffers in <10ms
            this.purgeAudioBuffer();
            break;

          case 'error':
            this.options.onError?.(payload.message || 'Duplex server error');
            break;

          default:
            break;
        }
      } catch (err) {
        this.options.onError?.(err instanceof Error ? err : new Error(`Failed to parse duplex message: ${String(err)}`));
      }
    }
  }

  /**
   * Stop the duplex session, tear down mic stream and close connections.
   */
  stop(): void {
    if (this.interruptedTimer) {
      clearTimeout(this.interruptedTimer);
      this.interruptedTimer = null;
    }

    this.purgeAudioBuffer();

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

    if (this.inputContext && this.inputContext !== this.playbackContext) {
      try {
        if (this.inputContext.state !== 'closed') {
          this.inputContext.close().catch(() => {});
        }
      } catch {}
      this.inputContext = null;
    }

    if (this.ws) {
      try {
        this.ws.close();
      } catch {}
      this.ws = null;
    }

    this.leftoverSamples = null;
    this.setState('idle');
  }
}
