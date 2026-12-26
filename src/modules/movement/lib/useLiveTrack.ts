'use client';

/**
 * Live positional state for the Movement "Now" view.
 *
 * Fixes arrive either from the Android recorder's `position` plugin event or
 * from `navigator.geolocation` in a browser. Both are normalized into the same
 * shape, merged with a backfill of persisted samples, and reduced into the
 * handful of numbers the UI shows. The reducers are exported so their edge
 * cases (teleports, inaccurate fixes, pauses) are testable without a device.
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  isMovementNativeAvailable,
  subscribeMovementPosition,
  type MovementPosition as NativeMovementPosition,
  type PluginListenerHandle,
} from '@/modules/movement/native/movement';
import { bearingDeg, haversineM } from './geo';
import type { MovementSample } from './types';

export type LiveFixSource = 'native' | 'browser';

/** One normalized position, with the same field names on both paths. */
export interface LiveFix {
  /** Fix time, UTC epoch milliseconds. */
  tMs: number;
  lat: number;
  lon: number;
  eleM: number | null;
  speedMps: number | null;
  headingDeg: number | null;
  accuracyM: number | null;
  source: LiveFixSource;
  /**
   * The recorder keeps writing raw fixes while paused. Those fixes still move
   * the live dot, but their distance must not inflate the walk total.
   */
  paused?: boolean;
}

export interface UseLiveTrackOptions {
  sessionId: string | null;
  recording: boolean;
  paused?: boolean;
  startedAt: number | null;
  /** `auto` prefers native, `browser` forces geolocation, `off` disables both. */
  mode?: 'auto' | 'browser' | 'off';
}

export interface LiveTrack {
  /** Sorted, deduplicated fixes (backfill plus live events). */
  points: LiveFix[];
  last: LiveFix | null;
  /** Effective heading: GPS bearing, else the last movement vector. */
  headingDeg: number | null;
  distanceM: number;
  elapsedS: number;
  /** Rolling 30 s pace in seconds per kilometre; null when stationary. */
  paceSecKm: number | null;
  stale: boolean;
  source: LiveFixSource | null;
  /** A subscription/permission problem, for explicit UI copy. Never a fake fix. */
  error: string | null;
  /** Merge persisted samples into the trail (mount + foreground backfill). */
  ingest: (samples: MovementSample[]) => void;
}

const STALE_AFTER_MS = 10_000;
const PACE_WINDOW_MS = 30_000;
const MAX_USEFUL_ACCURACY_M = 30;
const MAX_IMPLIED_SPEED_MPS = 12;
const MIN_PACE_SPEED_MPS = 0.3;
const MIN_HEADING_DISTANCE_M = 0.5;

