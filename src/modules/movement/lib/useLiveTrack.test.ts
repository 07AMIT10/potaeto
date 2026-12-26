import { act, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { MovementSample } from './types';
import {
  advanceElapsed,
  appendFix,
  derivedHeading,
  initialElapsedClock,
  mergeSamples,
  rollingPaceSecKm,
  trackDistanceM,
  useLiveTrack,
  type LiveFix,
} from './useLiveTrack';

const native = vi.hoisted(() => ({
  available: false,
  listeners: [] as Array<(position: unknown) => void>,
  subscribe: vi.fn(),
  unregister: vi.fn(),
}));

vi.mock('@/modules/movement/native/movement', () => ({
  isMovementNativeAvailable: () => native.available,
  subscribeMovementPosition: (callback: (position: unknown) => void) => {
    native.listeners.push(callback);
    native.subscribe(callback);
    return Promise.resolve({ unregister: native.unregister });
  },
}));

const geo = vi.hoisted(() => ({
  watchPosition: vi.fn(),
  clearWatch: vi.fn(),
}));

const T0 = 1_793_000_000_000;
const M_PER_DEG = 111_194.9;

/** A latitude delta that is approximately `metres` north of `lat`. */
function north(lat: number, metres: number): number {
  return lat + metres / M_PER_DEG;
}

function fix(overrides: Partial<LiveFix> = {}): LiveFix {
  return {
    tMs: T0,
    lat: 0,
    lon: 0,
    eleM: null,
    speedMps: null,
    headingDeg: null,
    accuracyM: 5,
    source: 'native',
    ...overrides,
  };
}

function position(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    sessionId: 'act_1',
    seq: 1,
    tMs: T0,
    lat: 0,
    lon: 0,
    eleM: 12,
    speedMps: 3,
    headingDeg: 90,
    accuracyM: 5,
    ...overrides,
  };
}

function sample(overrides: Partial<MovementSample> = {}): MovementSample {
  return { tMs: T0, lat: 0, lon: 0, eleM: null, speedMps: null, ...overrides };
}

function emit(raw: Record<string, unknown>): void {
  for (const listener of native.listeners) listener(raw);
}

function emitGeo(latitude: number, timestamp: number, overrides: Record<string, unknown> = {}): void {
  const success = geo.watchPosition.mock.calls.at(-1)?.[0] as
    | ((value: unknown) => void)
    | undefined;
  success?.({
    timestamp,
    coords: {
      latitude,
      longitude: 0,
      altitude: 20,
      speed: 4,
      heading: 45,
      accuracy: 6,
      ...overrides,
    },
  });
}

beforeEach(() => {
  native.available = false;
  native.listeners.length = 0;
  native.subscribe.mockReset();
  native.unregister.mockReset();
  geo.watchPosition.mockReset();
  geo.clearWatch.mockReset();
  Object.defineProperty(navigator, 'geolocation', {
    configurable: true,
    value: geo,
  });
});

afterEach(() => {
  vi.useRealTimers();
  Reflect.deleteProperty(navigator, 'geolocation');
});

