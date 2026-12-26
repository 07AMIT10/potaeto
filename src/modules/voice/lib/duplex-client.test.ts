import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import {
  DuplexVoiceClient,
  downsampleTo16kMono,
  resampleAudio,
  resolveDuplexWsUrl,
  type DuplexState,
  type BackchannelEvent,
} from './duplex-client';

// Mock Web Audio API
class MockAudioBuffer {
  duration: number;
  length: number;
  sampleRate: number;
  private channelData: Float32Array;

  constructor(numberOfChannels: number, length: number, sampleRate: number) {
    this.length = length;
    this.sampleRate = sampleRate;
    this.duration = length / sampleRate;
    this.channelData = new Float32Array(length);
  }

  getChannelData(_channel: number): Float32Array {
    return this.channelData;
  }
}

class MockAudioBufferSourceNode {
  buffer: MockAudioBuffer | null = null;
  onended: (() => void) | null = null;
  startedAt: number | null = null;
  stopped: boolean = false;
  disconnected: boolean = false;

  start(when: number = 0) {
    this.startedAt = when;
  }

  stop() {
    this.stopped = true;
    this.onended?.();
  }

  disconnect() {
    this.disconnected = true;
  }

  connect(_dest: unknown) {}
}

class MockAudioContext {
  currentTime = 0;
  sampleRate = 48000;
  state: 'running' | 'suspended' | 'closed' = 'running';

  createBuffer(channels: number, length: number, sampleRate: number) {
    return new MockAudioBuffer(channels, length, sampleRate);
  }

  createBufferSource() {
    return new MockAudioBufferSourceNode();
  }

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

// Mock WebSocket
class MockWebSocket {
  static OPEN = 1;
  static CLOSED = 3;

  readyState = MockWebSocket.OPEN;
  binaryType = 'arraybuffer';
  sentData: (string | ArrayBuffer)[] = [];
  onopen: (() => void) | null = null;
  onmessage: ((ev: { data: unknown }) => void) | null = null;
  onerror: ((ev: unknown) => void) | null = null;
  onclose: (() => void) | null = null;

  constructor(public url: string, public protocols?: string[]) {
    setTimeout(() => this.onopen?.(), 5);
  }

  send(data: string | ArrayBuffer) {
    this.sentData.push(data);
  }