function finiteOrNull(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

function validFix(fix: LiveFix | null | undefined): fix is LiveFix {
  return (
    Boolean(fix) &&
    Number.isFinite(fix!.tMs) &&
    Number.isFinite(fix!.lat) &&
    Number.isFinite(fix!.lon) &&
    Math.abs(fix!.lat) <= 90 &&
    Math.abs(fix!.lon) <= 180
  );
}

/**
 * Combine stored samples with live fixes, keyed by fix time.
 *
 * A live fix wins at the same timestamp because it carries accuracy and a GPS
 * bearing the backfilled sample does not. The result is always ascending by
 * time so distance and the map trail never depend on arrival order.
 */
export function mergeSamples(
  points: LiveFix[],
  samples: MovementSample[],
  paused = false,
): LiveFix[] {
  const byTime = new Map<number, LiveFix>();
  for (const point of points) {
    if (validFix(point)) byTime.set(point.tMs, point);
  }
  for (const sample of samples ?? []) {
    if (
      !sample ||
      !Number.isFinite(sample.tMs) ||
      !Number.isFinite(sample.lat) ||
      !Number.isFinite(sample.lon) ||
      byTime.has(sample.tMs)
    ) {
      continue;
    }
    byTime.set(sample.tMs, {
      tMs: sample.tMs,
      lat: sample.lat,
      lon: sample.lon,
      eleM: finiteOrNull(sample.eleM),
      speedMps: finiteOrNull(sample.speedMps),
      headingDeg: null,
      accuracyM: null,
      source: 'native',
      paused,
    });
  }
  return Array.from(byTime.values()).sort((a, b) => a.tMs - b.tMs);
}

/** Append one live fix; older or duplicate timestamps are ignored. */
export function appendFix(points: LiveFix[], fix: LiveFix): LiveFix[] {
  if (!validFix(fix)) return points;
  const last = points[points.length - 1];
  if (last && fix.tMs <= last.tMs) return points;
  return [...points, fix];
}

/**
 * Accumulated track distance. A segment is only trustworthy when time moves
 * forward, both fixes are reasonably accurate, and the implied speed is
 * walking/running speed. Inaccurate fixes still appear as dots, they just do
 * not inflate the total.
 */
export function trackDistanceM(points: LiveFix[]): number {
  let total = 0;
  for (let index = 1; index < points.length; index += 1) {
    const previous = points[index - 1];
    const current = points[index];
    if (!validFix(previous) || !validFix(current)) continue;
    // A paused fix still moves the dot, but both the paused segment and the
    // boundary segments into/out of the pause are excluded from the total.
    if (previous.paused || current.paused) continue;
    const dtS = (current.tMs - previous.tMs) / 1000;
    if (dtS <= 0) continue;
    if (
      (previous.accuracyM !== null && previous.accuracyM > MAX_USEFUL_ACCURACY_M) ||
      (current.accuracyM !== null && current.accuracyM > MAX_USEFUL_ACCURACY_M)
    ) {
      continue;
    }
    const metres = haversineM([previous.lon, previous.lat], [current.lon, current.lat]);
    if (metres / dtS > MAX_IMPLIED_SPEED_MPS) continue;
    total += metres;
  }
  return total;
}

/** GPS bearing when present, otherwise the bearing of the last real movement. */
export function derivedHeading(points: LiveFix[]): number | null {
  const last = points[points.length - 1];
  if (!validFix(last)) return null;
  if (last.headingDeg !== null) return last.headingDeg;
  for (let index = points.length - 2; index >= 0; index -= 1) {
    const previous = points[index];
    if (!validFix(previous) || previous.tMs >= last.tMs) continue;
    const metres = haversineM([previous.lon, previous.lat], [last.lon, last.lat]);
    if (metres >= MIN_HEADING_DISTANCE_M) {
      return bearingDeg([previous.lon, previous.lat], [last.lon, last.lat]);
    }
  }
  return null;
}

/**
 * Rolling pace over the last 30 s of the latest unpaused run; null while
 * effectively stopped. Trailing paused fixes are skipped rather than dragging
 * the pace toward zero, so the displayed value freezes at the pre-pause pace.
 */
export function rollingPaceSecKm(points: LiveFix[]): number | null {
  if (points.length < 2) return null;

  let end = points.length - 1;
  while (end >= 0 && points[end].paused) end -= 1;
  if (end < 1) return null;
  let start = end;
  while (start > 0 && !points[start - 1].paused) start -= 1;

  const run = points.slice(start, end + 1);
  const endMs = run[run.length - 1].tMs;
  const window = run.filter((point) => point.tMs >= endMs - PACE_WINDOW_MS);
  if (window.length < 2) return null;
  const seconds = (window[window.length - 1].tMs - window[0].tMs) / 1000;
  if (seconds <= 0) return null;
  const metres = trackDistanceM(window);
  const speed = metres / seconds;
  if (speed < MIN_PACE_SPEED_MPS) return null;
  return 1000 / speed;
}

export interface ElapsedClock {
  startedAtMs: number | null;
  accumulatedMs: number;
  runningSinceMs: number | null;
  frozenS: number;
}

export function initialElapsedClock(): ElapsedClock {
  return { startedAtMs: null, accumulatedMs: 0, runningSinceMs: null, frozenS: 0 };
}

/**
 * Pure elapsed-time reducer. Time only accrues between a start/resume and the
 * next pause/stop, and a new `startedAt` starts from zero again.
 */
export function advanceElapsed(
  clock: ElapsedClock,
  input: {
    recording: boolean;
    paused: boolean;
    startedAt: number | null;
    nowMs: number;
  },
): { clock: ElapsedClock; elapsedS: number } {
  let next: ElapsedClock = clock;
  if (clock.startedAtMs !== input.startedAt) {
    next = initialElapsedClock();
    next.startedAtMs = input.startedAt;
  }
  const running =
    input.recording && !input.paused && input.startedAt !== null;

  if (!running && next.runningSinceMs !== null) {
    const accumulatedMs =
      next.accumulatedMs + Math.max(0, input.nowMs - next.runningSinceMs);
    const elapsedS = accumulatedMs / 1000;
    return {
      clock: {
        ...next,
        accumulatedMs,
        runningSinceMs: null,
        frozenS: elapsedS,
      },
      elapsedS,
    };
  }
  if (running && next.runningSinceMs === null) {
    // A fresh session (or a WebView reloaded mid-walk) anchors to the native
    // start time, so the timer does not lose the seconds before mount. After a
    // pause, only the new running segment counts from now.
    next = {
      ...next,
      runningSinceMs: next.accumulatedMs === 0 ? input.startedAt : input.nowMs,
    };
  }
  if (!running) return { clock: next, elapsedS: next.frozenS };
  const elapsedS =
    (next.accumulatedMs + Math.max(0, input.nowMs - next.runningSinceMs!)) / 1000;
  return { clock: next, elapsedS };
}

/**
 * Subscribe to the live source and derive the numbers shown by the Now view.
 */
export function useLiveTrack(options: UseLiveTrackOptions): LiveTrack {
  const { sessionId, recording, paused = false, startedAt, mode = 'auto' } = options;

  const [points, setPoints] = useState<LiveFix[]>([]);
  const [nowMs, setNowMs] = useState(() => Date.now());
  const [elapsedS, setElapsedS] = useState(0);
  const [error, setError] = useState<string | null>(null);
  const clockRef = useRef<ElapsedClock>(initialElapsedClock());

  const pausedRef = useRef(paused);
  useEffect(() => {
    pausedRef.current = paused;
  }, [paused]);

  const append = useCallback((fix: LiveFix) => {
    setPoints((previous) => appendFix(previous, fix));
  }, []);

  const ingest = useCallback((samples: MovementSample[]) => {
    if (!samples || samples.length === 0) return;
    setPoints((previous) =>
      mergeSamples(previous, samples, pausedRef.current),
    );
  }, []);

  // A new recording must not inherit the previous walk's trail. Ended sessions
  // (session id disappears) keep their last frame until the view unmounts; only
  // a different, still-present session clears state, so finishing a guidance
  // walk does not blank the screen mid-transition.
  const sessionKey =
    sessionId === null ? null : `${sessionId}:${startedAt ?? 'unknown'}`;
  const lastSessionKeyRef = useRef<string | null>(null);
  useEffect(() => {
    if (sessionKey === null || sessionKey === lastSessionKeyRef.current) return;
    lastSessionKeyRef.current = sessionKey;
    setPoints([]);
    setError(null);
    clockRef.current = initialElapsedClock();
    setElapsedS(0);
  }, [sessionKey]);

  // The runtime cannot change during a page lifetime; read it once so a render
  // never flips between the native and browser source.
  const nativeAvailable = useMemo(() => isMovementNativeAvailable(), []);
  const useNative = mode !== 'off' && mode !== 'browser' && nativeAvailable;
  const useBrowser = mode === 'browser' || (mode === 'auto' && !nativeAvailable);
  // A paused session (sessionId present, recording false) still receives raw
  // fixes; only the displayed stats freeze.
  const active =
    mode !== 'off' && (recording || sessionId !== null || mode === 'browser');
  const browserUnavailable =
    active &&
    useBrowser &&
    (typeof navigator === 'undefined' ||
      !navigator.geolocation ||
      typeof navigator.geolocation.watchPosition !== 'function');

  useEffect(() => {
    if (!active || !useNative) return;
    let cancelled = false;
    let handle: PluginListenerHandle | null = null;
    subscribeMovementPosition((position: NativeMovementPosition) => {
      if (cancelled || !sessionId || position?.sessionId !== sessionId) return;
      append({
        tMs: position.tMs,
        lat: position.lat,
        lon: position.lon,
        eleM: finiteOrNull(position.eleM),
        speedMps: finiteOrNull(position.speedMps),
        headingDeg: finiteOrNull(position.headingDeg),
        accuracyM: finiteOrNull(position.accuracyM),
        source: 'native',
        paused: pausedRef.current,
      });
    })
      .then((listener) => {
        if (cancelled) {
          void listener.unregister();
          return;
        }
        handle = listener;
      })
      .catch(() => {
        if (!cancelled) setError('Live GPS events are unavailable in this app.');
      });
    return () => {
      cancelled = true;
      if (handle) void handle.unregister();
    };
  }, [active, useNative, sessionId, append]);

  useEffect(() => {
    if (!active || !useBrowser) return;
    const geo = typeof navigator === 'undefined' ? undefined : navigator.geolocation;
    if (!geo || typeof geo.watchPosition !== 'function') return;
    const watchId = geo.watchPosition(
      (position) => {
        const latitude = position?.coords?.latitude;
        const longitude = position?.coords?.longitude;
        const tMs = position?.timestamp;
        if (
          !Number.isFinite(latitude) ||
          !Number.isFinite(longitude) ||
          !Number.isFinite(tMs)
        ) {
          return;
        }
        append({
          tMs: tMs as number,
          lat: latitude as number,
          lon: longitude as number,
          eleM: finiteOrNull(position.coords.altitude),
          speedMps: finiteOrNull(position.coords.speed),
          headingDeg: finiteOrNull(position.coords.heading),
          accuracyM: finiteOrNull(position.coords.accuracy),
          source: 'browser',
          paused: pausedRef.current,
        });
      },
      () => {
        setError('Location permission was denied or GPS is unavailable.');
      },
      { enableHighAccuracy: true, maximumAge: 1000, timeout: 15000 },
    );
    return () => {
      if (typeof geo.clearWatch === 'function') geo.clearWatch(watchId);
    };
  }, [active, useBrowser, append]);

  // One local tick drives both the timer and staleness. Idle has nothing to
  // refresh, so it does not keep a timer running.
  useEffect(() => {
    if (!recording && points.length === 0) return;
    const id = setInterval(() => setNowMs(Date.now()), 1000);
    return () => clearInterval(id);
  }, [recording, points.length]);

  useEffect(() => {
    const result = advanceElapsed(clockRef.current, {
      recording,
      paused,
      startedAt,
      nowMs,
    });
    clockRef.current = result.clock;
    setElapsedS(result.elapsedS);
  }, [recording, paused, startedAt, nowMs]);

  const last = points.length > 0 ? points[points.length - 1] : null;
  const distanceM = useMemo(() => trackDistanceM(points), [points]);
  const paceSecKm = useMemo(() => rollingPaceSecKm(points), [points]);
  const headingDeg = useMemo(() => derivedHeading(points), [points]);

  return {
    points,
    last,
    headingDeg,
    distanceM,
    elapsedS,
    paceSecKm,
    stale: last !== null && nowMs - last.tMs > STALE_AFTER_MS,
    source: last?.source ?? null,
    error:
      error ??
      (browserUnavailable ? 'Browser location is unavailable on this device.' : null),
    ingest,
  };
}
