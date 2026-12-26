'use client';

import { useEffect, useMemo, useRef, useState } from 'react';
import type { MovementApi } from '@/modules/movement/lib/api';
import { distance, duration } from '@/modules/movement/lib/format';
import {
  cumulativeDistancesM,
  haversineM,
  instructionText,
  nearestOnPath,
  progressPercent,
  slicePath,
} from '@/modules/movement/lib/geo';
import type { PlannedRoute, PlannedRouteStep } from '@/modules/movement/lib/types';
import { useLiveTrack } from '@/modules/movement/lib/useLiveTrack';
import {
  loadMovementBridge,
  type MovementBridge,
  type MovementState,
  type PluginListenerHandle,
} from '@/modules/movement/native/movement';
import { PlannerMapCanvas } from './PlannerMapCanvas';

const OFF_ROUTE_M = 40;
const OFF_ROUTE_AFTER_MS = 10_000;
const OFF_ROUTE_CLEAR_M = 25;
const ARRIVAL_M = 25;

export interface RouteGuideProps {
  api: MovementApi;
  route: PlannedRoute;
  mapStyleUrl: string;
  coreBaseUrl?: string;
  onExit: () => void;
  loadBridge?: () => Promise<MovementBridge>;
  /** False when the route disappeared from the saved list after guidance opened. */
  saved?: boolean;
}

function errorText(error: unknown, fallback: string): string {
  return error instanceof Error && error.message.trim() ? error.message : fallback;
}

function sentenceCase(text: string): string {
  return text ? `${text.charAt(0).toLowerCase()}${text.slice(1)}` : text;
}

