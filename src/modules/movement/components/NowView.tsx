'use client';

/**
 * Movement → Now: live positional awareness while a session is recording.
 *
 * The map, stats, and controls all come from one source of truth: the native
 * recorder state (with browser geolocation as a graceful fallback). Nothing
 * here invents a position or a number — a missing fix stays a missing fix.
 */

import { useRouter } from 'next/navigation';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useCore } from '@/components/providers/CoreProvider';
import { MovementApi } from '@/modules/movement/lib/api';
import { distance, duration, pace } from '@/modules/movement/lib/format';
import { useLiveTrack } from '@/modules/movement/lib/useLiveTrack';
import {
  loadMovementBridge,
  type MovementBridge,
  type MovementState,
  type PluginListenerHandle,
} from '@/modules/movement/native/movement';
import { CaptureSetup } from './CaptureSetup';
import { DEFAULT_MAP_STYLE_URL, MovementMap } from './MovementMap';

export interface NowViewProps {
  /** Empty in tests to force the plain-grid fallback; defaults to the core style. */
  mapStyleUrl?: string;
  /** Bridge loader, injected by tests; loads once per mount. */
  loadBridge?: () => Promise<MovementBridge>;
}

interface MyLocation {
  lat: number;
  lon: number;
  accuracyM: number | null;
}

function errorText(error: unknown, fallback: string): string {
  return error instanceof Error && error.message.trim() ? error.message : fallback;
}

/**
 * The live Now tab. Idle shows a small "find me" card plus the setup
 * disclosure; recording shows the follow map, three stat tiles, and controls.
 */