describe('live track reducers', () => {
  it('merges backfill samples, dedupes by time, and keeps the richer live fix', () => {
    const live = fix({ tMs: T0 + 1000, accuracyM: 6, headingDeg: 80 });
    const merged = mergeSamples(
      [live],
      [
        sample({ tMs: T0, lat: 0, lon: 0 }),
        sample({ tMs: T0 + 1000, lat: 0.01, lon: 0.01 }),
        sample({ tMs: T0 + 2000, lat: 0.02, lon: 0 }),
        sample({ tMs: Number.NaN, lat: 0, lon: 0 }),
      ],
    );

    expect(merged.map((point) => point.tMs)).toEqual([T0, T0 + 1000, T0 + 2000]);
    expect(merged[1]).toBe(live);
    expect(merged[2].source).toBe('native');
    expect(merged[2].headingDeg).toBeNull();
  });

  it('ignores out-of-order and duplicate fixes when appending', () => {
    const first = fix({ tMs: T0 });
    const second = fix({ tMs: T0 + 1000 });

    expect(appendFix([first, second], fix({ tMs: T0 - 1 }))).toHaveLength(2);
    expect(appendFix([first, second], fix({ tMs: T0 + 1000 }))).toHaveLength(2);
    expect(appendFix([first, second], fix({ tMs: T0 + 2000 }))).toHaveLength(3);
  });

  it('drops teleports, reversed time, and inaccurate segments from distance', () => {
    const points = [
      fix({ tMs: T0 }),
      fix({ tMs: T0 + 1000, lat: north(0, 3) }),
      // 11 km in one second: a teleport, not distance walked.
      fix({ tMs: T0 + 2000, lat: 0.1 }),
      // Accurate again, but the incoming fix itself is unreliable.
      fix({ tMs: T0 + 3000, lat: north(0.1, 3), accuracyM: 50 }),
      // A duplicate timestamp must not add a segment either.
      fix({ tMs: T0 + 3000, lat: north(0.1, 6) }),
    ];

    expect(trackDistanceM(points)).toBeCloseTo(3, 0);
  });

  it('falls back to the movement vector for heading and computes rolling pace', () => {
    const points = [
      fix({ tMs: T0 }),
      fix({ tMs: T0 + 30_000, lat: north(0, 120) }),
    ];
    expect(derivedHeading(points)).toBeCloseTo(0, 0);
    expect(derivedHeading([...points, fix({ headingDeg: 275 })])).toBe(275);

    expect(rollingPaceSecKm(points)).toBeCloseTo(250, 0);
    expect(rollingPaceSecKm([fix(), fix({ tMs: T0 + 1000 })])).toBeNull();
    expect(
      rollingPaceSecKm([
        fix({ tMs: T0 }),
        fix({ tMs: T0 + 30_000, lat: north(0, 120) }),
        fix({ tMs: T0 + 31_000, lat: north(0, 120) }),
      ]),
    ).toBeNull();
  });

  it('freezes elapsed time on pause and resumes from the accumulated value', () => {
    const start = { recording: true, paused: false, startedAt: T0, nowMs: T0 + 5000 };
    const running = advanceElapsed(initialElapsedClock(), start);
    expect(running.elapsedS).toBe(5);

    const paused = advanceElapsed(running.clock, { ...start, paused: true, nowMs: T0 + 12_000 });
    expect(paused.elapsedS).toBe(12);

    const frozen = advanceElapsed(paused.clock, { ...start, paused: true, nowMs: T0 + 40_000 });
    expect(frozen.elapsedS).toBe(12);

    const resumed = advanceElapsed(frozen.clock, {
      ...start,
      nowMs: T0 + 41_000,
    });
    expect(resumed.elapsedS).toBe(12);

    const ticking = advanceElapsed(resumed.clock, { ...start, nowMs: T0 + 42_000 });
    expect(ticking.elapsedS).toBe(13);

    const stopped = advanceElapsed(ticking.clock, {
      ...start,
      recording: false,
      nowMs: T0 + 43_000,
    });
    expect(stopped.elapsedS).toBe(14);

    const restarted = advanceElapsed(stopped.clock, {
      ...start,
      startedAt: T0 + 100_000,
      nowMs: T0 + 101_000,
    });
    expect(restarted.elapsedS).toBe(1);
  });
});

