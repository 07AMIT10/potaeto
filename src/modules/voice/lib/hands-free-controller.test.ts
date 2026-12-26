import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import {
  HandsFreeVoiceController,
  pcmToWav,
  resampleTo16k,
  type HandsFreeState,
} from './hands-free-controller';
import { VOICE_AUTH_REQUIRED_MESSAGE } from './auth';

// Mock AudioContext for HandsFree tests
class MockAudioContext {
  currentTime = 0;
  sampleRate = 16000;
  state: 'running' | 'suspended' | 'closed' = 'running';

  createMediaStreamSource() {
    return {
      connect: vi.fn(),
      disconnect: vi.fn(),
    };
  }

  createScriptProcessor() {
    return {
      connect: vi.fn(),
      disconnect: vi.fn(),
      onaudioprocess: null,
    };
  }

  async resume() {
    this.state = 'running';
  }

  async close() {
    this.state = 'closed';
  }

  destination = {};
}

describe('HandsFreeVoiceController', () => {
  let mockAudioCtx: MockAudioContext;
  let mockStream: MediaStream;
  let stopTrackFn: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    vi.useFakeTimers();
    mockAudioCtx = new MockAudioContext();
    stopTrackFn = vi.fn();
    mockStream = {
      getTracks: vi.fn().mockReturnValue([{ stop: stopTrackFn }]),
    } as unknown as MediaStream;

    vi.stubGlobal('AudioContext', MockAudioContext);
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  describe('pcmToWav & resampleTo16k', () => {
    it('resamples 48kHz audio to 16kHz with accurate ratio and length', () => {
      const samples48k = new Float32Array(48000); // 1 second at 48kHz
      for (let i = 0; i < samples48k.length; i++) {
        samples48k[i] = Math.sin((2 * Math.PI * 440 * i) / 48000); // 440 Hz tone
      }

      const resampled = resampleTo16k(samples48k, 48000);
      expect(resampled.length).toBe(16000); // 1 second at 16kHz
    });

    it('returns original buffer unchanged if source is already 16kHz', () => {
      const samples16k = new Float32Array([0.1, 0.2, 0.3]);
      expect(resampleTo16k(samples16k, 16000)).toBe(samples16k);
    });

    it('creates valid 16-bit PCM WAV blob with accurate RIFF header and sample rate', async () => {
      const samples = new Float32Array([0.0, 0.5, -0.5, 1.0, -1.0]);
      const blob = pcmToWav(samples, 24000, 1);

      expect(blob.type).toBe('audio/wav');
      // 44 header bytes + 5 samples * 2 bytes = 54 bytes
      expect(blob.size).toBe(54);

      const arrayBuffer = await blob.arrayBuffer();
      const view = new DataView(arrayBuffer);

      // Check RIFF and WAVE signatures
      const riff = String.fromCharCode(view.getUint8(0), view.getUint8(1), view.getUint8(2), view.getUint8(3));
      const wave = String.fromCharCode(view.getUint8(8), view.getUint8(9), view.getUint8(10), view.getUint8(11));
      expect(riff).toBe('RIFF');
      expect(wave).toBe('WAVE');

      // Check format (1 = PCM), channels (1), and sample rate (24000)
      expect(view.getUint16(20, true)).toBe(1);
      expect(view.getUint16(22, true)).toBe(1);
      expect(view.getUint32(24, true)).toBe(24000);
      expect(view.getUint16(34, true)).toBe(16); // 16-bit

      // Check data subchunk length
      expect(view.getUint32(40, true)).toBe(10);

      // Check first two samples (0.0 -> 0, 0.5 -> 16383.5)
      expect(view.getInt16(44, true)).toBe(0);
      expect(view.getInt16(46, true)).toBe(Math.round(0.5 * 32767));
    });
  });

  describe('Lifecycle & Initialization', () => {
    it('initializes in idle state and transitions to listening on start()', async () => {
      const states: HandsFreeState[] = [];
      const controller = new HandsFreeVoiceController({
        customAudioContext: mockAudioCtx as unknown as AudioContext,
        customMediaStream: mockStream,
        onStateChange: (state) => states.push(state),
      });

      expect(controller.getState()).toBe('idle');
      expect(controller.isActive()).toBe(false);

      await controller.start();

      expect(controller.getState()).toBe('listening');
      expect(controller.isActive()).toBe(true);
      expect(states).toEqual(['listening']);

      controller.stop();
      expect(controller.getState()).toBe('idle');
      expect(controller.isActive()).toBe(false);
      expect(stopTrackFn).toHaveBeenCalled();
    });

    it('requests microphone with hardware AEC, noise suppression, and AGC', async () => {
      const getUserMediaMock = vi.fn().mockResolvedValue(mockStream);
      Object.assign(navigator, {
        mediaDevices: {
          getUserMedia: getUserMediaMock,
        },
      });

      const controller = new HandsFreeVoiceController({
        customAudioContext: mockAudioCtx as unknown as AudioContext,
      });

      await controller.start();

      expect(getUserMediaMock).toHaveBeenCalledWith({
        audio: {
          echoCancellation: true,
          noiseSuppression: true,
          autoGainControl: true,
        },
      });

      controller.stop();
    });
  });

  describe('Real-Time Voice Activity & Silence Hangover (~750ms)', () => {
    it('detects user speech and commits after 750ms silence hangover without tapping', async () => {
      const states: HandsFreeState[] = [];
      const levels: number[] = [];
      let committedBlob: Blob | null = null;

      const controller = new HandsFreeVoiceController({
        customAudioContext: mockAudioCtx as unknown as AudioContext,
        customMediaStream: mockStream,
        silenceHangoverMs: 750,
        minSpeechDurationMs: 200,
        speechThreshold: 0.02,
        onStateChange: (state) => states.push(state),
        onAudioLevel: (level) => levels.push(level),
        onSpeechCommit: (blob) => {
          committedBlob = blob;
        },
      });

      await controller.start();
      expect(controller.getState()).toBe('listening');

      // 1. Silent ambient frame
      const silentChunk = new Float32Array(512).fill(0.002);
      controller.processAudioFrame(silentChunk);
      expect(controller.getState()).toBe('listening');

      // 2. User starts speaking (RMS ~ 0.15)
      const speechChunk = new Float32Array(512).fill(0.15);
      controller.processAudioFrame(speechChunk);
      expect(controller.getState()).toBe('speaking');

      // Simulate 300ms of sustained speech
      vi.advanceTimersByTime(300);
      controller.processAudioFrame(speechChunk);
      expect(controller.getState()).toBe('speaking');

      // 3. User stops speaking (silence chunk)
      controller.processAudioFrame(silentChunk);
      expect(controller.getState()).toBe('speaking');

      // Advance 400ms: within hangover window, still speaking
      vi.advanceTimersByTime(400);
      expect(controller.getState()).toBe('speaking');
      expect(committedBlob).toBeNull();

      // Advance remaining 350ms (total 750ms silence hangover elapsed)
      vi.advanceTimersByTime(350);

      // Now auto-committed!
      expect(controller.getState()).toBe('committing');
      expect(committedBlob).not.toBeNull();
      expect((committedBlob as unknown as Blob).type).toBe('audio/wav');

      controller.stop();
    });

    it('resets silence timer if user resumes speaking before 750ms expires', async () => {
      let committedBlob: Blob | null = null;
      const controller = new HandsFreeVoiceController({
        customAudioContext: mockAudioCtx as unknown as AudioContext,
        customMediaStream: mockStream,
        silenceHangoverMs: 750,
        minSpeechDurationMs: 150,
        speechThreshold: 0.02,
        onSpeechCommit: (blob) => {
          committedBlob = blob;
        },
      });

      await controller.start();

      const speechChunk = new Float32Array(512).fill(0.12);
      const silentChunk = new Float32Array(512).fill(0.002);

      controller.processAudioFrame(speechChunk);
      expect(controller.getState()).toBe('speaking');

      // Pause for 500ms
      controller.processAudioFrame(silentChunk);
      vi.advanceTimersByTime(500);
      expect(controller.getState()).toBe('speaking');
      expect(committedBlob).toBeNull();

      // User speaks again! (resets hangover timer)
      controller.processAudioFrame(speechChunk);
      vi.advanceTimersByTime(400); // 500 + 400 = 900ms from initial pause, but timer was reset!
      expect(controller.getState()).toBe('speaking');
      expect(committedBlob).toBeNull();

      // User pauses again, wait full 750ms
      controller.processAudioFrame(silentChunk);
      vi.advanceTimersByTime(750);

      expect(controller.getState()).toBe('committing');
      expect(committedBlob).not.toBeNull();

      controller.stop();
    });

    it('discards transient micro-spikes (<250ms) and returns to listening', async () => {
      let committed = false;
      const controller = new HandsFreeVoiceController({
        customAudioContext: mockAudioCtx as unknown as AudioContext,
        customMediaStream: mockStream,
        silenceHangoverMs: 750,
        minSpeechDurationMs: 250,
        speechThreshold: 0.02,
        onSpeechCommit: () => {
          committed = true;
        },
      });

      await controller.start();

      // Brief 50ms spike (e.g. desk tap)
      controller.processAudioFrame(new Float32Array(512).fill(0.15));
      expect(controller.getState()).toBe('speaking');

      vi.advanceTimersByTime(50);
      controller.processAudioFrame(new Float32Array(512).fill(0.001));

      // Wait 750ms silence hangover
      vi.advanceTimersByTime(750);

      // Duration was only 50ms (< 250ms min duration): discarded!
      expect(committed).toBe(false);
      expect(controller.getState()).toBe('listening');

      controller.stop();
    });
  });

  describe('Sustained Barge-in Interruption', () => {
    it('ignores a single transient frame while the assistant speaks', async () => {
      let bargeInCalls = 0;
      const controller = new HandsFreeVoiceController({
        customAudioContext: mockAudioCtx as unknown as AudioContext,
        customMediaStream: mockStream,
        bargeInThreshold: 0.04,
        bargeInHoldMs: 300,
        onBargeIn: () => {
          bargeInCalls++;
        },
      });

      await controller.start();
      controller.notifyAssistantSpeaking();

      // A click, notification chime, or speaker pop only lasts one frame
      // (512 samples @ 16kHz = 32ms). It must not interrupt the reply.
      controller.processAudioFrame(new Float32Array(512).fill(0.18));
      controller.processAudioFrame(new Float32Array(512).fill(0.001));

      expect(bargeInCalls).toBe(0);
      expect(controller.isAssistantSpeaking()).toBe(true);
      expect(controller.getState()).toBe('listening');

      controller.stop();
    });

    it('triggers barge-in only after sustained speech (>=300ms)', async () => {
      let bargeInElapsed = -1;
      const controller = new HandsFreeVoiceController({
        customAudioContext: mockAudioCtx as unknown as AudioContext,
        customMediaStream: mockStream,
        bargeInThreshold: 0.04,
        bargeInHoldMs: 300,
        onBargeIn: (elapsed) => {
          bargeInElapsed = elapsed;
        },
      });

      await controller.start();
      controller.notifyAssistantSpeaking();

      // 10 frames x 32ms = 320ms of real speech.
      const userLoudChunk = new Float32Array(512).fill(0.18);
      for (let i = 0; i < 9; i++) {
        controller.processAudioFrame(userLoudChunk);
        expect(controller.isAssistantSpeaking()).toBe(true);
      }
      controller.processAudioFrame(userLoudChunk);

      // Confirmed speech interrupts and transitions to the user's turn.
      expect(controller.isAssistantSpeaking()).toBe(false);
      expect(controller.getState()).toBe('speaking');
      expect(bargeInElapsed).toBeGreaterThanOrEqual(300);

      controller.stop();
    });

    it('resets the hold window when the signal drops below the threshold', async () => {
      let bargeInCalls = 0;
      const controller = new HandsFreeVoiceController({
        customAudioContext: mockAudioCtx as unknown as AudioContext,
        customMediaStream: mockStream,
        bargeInThreshold: 0.04,
        bargeInHoldMs: 300,
        onBargeIn: () => {
          bargeInCalls++;
        },
      });

      await controller.start();
      controller.notifyAssistantSpeaking();

      const loud = new Float32Array(512).fill(0.18);
      const quiet = new Float32Array(512).fill(0.001);
      for (let i = 0; i < 8; i++) controller.processAudioFrame(loud);
      controller.processAudioFrame(quiet);
      for (let i = 0; i < 8; i++) controller.processAudioFrame(loud);

      // Two 256ms bursts separated by silence never add up to one 300ms turn.
      expect(bargeInCalls).toBe(0);
      expect(controller.isAssistantSpeaking()).toBe(true);

      controller.stop();
    });

    it('commits short barge-in speech after silence instead of discarding it', async () => {
      const onSpeechCommit = vi.fn();
      const controller = new HandsFreeVoiceController({
        customAudioContext: mockAudioCtx as unknown as AudioContext,
        customMediaStream: mockStream,
        bargeInThreshold: 0.04,
        bargeInHoldMs: 300,
        silenceHangoverMs: 750,
        minSpeechDurationMs: 250,
        onSpeechCommit,
      });

      await controller.start();
      controller.notifyAssistantSpeaking();

      // 10 frames x 32ms @ 16kHz = 320ms of sustained barge-in speech ("stop").
      const userLoudChunk = new Float32Array(512).fill(0.18);
      for (let i = 0; i < 10; i++) {
        controller.processAudioFrame(userLoudChunk);
      }
      expect(controller.getState()).toBe('speaking');

      // User goes silent right after the short command.
      controller.processAudioFrame(new Float32Array(512).fill(0.001));
      vi.advanceTimersByTime(750);

      expect(onSpeechCommit).toHaveBeenCalledTimes(1);
      const committedBlob = onSpeechCommit.mock.calls[0][0] as Blob;
      expect(committedBlob).toBeInstanceOf(Blob);
      expect(committedBlob.type).toBe('audio/wav');
      expect(controller.getState()).toBe('committing');

      controller.stop();
    });
  });

  describe('Echo Guard Delay & Autonomous Re-arming', () => {
    it('ignores mic input during 200ms echo guard and autonomously re-arms active listening', async () => {
      const states: HandsFreeState[] = [];
      const controller = new HandsFreeVoiceController({
        customAudioContext: mockAudioCtx as unknown as AudioContext,
        customMediaStream: mockStream,
        echoGuardMs: 200,
        speechThreshold: 0.02,
        onStateChange: (state) => states.push(state),
      });

      await controller.start();
      controller.notifyAssistantSpeaking();

      // Assistant finishes speaking: autonomous re-arming without user tap!
      controller.notifyAssistantSpeechEnded();
      expect(controller.getState()).toBe('listening');
      expect(controller.isAssistantSpeaking()).toBe(false);

      // Immediate sound (e.g. speaker reverb at t = +50ms)
      vi.advanceTimersByTime(50);
      controller.processAudioFrame(new Float32Array(512).fill(0.15));
      // Protected by Echo Guard: ignored!
      expect(controller.getState()).toBe('listening');

      // After 200ms Echo Guard expires (advance +160ms = total 210ms)
      vi.advanceTimersByTime(160);
      controller.processAudioFrame(new Float32Array(512).fill(0.15));
      // Now user speech is detected normally!
      expect(controller.getState()).toBe('speaking');

      controller.stop();
    });
  });

  describe('Transcription Dispatch', () => {
    it('uploads committed WAV to /v1/voice/transcribe and calls onTranscript', async () => {
      let transcriptEmitted = '';
      const customFetch = vi.fn().mockResolvedValue({
        ok: true,
        json: async () => ({ text: 'Hello Potaeto, what is the weather today?' }),
      });

      const controller = new HandsFreeVoiceController({
        customAudioContext: mockAudioCtx as unknown as AudioContext,
        customMediaStream: mockStream,
        customFetch: customFetch as unknown as typeof fetch,
        baseUrl: 'http://127.0.0.1:8010',
        silenceHangoverMs: 750,
        minSpeechDurationMs: 200,
        speechThreshold: 0.02,
        onTranscript: (text) => {
          transcriptEmitted = text;
        },
      });

      await controller.start();

      const speechChunk = new Float32Array(512).fill(0.15);
      const silentChunk = new Float32Array(512).fill(0.001);

      controller.processAudioFrame(speechChunk);
      vi.advanceTimersByTime(300);
      controller.processAudioFrame(speechChunk); // sustained speech at 300ms

      // Silence begins
      controller.processAudioFrame(silentChunk);
      vi.advanceTimersByTime(750);

      // Allow microtask resolution for fetch
      await vi.runAllTimersAsync();

      expect(customFetch).toHaveBeenCalledTimes(1);
      expect(customFetch.mock.calls[0][0]).toBe('http://127.0.0.1:8010/v1/voice/transcribe');
      expect(transcriptEmitted).toBe('Hello Potaeto, what is the weather today?');

      controller.stop();
    });

    it('discards Whisper hallucination tokens e.g. [Music] and re-arms listening without calling onTranscript', async () => {
      let transcriptEmitted = '';
      const customFetch = vi.fn().mockResolvedValue({
        ok: true,
        json: async () => ({ text: '[Music]' }),
      });

      const controller = new HandsFreeVoiceController({
        customAudioContext: mockAudioCtx as unknown as AudioContext,
        customMediaStream: mockStream,
        customFetch: customFetch as unknown as typeof fetch,
        baseUrl: 'http://127.0.0.1:8010',
        silenceHangoverMs: 750,
        minSpeechDurationMs: 200,
        speechThreshold: 0.02,
        onTranscript: (text) => {
          transcriptEmitted = text;
        },
      });

      await controller.start();

      const speechChunk = new Float32Array(512).fill(0.15);
      const silentChunk = new Float32Array(512).fill(0.001);

      controller.processAudioFrame(speechChunk);
      vi.advanceTimersByTime(300);
      controller.processAudioFrame(speechChunk);

      controller.processAudioFrame(silentChunk);
      vi.advanceTimersByTime(750);

      await vi.runAllTimersAsync();

      expect(customFetch).toHaveBeenCalledTimes(1);
      // Hallucination token [Music] was rejected, onTranscript was NOT called
      expect(transcriptEmitted).toBe('');
      // Autonomously returned to listening
      expect(controller.getState()).toBe('listening');

      controller.stop();
    });

    it('sends bearer and credentials on transcribe', async () => {
      const customFetch = vi.fn().mockResolvedValue({
        ok: true,
        status: 200,
        json: async () => ({ text: 'hello' }),
      });

      const controller = new HandsFreeVoiceController({
        baseUrl: 'http://127.0.0.1:8010',
        authToken: 'device-token',
        customFetch: customFetch as unknown as typeof fetch,
      });

      await (
        controller as unknown as { transcribeAudio(blob: Blob): Promise<void> }
      ).transcribeAudio(new Blob(['x'], { type: 'audio/wav' }));

      expect(customFetch).toHaveBeenCalledTimes(1);
      const [, init] = customFetch.mock.calls[0];
      expect(init.credentials).toBe('include');
      expect(new Headers(init.headers).get('authorization')).toBe('Bearer device-token');
    });

    it('reports VoiceAuthError without calling onError as an unknown failure', async () => {
      const customFetch = vi.fn().mockResolvedValue({ ok: false, status: 401 });
      const onAuthError = vi.fn();
      const onError = vi.fn();

      const controller = new HandsFreeVoiceController({
        baseUrl: 'http://127.0.0.1:8010',
        customFetch: customFetch as unknown as typeof fetch,
        onAuthError,
        onError,
      });

      await (
        controller as unknown as { transcribeAudio(blob: Blob): Promise<void> }
      ).transcribeAudio(new Blob(['x'], { type: 'audio/wav' }));

      expect(onAuthError).toHaveBeenCalledTimes(1);
      expect(onAuthError).toHaveBeenCalledWith(VOICE_AUTH_REQUIRED_MESSAGE);
      expect(onError).not.toHaveBeenCalled();
    });
  });
});