export function NowView({
  mapStyleUrl,
  loadBridge = loadMovementBridge,
}: NowViewProps) {
  const router = useRouter();
  const { client, serverUrl } = useCore();
  const api = useMemo(() => new MovementApi(client), [client]);

  const [bridge, setBridge] = useState<MovementBridge | null>(null);
  const [state, setState] = useState<MovementState | null>(null);
  const [bridgeError, setBridgeError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);
  const [finishError, setFinishError] = useState<string | null>(null);
  const [following, setFollowing] = useState(true);

  const [myLocation, setMyLocation] = useState<MyLocation | null>(null);
  const [finding, setFinding] = useState(false);
  const [findError, setFindError] = useState<string | null>(null);
  const findWatchRef = useRef<number | null>(null);

  // The loader is a prop for tests, but the bridge itself is loaded exactly
  // once: a re-render must not re-run getState or re-register the listener.
  const loadBridgeRef = useRef(loadBridge);
  useEffect(() => {
    loadBridgeRef.current = loadBridge;
  }, [loadBridge]);

  useEffect(() => {
    let cancelled = false;
    let handle: PluginListenerHandle | null = null;
    loadBridgeRef
      .current()
      .then((loaded) => {
        if (cancelled) return;
        setBridge(loaded);
        void loaded
          .getState()
          .then((snapshot) => {
            if (!cancelled) setState(snapshot);
          })
          .catch(() => {
            // The state event below fills this in when get_state is unavailable.
          });
        void loaded
          .onState((snapshot) => {
            if (!cancelled) setState(snapshot);
          })
          .then((listener) => {
            if (cancelled) void listener.unregister();
            else handle = listener;
          })
          .catch(() => {
            // Commands still work if event subscription is unavailable.
          });
      })
      .catch(() => {
        if (!cancelled) {
          setBridgeError(
            'Recording controls are only available in the Potaeto Android app.',
          );
        }
      });
    return () => {
      cancelled = true;
      if (handle) void handle.unregister();
    };
  }, []);

  const recording = state?.recording === true;
  const sessionId =
    typeof state?.sessionId === 'string' && state.sessionId.length > 0
      ? state.sessionId
      : null;
  const paused = !recording && sessionId !== null;
  const active = recording || paused;
  const startedAt = state?.startedAt ?? null;

  const track = useLiveTrack({
    sessionId,
    recording,
    paused,
    startedAt,
    mode: 'auto',
  });
  const { ingest } = track;

  // Backfill fixes missed while the WebView was frozen. A stale response for a
  // different session is dropped; a failed read must not erase the live trail.
  useEffect(() => {
    if (!sessionId || !active) return;
    let cancelled = false;
    const load = () => {
      if (typeof document !== 'undefined' && document.visibilityState === 'hidden') {
        return;
      }
      void api
        .samples(sessionId, { maxPoints: 2000 })
        .then((result) => {
          if (!cancelled) ingest(result.samples);
        })
        .catch(() => {
          // Live events continue; backfill is best-effort only.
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
  }, [sessionId, active, api, ingest]);

  const live = useMemo(
    () => ({
      track: track.points.map(
        (point) => [point.lon, point.lat] as [number, number],
      ),
      last: track.last
        ? {
            lon: track.last.lon,
            lat: track.last.lat,
            headingDeg: track.headingDeg,
            accuracyM: track.last.accuracyM,
          }
        : null,
      follow: following,
    }),
    [track.points, track.last, track.headingDeg, following],
  );

  const styleUrl = mapStyleUrl ?? DEFAULT_MAP_STYLE_URL;

  const stopFollowing = useCallback(() => setFollowing(false), []);
  const startFollowing = useCallback(() => setFollowing(true), []);

  const togglePause = async () => {
    if (!bridge) return;
    setBusy(true);
    setActionError(null);
    try {
      setState(await (recording ? bridge.pause() : bridge.resume()));
    } catch (error) {
      setActionError(errorText(error, 'Could not change recording state.'));
    } finally {
      setBusy(false);
    }
  };

  const finish = async () => {
    if (!bridge) return;
    setBusy(true);
    setFinishError(null);
    try {
      const stopped = await bridge.stop();
      // Prefer the id returned by stop; a state event may still be in flight.
      const id = stopped.sessionId || state?.sessionId || null;
      if (!id) throw new Error('The session id was not available yet.');
      setState(stopped);
      router.refresh?.();
      router.push(`/movement/session?id=${encodeURIComponent(id)}`);
    } catch (error) {
      setFinishError(errorText(error, 'Could not finish this walk.'));
    } finally {
      setBusy(false);
    }
  };

  const findMe = () => {
    const geo = typeof navigator === 'undefined' ? undefined : navigator.geolocation;
    if (!geo || typeof geo.watchPosition !== 'function') {
      setFindError('This browser cannot share a location.');
      return;
    }
    setFindError(null);
    setFinding(true);
    const stopWatching = () => {
      if (findWatchRef.current !== null) {
        geo.clearWatch?.(findWatchRef.current);
        findWatchRef.current = null;
      }
    };
    findWatchRef.current = geo.watchPosition(
      (position) => {
        stopWatching();
        setFinding(false);
        setMyLocation({
          lat: position.coords.latitude,
          lon: position.coords.longitude,
          accuracyM: Number.isFinite(position.coords.accuracy)
            ? position.coords.accuracy
            : null,
        });
      },
      () => {
        stopWatching();
        setFinding(false);
        setFindError(
          'Location permission was denied or GPS is unavailable. You can still start a walk below.',
        );
      },
      { enableHighAccuracy: true, maximumAge: 1000, timeout: 15000 },
    );
  };

  useEffect(
    () => () => {
      const geo = typeof navigator === 'undefined' ? undefined : navigator.geolocation;
      if (findWatchRef.current !== null) {
        geo?.clearWatch?.(findWatchRef.current);
        findWatchRef.current = null;
      }
    },
    [],
  );

  const statusLabel = paused
    ? 'Paused'
    : track.stale
      ? 'Signal lost'
      : !track.last
        ? 'Waiting for GPS'
        : 'Recording';

  return (
    <section className="flex min-w-0 flex-col gap-5" aria-label="Movement now">
      <div>
        <h1 className="text-2xl font-bold tracking-tight text-[var(--foreground)]">
          Now
        </h1>
        <p className="mt-1 text-sm text-[var(--muted)]">
          Where you are, how far you have gone, and your pace — while you walk.
        </p>
      </div>

      {active ? (
        <section className="flex min-w-0 flex-col gap-3" aria-labelledby="now-live-title">
          <div className="flex min-h-11 flex-wrap items-center justify-between gap-2">
            <h2 id="now-live-title" className="text-sm font-semibold text-[var(--foreground)]">
              Live
            </h2>
            <span
              data-testid="live-status"
              role="status"
              className="rounded-full border border-potato-500 px-3 py-1 text-[11px] font-semibold text-potato-600"
            >
              {statusLabel}
            </span>
          </div>

          <MovementMap
            route={null}
            styleUrl={styleUrl}
            coreBaseUrl={serverUrl}
            samples={[]}
            cursorIndex={null}
            live={live}
            onUserPan={stopFollowing}
          />

          {!following && (
            <button
              type="button"
              data-testid="recenter"
              className="btn-secondary min-h-11 self-end px-4 py-2 text-xs"
              onClick={startFollowing}
            >
              Re-center
            </button>
          )}

          <dl data-testid="live-stats" className="grid grid-cols-3 gap-2">
            <div className="card min-w-0 p-3">
              <dt className="text-[10px] uppercase tracking-wide text-[var(--muted)]">
                Elapsed
              </dt>
              <dd data-testid="live-elapsed" className="mt-1 text-lg font-bold text-[var(--foreground)]">
                {duration(track.elapsedS)}
              </dd>
            </div>
            <div className="card min-w-0 p-3">
              <dt className="text-[10px] uppercase tracking-wide text-[var(--muted)]">
                Distance
              </dt>
              <dd data-testid="live-distance" className="mt-1 text-lg font-bold text-[var(--foreground)]">
                {distance(track.points.length > 0 ? track.distanceM : null)}
              </dd>
            </div>
            <div className="card min-w-0 p-3">
              <dt className="text-[10px] uppercase tracking-wide text-[var(--muted)]">
                Pace
              </dt>
              <dd data-testid="live-pace" className="mt-1 text-lg font-bold text-[var(--foreground)]">
                {pace(track.paceSecKm)}
              </dd>
            </div>
          </dl>

          {track.error && (
            <p role="status" className="text-[11px] text-[var(--muted)]">
              {track.error}
            </p>
          )}
          {actionError && (
            <p role="alert" className="text-[11px] text-red-600">
              {actionError}
            </p>
          )}
          {finishError && (
            <p role="alert" className="flex flex-wrap items-center gap-2 text-[11px] text-red-600">
              <span>Could not finish this walk: {finishError}</span>
              <button
                type="button"
                className="btn-secondary min-h-11 px-3 py-1.5 text-[11px]"
                disabled={busy || !bridge}
                onClick={() => void finish()}
              >
                Retry
              </button>
            </p>
          )}

          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              className="btn-secondary min-h-11 px-4 py-2 text-xs"
              disabled={!bridge || busy}
              onClick={() => void togglePause()}
            >
              {recording ? 'Pause' : 'Resume'}
            </button>
            <button
              type="button"
              className="btn-primary min-h-11 px-4 py-2 text-xs"
              disabled={!bridge || busy}
              onClick={() => void finish()}
            >
              Finish
            </button>
          </div>
        </section>
      ) : (
        <>
          <section className="card flex min-w-0 flex-col gap-3 p-4" aria-labelledby="now-idle-title">
            <div>
              <h2 id="now-idle-title" className="text-sm font-semibold text-[var(--foreground)]">
                Ready when you are
              </h2>
              <p className="mt-1 text-xs text-[var(--muted)]">
                Start a walk in Recording setup, or find where you are first.
              </p>
            </div>

            {myLocation ? (
              <MovementMap
                route={null}
                styleUrl={styleUrl}
                coreBaseUrl={serverUrl}
                samples={[]}
                cursorIndex={null}
                live={{
                  track: [],
                  last: {
                    lon: myLocation.lon,
                    lat: myLocation.lat,
                    headingDeg: null,
                    accuracyM: myLocation.accuracyM,
                  },
                  follow: true,
                }}
              />
            ) : (
              <div className="rounded-xl border border-dashed border-[var(--card-border)] p-6 text-center">
                <p className="text-xs text-[var(--muted)]">
                  No position yet. Nothing is guessed or stored.
                </p>
              </div>
            )}

            <button
              type="button"
              className="btn-secondary min-h-11 self-start px-4 py-2 text-xs"
              disabled={finding}
              onClick={findMe}
            >
              {finding ? 'Finding…' : 'Find me'}
            </button>
            {findError && (
              <p role="status" className="text-[11px] text-[var(--muted)]">
                {findError}
              </p>
            )}
            {bridgeError && (
              <p role="status" className="text-[11px] text-[var(--muted)]">
                {bridgeError}
              </p>
            )}
          </section>

          <details className="card p-4">
            <summary className="flex min-h-11 cursor-pointer list-none items-center text-sm font-semibold text-[var(--foreground)]">
              Recording setup
            </summary>
            <div className="mt-3">
              <CaptureSetup />
            </div>
          </details>
        </>
      )}
    </section>
  );
}