describe('paused fixes', () => {
  it('keeps the walk total and pace frozen while raw fixes continue', () => {
    const active = [
      fix({ tMs: T0, lat: 0 }),
      fix({ tMs: T0 + 10_000, lat: north(0, 10) }),
      fix({ tMs: T0 + 20_000, lat: north(0, 20) }),
    ];
    const paused = [
      fix({ tMs: T0 + 30_000, lat: north(0, 30), paused: true }),
      fix({ tMs: T0 + 40_000, lat: north(0, 40), paused: true }),
      fix({ tMs: T0 + 50_000, lat: north(0, 41) }),
      fix({ tMs: T0 + 60_000, lat: north(0, 51) }),
    ];
    const before = trackDistanceM(active);
    expect(before).toBeCloseTo(20, 0);
    // Paused movement and both pause boundaries are excluded.
    expect(trackDistanceM([...active, ...paused])).toBeCloseTo(before + 10, 0);

    const paceBefore = rollingPaceSecKm(active);
    expect(paceBefore).not.toBeNull();
    expect(rollingPaceSecKm([...active, ...paused.slice(0, 2)])).toBeCloseTo(
      paceBefore!,
      5,
    );
  });

  it('marks fixes with the paused state from the live subscription', async () => {
    native.available = true;
    const { result, rerender } = renderHook(
      (props: { paused: boolean }) =>
        useLiveTrack({
          sessionId: 'act_1',
          recording: !props.paused,
          paused: props.paused,
          startedAt: T0 - 5000,
          mode: 'auto',
        }),
      { initialProps: { paused: false } },
    );
    await act(async () => {});

    act(() => {
      emit(position({ tMs: T0, lat: 0 }));
      emit(position({ seq: 2, tMs: T0 + 1000, lat: north(0, 10) }));
    });
    expect(result.current.distanceM).toBeCloseTo(10, 0);

    rerender({ paused: true });
    act(() => {
      emit(position({ seq: 3, tMs: T0 + 2000, lat: north(0, 20) }));
      emit(position({ seq: 4, tMs: T0 + 3000, lat: north(0, 30) }));
    });
    expect(result.current.distanceM).toBeCloseTo(10, 0);

    rerender({ paused: false });
    act(() => {
      emit(position({ seq: 5, tMs: T0 + 4000, lat: north(0, 31) }));
      emit(position({ seq: 6, tMs: T0 + 5000, lat: north(0, 41) }));
    });
    expect(result.current.distanceM).toBeCloseTo(20, 0);
  });
});