/** Full-route guidance with browser/native live position and optional recording. */
export function RouteGuide({
  api,
  route,
  mapStyleUrl,
  coreBaseUrl,
  onExit,
  loadBridge = loadMovementBridge,
  saved = true,
}: RouteGuideProps) {
  const [bridge, setBridge] = useState<MovementBridge | null>(null);
  const [movementState, setMovementState] = useState<MovementState | null>(null);
  const [finished, setFinished] = useState(false);
  const [busy, setBusy] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [guideElapsedS, setGuideElapsedS] = useState(0);
  const [startedAtMs] = useState(() => Date.now());
  const [offRouteActive, setOffRouteActive] = useState(false);
  const offRouteSinceRef = useRef<number | null>(null);
  const offRouteTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const loadBridgeRef = useRef(loadBridge);
  useEffect(() => {
    loadBridgeRef.current = loadBridge;
  }, [loadBridge]);

  useEffect(() => {
    let cancelled = false;
    let handle: PluginListenerHandle | null = null;
    loadBridgeRef.current()
      .then((loaded) => {
        if (cancelled) return;
        setBridge(loaded);
        void loaded.getState()
          .then((snapshot) => {
            if (!cancelled) setMovementState(snapshot);
          })
          .catch(() => {
            // The state event below still supplies an existing recording.
          });
        void loaded.onState((snapshot) => {
          if (cancelled) return;
          setMovementState(snapshot);
          if (snapshot.recording) setFinished(false);
        })
          .then((listener) => {
            if (cancelled) void listener.unregister();
            else handle = listener;
          })
          .catch(() => {
            // Commands remain usable without state events.
          });
      })
      .catch(() => {
        // Browser guidance is complete without the Android recording bridge.
      });
    return () => {
      cancelled = true;
      if (handle) void handle.unregister();
    };
  }, []);

  const recording = movementState?.recording === true;
  const sessionId = movementState?.sessionId ?? null;
  const paused = !recording && sessionId !== null && !finished;
  const track = useLiveTrack({
    sessionId,
    recording,
    paused,
    startedAt: movementState?.startedAt ?? null,
    mode: recording ? 'auto' : 'browser',
  });
  const { ingest } = track;

  useEffect(() => {
    if (!sessionId || finished) return;
    let cancelled = false;
    const load = () => {
      if (typeof document !== 'undefined' && document.visibilityState === 'hidden') {
        return;
      }
      void api.samples(sessionId, { maxPoints: 5000 })
        .then((result) => {
          if (!cancelled) ingest(result.samples);
        })
        .catch(() => {
          // Live fixes continue; persisted backfill is best-effort.
        });
    };
    load();
    const onVisibility = () => {
      if (document.visibilityState === 'visible') load();
    };
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      cancelled = true;
      document.removeEventListener('visibilitychange', onVisibility);
    };
  }, [api, sessionId, finished, ingest]);

  useEffect(() => {
    const id = setInterval(() => {
      setGuideElapsedS(Math.floor((Date.now() - startedAtMs) / 1000));
    }, 1000);
    return () => clearInterval(id);
  }, [startedAtMs]);

  useEffect(() => () => {
    if (offRouteTimerRef.current) clearTimeout(offRouteTimerRef.current);
  }, []);

  const geometry = route.geometry.coordinates;
  const cumulative = useMemo(() => cumulativeDistancesM(geometry), [geometry]);
  const totalM = cumulative.length > 0 ? cumulative[cumulative.length - 1] : 0;
  const nearest = useMemo(() => {
    if (!track.last) return null;
    return nearestOnPath(
      geometry,
      [track.last.lon, track.last.lat],
      cumulative,
    );
  }, [geometry, cumulative, track.last]);
  const alongM = nearest?.alongM ?? 0;
  const offRouteM = nearest?.offRouteM ?? null;
  const remainingM = Math.max(0, totalM - alongM);
  const traveled = useMemo(
    () => slicePath(geometry, 0, alongM, cumulative),
    [geometry, alongM, cumulative],
  );
  const destination = geometry[geometry.length - 1];
  const arrived = Boolean(
    track.last && destination &&
    haversineM([track.last.lon, track.last.lat], destination) < ARRIVAL_M,
  );

  useEffect(() => {
    if (offRouteM === null || offRouteM < OFF_ROUTE_CLEAR_M || arrived) {
      if (offRouteTimerRef.current) clearTimeout(offRouteTimerRef.current);
      offRouteTimerRef.current = null;
      offRouteSinceRef.current = null;
      setOffRouteActive(false);
      return;
    }
    if (offRouteM > OFF_ROUTE_M && offRouteSinceRef.current === null) {
      offRouteSinceRef.current = Date.now();
      offRouteTimerRef.current = setTimeout(() => {
        if (offRouteSinceRef.current !== null) setOffRouteActive(true);
      }, OFF_ROUTE_AFTER_MS + 1);
    }
  }, [offRouteM, arrived]);

  const nextStep = useMemo<{ step: PlannedRouteStep; awayM: number } | null>(() => {
    let upcoming: { step: PlannedRouteStep; awayM: number } | null = null;
    for (const step of route.steps) {
      const point = nearestOnPath(geometry, step.location, cumulative);
      if (!point) continue;
      const awayM = point.alongM - alongM;
      if (awayM > 1 && (upcoming === null || awayM < upcoming.awayM)) {
        upcoming = { step, awayM };
      }
    }
    return upcoming;
  }, [route.steps, geometry, cumulative, alongM]);
  const instruction = nextStep
    ? `In ${distance(nextStep.awayM)}, ${sentenceCase(instructionText(nextStep.step))}`
    : 'Continue on the path';

  const live = useMemo(() => track.last ? {
    lon: track.last.lon,
    lat: track.last.lat,
    headingDeg: track.headingDeg,
  } : null, [track.last, track.headingDeg]);
  const progress = progressPercent(alongM, totalM);
  const statusLabel = arrived
    ? "You're here"
    : track.stale
      ? 'Signal lost'
      : !track.last
        ? 'Waiting for GPS'
        : recording
          ? 'Recording'
          : 'Live';

  const startRecording = async () => {
    if (!bridge || busy) return;
    setBusy(true);
    setActionError(null);
    setNotice(null);
    try {
      setMovementState(await bridge.start());
      setFinished(false);
    } catch (error) {
      setActionError(errorText(error, 'Could not start recording.'));
    } finally {
      setBusy(false);
    }
  };

  const finishRecording = async () => {
    if (!bridge || busy) return;
    setBusy(true);
    setActionError(null);
    setNotice(null);
    try {
      setMovementState(await bridge.stop());
      setFinished(true);
      setNotice('Recording finished.');
    } catch (error) {
      setActionError(errorText(error, 'Could not finish recording.'));
    } finally {
      setBusy(false);
    }
  };

  return (
    <section className="flex min-w-0 flex-col gap-4" aria-label="Route guidance">
      <header className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <h1 className="truncate text-2xl font-bold tracking-tight text-[var(--foreground)]">
              {route.name}
            </h1>
            {!saved && (
              <span className="rounded-full border border-amber-500/40 px-2.5 py-1 text-[11px] font-semibold text-amber-800">
                Unsaved route
              </span>
            )}
          </div>
          <p className="mt-1 text-xs text-[var(--muted)]">
            {distance(route.distanceM)} planned · {duration(route.durationS)} estimated
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <span
            role="status"
            className="rounded-full border border-potato-500 px-3 py-1 text-[11px] font-semibold text-potato-600"
          >
            {statusLabel}
          </span>
          <button
            type="button"
            className="btn-secondary min-h-11 px-4 py-2 text-xs"
            onClick={onExit}
          >
            Exit guidance
          </button>
        </div>
      </header>

      <PlannerMapCanvas
        styleUrl={mapStyleUrl}
        coreBaseUrl={coreBaseUrl}
        waypoints={route.waypoints}
        geometry={geometry}
        traveled={traveled}
        live={live}
        selectedIndex={null}
        onMapClick={() => {}}
        onMarkerMove={() => {}}
        onMarkerSelect={() => {}}
        follow
      />

      {arrived && (
        <div
          data-testid="guide-arrival"
          role="status"
          className="card border-emerald-500/30 bg-emerald-500/5 p-4 text-center"
        >
          <p className="text-lg font-bold text-emerald-800">You&apos;re here</p>
          <p className="mt-1 text-xs text-emerald-800">
            Total time {duration(guideElapsedS)}
          </p>
        </div>
      )}

      {offRouteActive && !arrived && offRouteM !== null && (
        <p role="alert" className="card border-amber-500/40 bg-amber-500/10 p-3 text-sm font-semibold text-amber-800">
          You&apos;re {distance(offRouteM)} off the route
        </p>
      )}

      <section className="card p-4" aria-labelledby="next-step-title">
        <h2 id="next-step-title" className="text-[10px] font-semibold uppercase tracking-wide text-[var(--muted)]">
          Next step
        </h2>
        <p className="mt-1 text-lg font-bold text-[var(--foreground)]">{instruction}</p>
        <div
          role="progressbar"
          aria-label="Route progress"
          aria-valuemin={0}
          aria-valuemax={100}
          aria-valuenow={Math.round(progress)}
          className="mt-3 h-2 overflow-hidden rounded-full bg-[var(--card-border)]"
        >
          <div
            className="h-full rounded-full bg-potato-500"
            style={{ width: `${progress}%` }}
          />
        </div>
      </section>

      <dl className="grid grid-cols-3 gap-2">
        <div className="card min-w-0 p-3">
          <dt className="text-[10px] uppercase tracking-wide text-[var(--muted)]">Remaining</dt>
          <dd className="mt-1 text-lg font-bold text-[var(--foreground)]">{distance(remainingM)}</dd>
        </div>
        <div className="card min-w-0 p-3">
          <dt className="text-[10px] uppercase tracking-wide text-[var(--muted)]">Elapsed</dt>
          <dd className="mt-1 text-lg font-bold text-[var(--foreground)]">{duration(guideElapsedS)}</dd>
        </div>
        <div className="card min-w-0 p-3">
          <dt className="text-[10px] uppercase tracking-wide text-[var(--muted)]">Off route</dt>
          <dd className="mt-1 text-lg font-bold text-[var(--foreground)]">{distance(offRouteM)}</dd>
        </div>
      </dl>

      {track.error && (
        <p role="status" className="text-xs text-[var(--muted)]">{track.error}</p>
      )}
      {actionError && <p role="alert" className="text-xs text-red-600">{actionError}</p>}
      {notice && <p role="status" className="text-xs text-emerald-700">{notice}</p>}

      {bridge && !recording && (sessionId === null || finished) && (
        <button
          type="button"
          className="btn-secondary min-h-11 self-start px-4 py-2 text-xs"
          disabled={busy}
          onClick={() => void startRecording()}
        >
          Record
        </button>
      )}
      {bridge && sessionId !== null && !finished && (
        <button
          type="button"
          className="btn-primary min-h-11 self-start px-4 py-2 text-xs"
          disabled={busy}
          onClick={() => void finishRecording()}
        >
          Finish
        </button>
      )}
    </section>
  );
}