  close() {
    this.readyState = MockWebSocket.CLOSED;
    this.onclose?.();
  }
}

describe('DuplexVoiceClient', () => {
  beforeEach(() => {
    vi.stubGlobal('AudioContext', MockAudioContext);
    vi.stubGlobal('WebSocket', MockWebSocket);
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  describe('URL & Resampling Utilities', () => {
    it('resolves duplex WebSocket URL correctly from http and https bases', () => {
      expect(resolveDuplexWsUrl('http://127.0.0.1:8010')).toBe('ws://127.0.0.1:8010/v1/voice/duplex');
      expect(resolveDuplexWsUrl('https://api.potaeto.example.com')).toBe('wss://api.potaeto.example.com/v1/voice/duplex');
      expect(resolveDuplexWsUrl('http://127.0.0.1:8010')).not.toContain('token=');
    });

    it('downsamples audio to 16kHz mono PCM accurately with clamping', () => {
      // 16k passthrough
      const input16k = new Float32Array([0, 0.5, -0.5, 1.2, -1.5]);
      const pcm16 = downsampleTo16kMono(input16k, 16000, 16000);
      expect(pcm16.length).toBe(5);
      expect(pcm16[0]).toBe(0);
      expect(pcm16[1]).toBe(Math.round(0.5 * 32767));
      expect(pcm16[2]).toBe(Math.round(-0.5 * 32768));
      expect(pcm16[3]).toBe(32767); // clamped
      expect(pcm16[4]).toBe(-32768); // clamped

      // 48k to 16k (3:1)
      const input48k = new Float32Array(480).fill(0.3);
      const res = downsampleTo16kMono(input48k, 48000, 16000);
      expect(res.length).toBe(160);
      expect(res[0]).toBeCloseTo(Math.round(0.3 * 32767), -1);
    });
  });

  describe('Connection Lifecycle', () => {
    it('initializes in idle state and transitions to listening on start()', async () => {
      const stateChanges: DuplexState[] = [];
      const client = new DuplexVoiceClient({
        baseUrl: 'http://127.0.0.1:8010',
        onStateChange: (state) => stateChanges.push(state),
        customMediaStream: {
          getTracks: vi.fn().mockReturnValue([{ stop: vi.fn() }]),
        } as unknown as MediaStream,
      });

      expect(client.getState()).toBe('idle');
      expect(client.isConnected()).toBe(false);

      await client.start();

      expect(client.isConnected()).toBe(true);
      expect(client.isRecording()).toBe(true);
      expect(client.getState()).toBe('listening');
      expect(stateChanges).toContain('listening');

      client.stop();
      expect(client.getState()).toBe('idle');
      expect(client.isConnected()).toBe(false);
      expect(client.isRecording()).toBe(false);
    });

    it('sends initial config frame upon opening WebSocket', async () => {
      let capturedWs: MockWebSocket | null = null;
      class CustomWS extends MockWebSocket {
        constructor(url: string) {
          super(url);
          capturedWs = this;
        }
      }

      const client = new DuplexVoiceClient({
        baseUrl: 'http://127.0.0.1:8010',
        voice: 'en_US-lessac-medium',
        customWebSocketClass: CustomWS as unknown as typeof WebSocket,
        customMediaStream: {
          getTracks: vi.fn().mockReturnValue([{ stop: vi.fn() }]),
        } as unknown as MediaStream,
      });

      await client.start();

      expect(capturedWs).not.toBeNull();
      expect(capturedWs!.sentData.length).toBeGreaterThanOrEqual(1);

      const configMsg = JSON.parse(capturedWs!.sentData[0] as string);
      expect(configMsg).toEqual({
        type: 'config',
        voice: 'en_US-lessac-medium',
        aec_enabled: true,
        sample_rate: 16000,
      });

      client.stop();
    });

    it('offers the device token as a subprotocol', async () => {
      let capturedWs: MockWebSocket | null = null;
      class CustomWS extends MockWebSocket {
        constructor(url: string, protocols?: string[]) {
          super(url, protocols);
          capturedWs = this;
        }
      }

      const client = new DuplexVoiceClient({
        baseUrl: 'http://127.0.0.1:8010',
        authToken: 'token-abc',
        customWebSocketClass: CustomWS as unknown as typeof WebSocket,
        customMediaStream: {
          getTracks: vi.fn().mockReturnValue([{ stop: vi.fn() }]),
        } as unknown as MediaStream,
      });

      await client.start();

      expect(capturedWs).not.toBeNull();
      expect(capturedWs!.protocols).toEqual(['potaeto.v1', 'token-abc']);

      client.stop();
    });
  });

  describe('Upstream PCM Frame Dispatch', () => {
    it('sends binary 16-bit PCM chunks upstream', async () => {
      let capturedWs: MockWebSocket | null = null;
      class CustomWS extends MockWebSocket {
        constructor(url: string) {
          super(url);
          capturedWs = this;
        }
      }

      const client = new DuplexVoiceClient({
        baseUrl: 'http://127.0.0.1:8010',
        chunkSizeSamples: 320,
        customWebSocketClass: CustomWS as unknown as typeof WebSocket,
        customMediaStream: {
          getTracks: vi.fn().mockReturnValue([{ stop: vi.fn() }]),
        } as unknown as MediaStream,
      });

      await client.start();

      // Dispatch 320-sample PCM chunk (640 bytes = 20ms)
      const pcmChunk = new Int16Array(320);
      pcmChunk.fill(1200);
      client.sendAudioChunk(pcmChunk);

      const binarySent = capturedWs!.sentData.filter((d) => d instanceof ArrayBuffer);
      expect(binarySent.length).toBe(1);
      expect((binarySent[0] as ArrayBuffer).byteLength).toBe(640);

      client.stop();
    });
  });

  describe('Downstream Audio Queue & Jitter Buffer', () => {
    it('enqueues downstream PCM audio chunks into scheduled AudioBuffers', () => {
      const mockCtx = new MockAudioContext();
      const client = new DuplexVoiceClient({
        customAudioContext: mockCtx as unknown as AudioContext,
      });

      // Send 1600 samples (100ms of 16kHz audio)
      const pcm16 = new Int16Array(1600);
      pcm16.fill(2000);

      expect(client.getActiveSourcesCount()).toBe(0);
      client.enqueuePlaybackChunk(pcm16.buffer);

      expect(client.getActiveSourcesCount()).toBe(1);
      expect(client.getNextPlayTime()).toBeCloseTo(0.1, 2);
      expect(client.getState()).toBe('po_speaking');
    });
  });

  describe('Instant Barge-in Purge (<10ms)', () => {
    it('immediately purges all playing and scheduled buffers in <10ms on barge_in_halt', () => {
      const mockCtx = new MockAudioContext();
      let bargeInElapsed = -1;
      let stateLog: DuplexState[] = [];

      const client = new DuplexVoiceClient({
        customAudioContext: mockCtx as unknown as AudioContext,
        onBargeIn: (elapsed) => {
          bargeInElapsed = elapsed;
        },
        onStateChange: (s) => stateLog.push(s),
      });

      // Enqueue 3 chunks (total 300ms)
      client.enqueuePlaybackChunk(new Int16Array(1600).buffer);
      client.enqueuePlaybackChunk(new Int16Array(1600).buffer);
      client.enqueuePlaybackChunk(new Int16Array(1600).buffer);

      expect(client.getActiveSourcesCount()).toBe(3);
      expect(client.getNextPlayTime()).toBeGreaterThan(0.25);
      expect(client.getState()).toBe('po_speaking');

      // Server triggers barge_in_halt
      const t0 = performance.now();
      client.handleServerMessage(JSON.stringify({ type: 'barge_in_halt' }));
      const clientT = performance.now() - t0;

      // Assert instant purge performance & state guarantees
      expect(client.getActiveSourcesCount()).toBe(0);
      expect(client.getNextPlayTime()).toBe(0);
      expect(client.getState()).toBe('interrupted');
      expect(bargeInElapsed).toBeGreaterThanOrEqual(0);
      expect(bargeInElapsed).toBeLessThan(10); // <10ms purge requirement!
      expect(clientT).toBeLessThan(10);
    });

    it('sends user_touch_interrupt message on client.interrupt() and executes purge', () => {
      let capturedWs: MockWebSocket | null = null;
      class CustomWS extends MockWebSocket {
        constructor(url: string) {
          super(url);
          capturedWs = this;
        }
      }

      const client = new DuplexVoiceClient({
        customWebSocketClass: CustomWS as unknown as typeof WebSocket,
        customMediaStream: {
          getTracks: vi.fn().mockReturnValue([{ stop: vi.fn() }]),
        } as unknown as MediaStream,
      });

      void client.start();
      // Enqueue audio
      client.enqueuePlaybackChunk(new Int16Array(800).buffer);
      expect(client.getActiveSourcesCount()).toBe(1);

      // Trigger user manual interrupt (tap orb)
      client.interrupt();

      expect(client.getActiveSourcesCount()).toBe(0);
      expect(client.getState()).toBe('interrupted');

      const sentStrings = capturedWs!.sentData.filter((d) => typeof d === 'string');
      expect(sentStrings).toContain(JSON.stringify({ type: 'user_touch_interrupt' }));

      client.stop();
    });
  });

  describe('Backchannel Acknowledgment', () => {
    it('executes onBackchannel callback and keeps Po speaking without interruption', () => {
      let receivedEvent: BackchannelEvent | null = null;
      const client = new DuplexVoiceClient({
        onBackchannel: (ev) => {
          receivedEvent = ev;
        },
      });

      // Po is talking
      client.enqueuePlaybackChunk(new Int16Array(1600).buffer);
      expect(client.getState()).toBe('po_speaking');
      expect(client.getActiveSourcesCount()).toBe(1);

      // User says "uh-huh"
      client.handleServerMessage(
        JSON.stringify({
          type: 'backchannel_detected',
          text: 'uh-huh',
          duration: 210,
        })
      );

      expect(receivedEvent).toEqual({
        text: 'uh-huh',
        duration: 210,
      });

      // Playback is NOT interrupted! Po keeps speaking smoothly!
      expect(client.getActiveSourcesCount()).toBe(1);
      expect(client.getState()).toBe('po_speaking');
    });
  });

  describe('Server Event Callbacks', () => {
    it('handles transcript_partial and transcript_final messages', () => {
      const partials: string[] = [];
      const finals: string[] = [];

      const client = new DuplexVoiceClient({
        onTranscriptPartial: (t) => partials.push(t),
        onTranscriptFinal: (t) => finals.push(t),
      });

      client.handleServerMessage(JSON.stringify({ type: 'transcript_partial', text: 'Hey Po' }));
      client.handleServerMessage(JSON.stringify({ type: 'transcript_final', text: 'Hey Po, what should we build?' }));

      expect(partials).toEqual(['Hey Po']);
      expect(finals).toEqual(['Hey Po, what should we build?']);
    });

    it('handles po_speaking_start and po_speaking_end events', () => {
      let startCalled = false;
      let endCalled = false;

      const client = new DuplexVoiceClient({
        onSpeakingStart: (text, idx) => {
          startCalled = true;
          expect(text).toBe('Building duplex systems');
          expect(idx).toBe(0);
        },
        onSpeakingEnd: (idx) => {
          endCalled = true;
          expect(idx).toBe(0);
        },
      });

      client.handleServerMessage(
        JSON.stringify({
          type: 'po_speaking_start',
          text: 'Building duplex systems',
          sentence_index: 0,
        })
      );
      expect(client.getState()).toBe('po_speaking');
      expect(startCalled).toBe(true);

      client.handleServerMessage(
        JSON.stringify({
          type: 'po_speaking_end',
          sentence_index: 0,
        })
      );
      expect(endCalled).toBe(true);
      expect(client.getState()).toBe('listening');
    });

    it('handles server error messages gracefully', () => {
      let caughtError: string | null = null;
      const client = new DuplexVoiceClient({
        onError: (err) => {
          caughtError = typeof err === 'string' ? err : err.message;
        },
      });

      client.handleServerMessage(JSON.stringify({ type: 'error', message: 'VAD overload' }));
      expect(caughtError).toBe('VAD overload');
    });
  });

  describe('24kHz Studio Quality & Sample Rate Negotiation', () => {
    it('resamples audio to 24kHz mono PCM accurately', () => {
      // 48kHz to 24kHz (2:1 downsampling)
      const input48k = new Float32Array(480).fill(0.4);
      const res = resampleAudio(input48k, 48000, 24000);
      expect(res.length).toBe(240);
      expect(res[0]).toBeCloseTo(Math.round(0.4 * 32767), -1);
    });

    it('initializes with 24kHz target sample rate and sends 24000 in config frame', async () => {
      let capturedWs: MockWebSocket | null = null;
      class CustomWS extends MockWebSocket {
        constructor(url: string) {
          super(url);
          capturedWs = this;
        }
      }

      const client = new DuplexVoiceClient({
        baseUrl: 'http://127.0.0.1:8010',
        sampleRate: 24000,
        voice: 'kokoro:af_bella+af_heart',
        customWebSocketClass: CustomWS as unknown as typeof WebSocket,
        customMediaStream: {
          getTracks: vi.fn().mockReturnValue([{ stop: vi.fn() }]),
        } as unknown as MediaStream,
      });

      expect(client.getSampleRate()).toBe(24000);

      await client.start();

      expect(capturedWs).not.toBeNull();
      const configMsg = JSON.parse(capturedWs!.sentData[0] as string);
      expect(configMsg).toEqual({
        type: 'config',
        voice: 'kokoro:af_bella+af_heart',
        aec_enabled: true,
        sample_rate: 24000,
      });

      client.stop();
    });

    it('dynamically negotiates sample rate via server config event and plays 24kHz chunks', () => {
      const mockCtx = new MockAudioContext();
      const client = new DuplexVoiceClient({
        customAudioContext: mockCtx as unknown as AudioContext,
        sampleRate: 16000,
      });

      expect(client.getSampleRate()).toBe(16000);

      // Server sends config negotiating 24kHz (e.g. Kokoro high fidelity)
      client.handleServerMessage(JSON.stringify({ type: 'config', sample_rate: 24000 }));
      expect(client.getSampleRate()).toBe(24000);

      // Enqueue 2400 samples (at 24kHz, 2400 samples = exactly 100ms / 0.1s)
      const pcm24 = new Int16Array(2400).fill(1500);
      client.enqueuePlaybackChunk(pcm24.buffer);

      expect(client.getActiveSourcesCount()).toBe(1);
      expect(client.getNextPlayTime()).toBeCloseTo(0.1, 2);
    });
  });
});