describe('useLiveTrack', () => {
  it('subscribes to native positions, filters by session, and normalizes fixes', async () => {
    native.available = true;
    const { result, unmount } = renderHook(() =>
      useLiveTrack({
        sessionId: 'act_1',
        recording: true,
        startedAt: T0 - 5000,
        mode: 'auto',
      }),
    );
    await act(async () => {});
    expect(native.subscribe).toHaveBeenCalledTimes(1);

    emit(position({ sessionId: 'act_other', tMs: T0, lat: 0.5 }));
    expect(result.current.points).toHaveLength(0);

    act(() => {
      emit(position());
      emit(position({ seq: 2, tMs: T0 + 1000, lat: north(0, 3), headingDeg: null }));
    });

    expect(result.current.points).toHaveLength(2);
    expect(result.current.last).toMatchObject({
      tMs: T0 + 1000,
      eleM: 12,
      speedMps: 3,
      accuracyM: 5,
      source: 'native',
    });
    expect(result.current.source).toBe('native');
    expect(result.current.distanceM).toBeCloseTo(3, 0);
    // The second fix has no bearing; it is derived from the travelled vector.
    expect(result.current.headingDeg).toBeCloseTo(0, 0);

    unmount();
    expect(native.unregister).toHaveBeenCalledTimes(1);
  });

  it('clears the trail when a different recording session starts', async () => {
    native.available = true;
    const { result, rerender } = renderHook(
      (props: { sessionId: string; startedAt: number }) =>
        useLiveTrack({
          sessionId: props.sessionId,
          recording: true,
          startedAt: props.startedAt,
          mode: 'auto',
        }),
      { initialProps: { sessionId: 'act_1', startedAt: T0 - 5000 } },
    );
    await act(async () => {});

    act(() => {
      emit(position({ sessionId: 'act_1', tMs: T0, lat: 0 }));
      emit(position({ sessionId: 'act_1', seq: 2, tMs: T0 + 1000, lat: north(0, 5) }));
    });
    expect(result.current.points).toHaveLength(2);

    rerender({ sessionId: 'act_2', startedAt: T0 + 5000 });
    expect(result.current.points).toHaveLength(0);
  });

  it('uses browser geolocation with the requested options when native is unavailable', async () => {
    const { result, unmount } = renderHook(() =>
      useLiveTrack({ sessionId: null, recording: true, startedAt: T0, mode: 'auto' }),
    );

    expect(geo.watchPosition).toHaveBeenCalledTimes(1);
    expect(geo.watchPosition.mock.calls[0][2]).toEqual({
      enableHighAccuracy: true,
      maximumAge: 1000,
      timeout: 15000,
    });

    act(() => emitGeo(north(0, 4), T0 + 1000));
    expect(result.current.last).toMatchObject({
      lat: north(0, 4),
      eleM: 20,
      speedMps: 4,
      headingDeg: 45,
      accuracyM: 6,
      source: 'browser',
    });
    expect(result.current.source).toBe('browser');

    unmount();
    expect(geo.clearWatch).toHaveBeenCalledTimes(1);
  });

  it('does not subscribe when mode is off, even while recording', () => {
    renderHook(() =>
      useLiveTrack({ sessionId: 'act_1', recording: true, startedAt: T0, mode: 'off' }),
    );
    expect(native.subscribe).not.toHaveBeenCalled();
    expect(geo.watchPosition).not.toHaveBeenCalled();
  });

  it('ingests backfilled samples in time order alongside live fixes', async () => {
    native.available = true;
    const { result } = renderHook(() =>
      useLiveTrack({ sessionId: 'act_1', recording: true, startedAt: T0, mode: 'auto' }),
    );
    await act(async () => {});

    act(() => {
      result.current.ingest([
        sample({ tMs: T0 + 2000, lat: north(0, 6) }),
        sample({ tMs: T0, lat: 0 }),
      ]);
    });
    expect(result.current.points.map((point) => point.tMs)).toEqual([T0, T0 + 2000]);
    expect(result.current.distanceM).toBeCloseTo(6, 0);

    act(() => {
      emit(position({ seq: 3, tMs: T0 + 3000, lat: north(0, 9), headingDeg: 12 }));
    });
    expect(result.current.points.map((point) => point.tMs)).toEqual([
      T0,
      T0 + 2000,
      T0 + 3000,
    ]);
  });

  it('marks the signal lost once the last fix is older than ten seconds', async () => {
    vi.useFakeTimers();
    vi.setSystemTime(T0);
    native.available = true;
    const { result } = renderHook(() =>
      useLiveTrack({ sessionId: 'act_1', recording: true, startedAt: T0, mode: 'auto' }),
    );
    await act(async () => {});
    act(() => {
      emit(position());
    });
    expect(result.current.stale).toBe(false);

    act(() => {
      vi.advanceTimersByTime(9000);
    });
    expect(result.current.stale).toBe(false);

    act(() => {
      vi.advanceTimersByTime(2000);
    });
    expect(result.current.stale).toBe(true);
  });

  it('advances the timer only while recording and not paused', async () => {
    vi.useFakeTimers();
    vi.setSystemTime(T0);
    const props = {
      sessionId: 'act_1',
      recording: true,
      startedAt: T0,
      mode: 'auto' as const,
    };
    const { result, rerender } = renderHook(
      ({ paused, recording }) =>
        useLiveTrack({ ...props, paused, recording }),
      { initialProps: { paused: false, recording: true } },
    );

    act(() => vi.advanceTimersByTime(3000));
    expect(result.current.elapsedS).toBeCloseTo(3, 0);

    rerender({ paused: true, recording: true });
    act(() => vi.advanceTimersByTime(5000));
    expect(result.current.elapsedS).toBeCloseTo(3, 0);

    rerender({ paused: false, recording: true });
    act(() => vi.advanceTimersByTime(2000));
    expect(result.current.elapsedS).toBeCloseTo(5, 0);

    rerender({ paused: false, recording: false });
    act(() => vi.advanceTimersByTime(10_000));
    expect(result.current.elapsedS).toBeCloseTo(5, 0);
  });
});
