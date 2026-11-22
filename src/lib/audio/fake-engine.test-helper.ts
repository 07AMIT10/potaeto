/**
 * Test double for `AudioEngine` plus small fixtures shared by the audio tests.
 *
 * Not a `*.test.ts` file, so Vitest does not collect it as a suite.
 */

import {
  clampPosition,
  clampRate,
  idlePlayerState,
  type AudioEngine,
  type PlayRequest,
  type PlayerState,
} from './types';
import type { StorageLike } from './store';

export class FakeEngine implements AudioEngine {
  state: PlayerState = idlePlayerState();
  readonly listeners = new Set<(state: PlayerState) => void>();
  loadCalls: PlayRequest[] = [];
  playCalls = 0;
  pauseCalls = 0;
  seekCalls: number[] = [];
  rateCalls: number[] = [];
  sleepCalls: Array<number | null> = [];
  disposed = false;

  async load(request: PlayRequest): Promise<PlayerState> {
    this.loadCalls.push(request);
    this.state = {
      ...idlePlayerState(),
      status: 'playing',
      isPlaying: true,
      mediaId: request.mediaId,
      durationMs: request.durationMs,
      positionMs: request.startPositionMs,
      rate: request.rate,
    };
    this.emit(this.state);
    return this.state;
  }

  async play(): Promise<PlayerState> {
    this.playCalls += 1;
    this.emit({ ...this.state, status: 'playing', isPlaying: true, buffering: false });
    return this.state;
  }

  async pause(): Promise<PlayerState> {
    this.pauseCalls += 1;
    this.emit({ ...this.state, status: 'paused', isPlaying: false, buffering: false });
    return this.state;
  }

  async seek(positionMs: number): Promise<PlayerState> {
    this.seekCalls.push(positionMs);
    this.emit({
      ...this.state,
      positionMs: clampPosition(positionMs, this.state.durationMs),
    });
    return this.state;
  }

  async setRate(rate: number): Promise<PlayerState> {
    this.rateCalls.push(rate);
    this.emit({ ...this.state, rate: clampRate(rate) });
    return this.state;
  }

  async setSleepTimer(durationMs: number | null): Promise<void> {
    this.sleepCalls.push(durationMs);
  }

  async getState(): Promise<PlayerState> {
    return { ...this.state };
  }

  onState(callback: (state: PlayerState) => void): () => void {
    this.listeners.add(callback);
    return () => {
      this.listeners.delete(callback);
    };
  }

  async dispose(): Promise<void> {
    this.disposed = true;
    this.listeners.clear();
  }

  /** Simulate a native/HTML state push. */
  emit(patch: Partial<PlayerState>): void {
    this.state = { ...this.state, ...patch };
    for (const listener of [...this.listeners]) listener(this.state);
  }
}

export interface MemoryStorage extends StorageLike {
  data: Map<string, string>;
}

export function memoryStorage(): MemoryStorage {
  const data = new Map<string, string>();
  return {
    data,
    getItem: (key) => data.get(key) ?? null,
    setItem: (key, value) => {
      data.set(key, value);
    },
    removeItem: (key) => {
      data.delete(key);
    },
  };
}

export function makeRequest(overrides: Partial<PlayRequest> = {}): PlayRequest {
  return {
    url: '/v1/library/media/asset-1?t=ticket',
    mediaId: 'asset-1',
    title: 'Test Book',
    artist: 'Test Author',
    durationMs: 600_000,
    startPositionMs: 0,
    rate: 1,
    isHls: false,
    chapters: [
      { title: 'One', startMs: 0 },
      { title: 'Two', startMs: 60_000 },
    ],
    ...overrides,
  };
}
