'use client';

import Link from 'next/link';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useCore } from '@/components/providers/CoreProvider';
import { CoreError } from '@/lib/core/client';
import { MovementApi } from '@/modules/movement/lib/api';
import { distance, duration, localDate, pace } from '@/modules/movement/lib/format';
import { haversineM } from '@/modules/movement/lib/geo';
import type {
  MovementKind,
  MovementPlace,
  MovementRoute,
  MovementSample,
  MovementSession,
  MovementSessionDetail,
} from '@/modules/movement/lib/types';
import { MovementMap, DEFAULT_MAP_STYLE_URL } from './MovementMap';
import { PlacePicker, type PlacePickerCreateInput } from './PlacePicker';
import { SessionChart } from './SessionChart';
import { SplitsTable } from './SplitsTable';
import { dayLabel } from './SessionCard';

const KIND_LABELS: Record<MovementKind, string> = {
  walk: 'Walk',
  run: 'Run',
  other: 'Activity',
};

const NOTE_MAX = 400;

function timeOfDay(iso: string, offsetMinutes: number): string {
  const parsed = Date.parse(iso);
  if (!Number.isFinite(parsed)) return '—';
  const shifted = new Date(parsed + offsetMinutes * 60_000);
  return `${String(shifted.getUTCHours()).padStart(2, '0')}:${String(
    shifted.getUTCMinutes(),
  ).padStart(2, '0')}`;
}

function elevation(metres: number): string {
  return `${Math.round(metres)} m`;
}

/**
 * Text equivalent of a map/chart sample: elapsed time, distance so far, and
 * pace. Distances are accumulated over the recorded samples, never estimated.
 */
function sampleReadout(samples: MovementSample[], index: number | null): string {
  const fallback = 'Tap the route or touch the chart to inspect a point.';
  if (index === null || index < 0) return fallback;
  const sample = samples[index];
  const first = samples[0];
  if (!sample || !first) return fallback;
  let distanceM = 0;
  for (let step = 1; step <= index; step += 1) {
    const previous = samples[step - 1];
    const current = samples[step];
    distanceM += haversineM(
      [previous.lon, previous.lat],
      [current.lon, current.lat],
    );
  }
  const speed = sample.speedMps;
  const paceText =
    typeof speed === 'number' && Number.isFinite(speed) && speed > 0
      ? pace(1000 / speed)
      : '--';
  return `At ${duration(Math.max(0, (sample.tMs - first.tMs) / 1000))} · ${distance(
    distanceM,
  )} · ${paceText}`;
}

function startOfRoute(
  route: MovementRoute | null,
  samples: MovementSample[],
): { lat: number; lon: number } | null {
  if (route) {
    for (const feature of route.features) {
      if (
        feature.geometry.type === 'Point' &&
        feature.properties.role === 'start'
      ) {
        return {
          lat: feature.geometry.coordinates[1],
          lon: feature.geometry.coordinates[0],
        };
      }
    }
    for (const feature of route.features) {
      if (
        feature.geometry.type === 'LineString' &&
        feature.geometry.coordinates.length > 0
      ) {
        const [lon, lat] = feature.geometry.coordinates[0];
        return { lat, lon };
      }
    }
  }
  const first = samples[0];
  return first ? { lat: first.lat, lon: first.lon } : null;
}

/**
 * Nearest sample index to an absolute time, by binary search over `tMs`.
 * Replay advances a target time, not an index, so irregular gaps (pauses,
 * GPS losses) are crossed in session time rather than one sample per frame.
 * Ties resolve to the earlier sample.
 */
function nearestIndexByTime(samples: MovementSample[], targetMs: number): number {
  if (samples.length === 0) return 0;
  let lo = 0;
  let hi = samples.length - 1;
  let answer = samples.length - 1;
  while (lo <= hi) {
    const mid = lo + Math.floor((hi - lo) / 2);
    if (samples[mid].tMs >= targetMs) {
      answer = mid;
      hi = mid - 1;
    } else {
      lo = mid + 1;
    }
  }
  if (answer === 0) return 0;
  const previous = samples[answer - 1];
  const next = samples[answer];
  return targetMs - previous.tMs <= next.tMs - targetMs ? answer - 1 : answer;
}

function NotFoundPanel() {
  return (
    <div className="card p-8 text-center">
      <p className="text-3xl" aria-hidden>
        🚶
      </p>
      <h1 className="mt-2 text-lg font-bold text-[var(--foreground)]">Session not found</h1>
      <p className="mx-auto mt-1 max-w-sm text-xs text-[var(--muted)]">
        This walk may have been deleted, or the link is stale. Nothing is estimated
        or reconstructed from memory.
      </p>
      <Link
        href="/movement"
        className="btn-primary mt-4 inline-flex min-h-11 px-5 py-2.5 text-sm"
      >
        Browse movement
      </Link>
    </div>
  );
}

function DeletedPanel() {
  return (
    <div className="card p-8 text-center">
      <h1 className="text-lg font-bold text-[var(--foreground)]">Walk deleted</h1>
      <p className="mx-auto mt-1 max-w-sm text-xs text-[var(--muted)]">
        The route, samples, splits, and any raw import file have been removed from
        your machine.
      </p>
      <Link
        href="/movement"
        className="btn-primary mt-4 inline-flex min-h-11 px-5 py-2.5 text-sm"
      >
        Back to Movement
      </Link>
    </div>
  );
}

function DetailSkeleton() {
  return (
    <div className="space-y-4" aria-busy="true">
      <div className="card h-36 animate-pulse" />
      <div className="card h-56 animate-pulse" />
      <span className="sr-only">Loading this walk…</span>
    </div>
  );
}

export interface SessionDetailProps {
  /** The `id` query parameter; empty means no session was selected. */
  sessionId: string;
  /**
   * Same-origin map style URL. `''` forces the tested plain-grid fallback;
   * omitted uses `NEXT_PUBLIC_MOVEMENT_MAP_STYLE` or `/map/style.json`.
   */
  mapStyleUrl?: string;
}

/**
 * One archived session: route map, truthful stats, splits, a cursor-synced
 * chart, and the only editable fields the core accepts (note, route label,
 * place, kind, status).
 */
export function SessionDetail({ sessionId, mapStyleUrl }: SessionDetailProps) {
  const { client, serverUrl } = useCore();
  const api = useMemo(() => new MovementApi(client), [client]);
  const styleUrl = mapStyleUrl ?? DEFAULT_MAP_STYLE_URL;

  const [session, setSession] = useState<MovementSessionDetail | null>(null);
  const [route, setRoute] = useState<MovementRoute | null>(null);
  const [samples, setSamples] = useState<MovementSample[]>([]);
  const [places, setPlaces] = useState<MovementPlace[]>([]);
  const [loading, setLoading] = useState(Boolean(sessionId));
  const [missing, setMissing] = useState(!sessionId);
  const [error, setError] = useState<string | null>(null);
  const [ancillaryError, setAncillaryError] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [statusMessage, setStatusMessage] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [deleted, setDeleted] = useState(false);

  const [note, setNote] = useState('');
  const [routeLabel, setRouteLabel] = useState('');
  const [cursorIndex, setCursorIndex] = useState<number | null>(null);
  const [metric, setMetric] = useState<'speed' | 'elevation'>('speed');
  const [playing, setPlaying] = useState(false);
  // Replay rate multiplies wall-clock time into session time. 10× matches the
  // original fixed playback speed; the select exposes the rest.
  const [rate, setRate] = useState<1 | 2 | 5 | 10>(10);
  // Camera follow during replay; off by default and cleared by a map drag.
  const [follow, setFollow] = useState(false);
  const [selectedSplit, setSelectedSplit] = useState<number | null>(null);
  const [pendingPlacePoint, setPendingPlacePoint] = useState<{
    lat: number;
    lon: number;
  } | null>(null);

  const requestRef = useRef(0);
  const cursorFrameRef = useRef(0);
  const placePickerRef = useRef<HTMLDivElement | null>(null);
  const placeNameRef = useRef<HTMLInputElement | null>(null);
  const deleteDialogRef = useRef<HTMLDivElement | null>(null);
  const deleteTriggerRef = useRef<HTMLButtonElement | null>(null);
  const mapSectionRef = useRef<HTMLDivElement | null>(null);
  const playbackRef = useRef<{
    frame: number;
    lastTimestamp: number | null;
  } | null>(null);
  // Absolute session time (ms) the replay loop is heading for; scrubbing and
  // external cursor moves rewrite it so the loop resumes from there. It lives
  // in a ref so it survives a StrictMode effect remount.
  const playbackTargetRef = useRef<number | null>(null);
  const rateRef = useRef(rate);
  const cursorIndexRef = useRef<number | null>(null);
  const samplesRef = useRef(samples);
  // A place created but not yet assigned (the assignment call failed). A
  // retry with the same form values and centre reuses it instead of creating
  // a duplicate; any other submit replaces it with a fresh creation.
  const unassignedPlaceRef = useRef<{
    place: MovementPlace;
    input: PlacePickerCreateInput;
    lat: number;
    lon: number;
  } | null>(null);

  const focusPlacePicker = useCallback(() => {
    const picker = placePickerRef.current;
    if (picker && typeof picker.scrollIntoView === 'function') {
      picker.scrollIntoView({ behavior: 'smooth', block: 'center' });
    }
    placeNameRef.current?.focus({ preventScroll: true });
  }, []);

  // Pointer moves arrive far faster than React needs to re-render the whole
  // detail tree, so coalesce chart cursor updates to one per animation frame.
  const handleCursor = useCallback((index: number | null) => {
    if (cursorFrameRef.current) cancelAnimationFrame(cursorFrameRef.current);
    cursorFrameRef.current = requestAnimationFrame(() => {
      cursorFrameRef.current = 0;
      if (index !== null) {
        // An external move (chart pointer/touch, event chip, scrub) rebases
        // the replay target, so the next playback frame continues from here
        // instead of snapping back to the pre-move time. Playback itself
        // calls setCursorIndex directly and never comes through here.
        const sample = samplesRef.current[index];
        if (sample) playbackTargetRef.current = sample.tMs;
        cursorIndexRef.current = index;
      }
      setCursorIndex(index);
    });
  }, []);

  useEffect(() => {
    return () => {
      if (cursorFrameRef.current) cancelAnimationFrame(cursorFrameRef.current);
    };
  }, []);

  // The replay loop reads these through refs so a rate change or a chart
  // cursor move applies on the next frame without restarting playback.
  useEffect(() => {
    rateRef.current = rate;
  }, [rate]);

  useEffect(() => {
    cursorIndexRef.current = cursorIndex;
  }, [cursorIndex]);

  useEffect(() => {
    samplesRef.current = samples;
  }, [samples]);

  // The delete confirmation is an alertdialog: focus must land inside it when
  // it opens, and return to its trigger when it closes, or keyboard users can
  // Tab straight past the warning. Successful deletion unmounts the page, so
  // restoring onto a detached trigger there is a harmless no-op.
  const deleteWasOpenRef = useRef(false);
  useEffect(() => {
    if (confirmDelete) {
      deleteWasOpenRef.current = true;
      deleteDialogRef.current?.focus();
    } else if (deleteWasOpenRef.current) {
      deleteWasOpenRef.current = false;
      deleteTriggerRef.current?.focus();
    }
  }, [confirmDelete]);

  const stopPlayback = useCallback(() => {
    const active = playbackRef.current;
    if (active?.frame) cancelAnimationFrame(active.frame);
    playbackRef.current = null;
    setPlaying(false);
  }, []);

  // A selected split brings the map back into view; reduced-motion users get
  // an instant jump instead of a smooth scroll.
  const scrollMapIntoView = useCallback(() => {
    const target = mapSectionRef.current;
    if (!target || typeof target.scrollIntoView !== 'function') return;
    const reduced =
      typeof window !== 'undefined' &&
      typeof window.matchMedia === 'function' &&
      window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    target.scrollIntoView({
      behavior: reduced ? 'auto' : 'smooth',
      block: 'start',
    });
  }, []);

  /**
   * Play the recorded points in session time: each frame advances a target
   * time by dt × rate and lands on the nearest sample by tMs, so irregular
   * gaps (pauses, GPS losses) are crossed in session time rather than one
   * index per frame. The rate select, scrub range, and chart cursor all feed
   * the same target, so replay, scrubbing, and chart moves never fight.
   */
  const togglePlayback = useCallback(() => {
    if (playbackRef.current) {
      stopPlayback();
      return;
    }
    if (samples.length < 2) return;
    const lastIndex = samples.length - 1;
    const startIndex = Math.min(Math.max(cursorIndex ?? 0, 0), lastIndex);
    if (startIndex >= lastIndex) {
      // Nothing selected yet, or replay already reached the end: restart.
      playbackTargetRef.current = samples[0].tMs;
      cursorIndexRef.current = 0;
      setCursorIndex(0);
    } else {
      playbackTargetRef.current = samples[startIndex].tMs;
      cursorIndexRef.current = startIndex;
    }
    const state: { frame: number; lastTimestamp: number | null } = {
      frame: 0,
      lastTimestamp: null,
    };
    playbackRef.current = state;
    setPlaying(true);
    const step = (now: number) => {
      if (playbackRef.current !== state) return;
      if (state.lastTimestamp !== null) {
        const dtMs = Math.max(0, now - state.lastTimestamp);
        const currentTarget = playbackTargetRef.current ?? samples[0].tMs;
        const targetMs = currentTarget + dtMs * rateRef.current;
        playbackTargetRef.current = targetMs;
        const index = nearestIndexByTime(samples, targetMs);
        cursorIndexRef.current = index;
        setCursorIndex(index);
        if (targetMs >= samples[lastIndex].tMs) {
          playbackRef.current = null;
          setPlaying(false);
          return;
        }
      }
      state.lastTimestamp = now;
      state.frame = requestAnimationFrame(step);
    };
    state.frame = requestAnimationFrame(step);
  }, [samples, cursorIndex, stopPlayback]);

  /** Rate changes apply to the running loop through `rateRef`. */
  const handleRateChange = (value: string) => {
    const parsed = Number(value);
    if (parsed === 1 || parsed === 2 || parsed === 5 || parsed === 10) {
      setRate(parsed);
    }
  };

  /** Scrub jumps the cursor and rebases replay so it continues from here. */
  const handleScrub = (index: number) => {
    if (samples.length === 0 || !Number.isFinite(index)) return;
    const clamped = Math.min(Math.max(Math.trunc(index), 0), samples.length - 1);
    playbackTargetRef.current = samples[clamped].tMs;
    cursorIndexRef.current = clamped;
    setCursorIndex(clamped);
  };

  // A tap on the route takes over from playback: the popup, chart cursor, and
  // text readout all describe the same sample.
  const handleSampleSelect = useCallback(
    (index: number) => {
      stopPlayback();
      setCursorIndex(index);
    },
    [stopPlayback],
  );

  const handleSplitSelect = useCallback(
    (idx: number | null) => {
      setSelectedSplit((previous) => (previous === idx ? null : idx));
      if (idx !== null) scrollMapIntoView();
    },
    [scrollMapIntoView],
  );

  useEffect(() => {
    const onVisibility = () => {
      if (document.hidden) stopPlayback();
    };
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      document.removeEventListener('visibilitychange', onVisibility);
      stopPlayback();
    };
  }, [stopPlayback]);

  const handleMapClick = useCallback((lat: number, lon: number) => {
    // A new centre supersedes any created-but-unassigned place.
    unassignedPlaceRef.current = null;
    setPendingPlacePoint({ lat, lon });
  }, []);

  const load = useCallback(async () => {
    if (!sessionId) {
      setLoading(false);
      setMissing(true);
      return;
    }
    const requestId = requestRef.current + 1;
    requestRef.current = requestId;
    setLoading(true);
    setMissing(false);
    setError(null);
    setAncillaryError(null);
    setActionError(null);
    setStatusMessage(null);
    setCursorIndex(null);
    setPlaying(false);
    setPendingPlacePoint(null);
    unassignedPlaceRef.current = null;
    playbackTargetRef.current = null;
    cursorIndexRef.current = null;
    setSelectedSplit(null);
    stopPlayback();

    let detail: MovementSessionDetail;
    try {
      detail = await api.getSession(sessionId);
    } catch (err) {
      if (requestId !== requestRef.current) return;
      if (err instanceof CoreError && err.status === 404) setMissing(true);
      else setError(err instanceof Error ? err.message : 'Could not load this walk.');
      setLoading(false);
      return;
    }
    if (requestId !== requestRef.current) return;

    // Fit the stride to the session so decimation keeps the tail instead of
    // truncating at 3 000 points. Core smooths after decimation
    // (api/movement.py:1548-1551); the time-weighted window still applies.
    const stride = Math.max(1, Math.ceil((detail.pointCount || 3000) / 3000));
    const [routeResult, samplesResult, placesResult] = await Promise.allSettled([
      api.routeGeoJson(sessionId),
      api.samples(sessionId, { stride, maxPoints: 3000 }),
      api.places(),
    ]);
    if (requestId !== requestRef.current) return;

    const failures: string[] = [];
    if (routeResult.status === 'fulfilled') setRoute(routeResult.value);
    else {
      setRoute(null);
      failures.push('The route could not be loaded.');
    }
    if (samplesResult.status === 'fulfilled') {
      setSamples(samplesResult.value.samples.slice(0, 3000));
    } else {
      setSamples([]);
      failures.push('The chart samples could not be loaded.');
    }
    if (placesResult.status === 'fulfilled') setPlaces(placesResult.value);
    else {
      setPlaces([]);
      failures.push('Your places could not be loaded.');
    }

    setSession(detail);
    setNote(detail.note);
    setRouteLabel(detail.routeLabel);
    setAncillaryError(failures.length > 0 ? failures.join(' ') : null);
    setLoading(false);
  }, [api, sessionId, stopPlayback]);

  useEffect(() => {
    void load();
    return () => {
      requestRef.current += 1;
    };
  }, [load]);

  const start = useMemo(() => startOfRoute(route, samples), [route, samples]);
  const place = session?.place ?? places.find((entry) => entry.id === session?.placeId) ?? null;

  // A split covers the distance from the end of the previous lap to its own
  // end; the map highlights exactly that slice of the recorded route.
  const highlightRange = useMemo(() => {
    const laps = session?.laps ?? [];
    if (selectedSplit === null || selectedSplit < 0 || selectedSplit >= laps.length) {
      return null;
    }
    let fromM = 0;
    for (let index = 0; index < selectedSplit; index += 1) {
      fromM += laps[index].distanceM;
    }
    return { fromM, toM: fromM + laps[selectedSplit].distanceM };
  }, [selectedSplit, session]);

  const readout = useMemo(
    () => sampleReadout(samples, cursorIndex),
    [samples, cursorIndex],
  );

  const applyUpdated = useCallback(
    (updated: MovementSession, syncEditableFields = false) => {
      setSession((previous) =>
        previous
          ? {
              ...previous,
              ...updated,
              laps: previous.laps,
              events: previous.events,
              // Keep the resolved place only when it still belongs to the
              // session; otherwise let the places lookup resolve the new id
              // (or show "Unnamed place" after clearing).
              place:
                previous.place && previous.placeId === updated.placeId
                  ? previous.place
                  : null,
            }
          : previous,
      );
      // A status or place change must not wipe a note the owner is still
      // typing; only the note/label actions replace those fields.
      if (syncEditableFields) {
        setNote(updated.note);
        setRouteLabel(updated.routeLabel);
      }
    },
    [],
  );

  const saveNote = useCallback(async () => {
    if (!session) return;
    setBusy(true);
    setActionError(null);
    setStatusMessage(null);
    try {
      const updated = await api.updateSession(session.id, { note });
      applyUpdated(updated, true);
      setStatusMessage('Note saved.');
    } catch (err) {
      setActionError(err instanceof Error ? err.message : 'Could not save the note.');
    } finally {
      setBusy(false);
    }
  }, [api, applyUpdated, note, session]);

  const saveRouteLabel = useCallback(async () => {
    if (!session) return;
    setBusy(true);
    setActionError(null);
    setStatusMessage(null);
    try {
      const updated = await api.updateSession(session.id, {
        routeLabel: routeLabel.trim(),
      });
      applyUpdated(updated, true);
      setStatusMessage('Route label saved.');
    } catch (err) {
      setActionError(
        err instanceof Error ? err.message : 'Could not save the route label.',
      );
    } finally {
      setBusy(false);
    }
  }, [api, applyUpdated, routeLabel, session]);

  const changeStatus = useCallback(
    async (status: 'recorded' | 'dismissed') => {
      if (!session) return;
      setBusy(true);
      setActionError(null);
      setStatusMessage(null);
      try {
        const updated = await api.updateSession(session.id, { status });
        applyUpdated(updated);
        setStatusMessage(
          status === 'dismissed'
            ? 'Dismissed. This walk no longer counts in totals.'
            : 'Restored. This walk counts again.',
        );
      } catch (err) {
        setActionError(err instanceof Error ? err.message : 'Could not update this walk.');
      } finally {
        setBusy(false);
      }
    },
    [api, applyUpdated, session],
  );

  const changePlace = useCallback(
    async (placeId: string) => {
      if (!session) return;
      setBusy(true);
      setActionError(null);
      setStatusMessage(null);
      try {
        const updated = await api.updateSession(session.id, { placeId });
        applyUpdated(updated);
        setStatusMessage(placeId ? 'Place updated.' : 'Place cleared.');
      } catch (err) {
        setActionError(err instanceof Error ? err.message : 'Could not update the place.');
      } finally {
        setBusy(false);
      }
    },
    [api, applyUpdated, session],
  );

  const createPlace = useCallback(
    async (input: PlacePickerCreateInput) => {
      const { name, radiusM, kind } = input;
      const capturedPoint = pendingPlacePoint;
      const centre = capturedPoint ?? start;
      if (!session || !centre) return;
      const fromClickedPoint = capturedPoint !== null;
      setBusy(true);
      setActionError(null);
      setStatusMessage(null);
      try {
        // A retry after a failed assignment reuses the place that was already
        // created for these exact values/centre instead of duplicating it.
        const unassigned = unassignedPlaceRef.current;
        const reusable =
          unassigned &&
          unassigned.lat === centre.lat &&
          unassigned.lon === centre.lon &&
          unassigned.input.name === name &&
          unassigned.input.radiusM === radiusM &&
          unassigned.input.kind === kind
            ? unassigned.place
            : null;
        const created =
          reusable ??
          (await api.createPlace({
            name,
            lat: centre.lat,
            lon: centre.lon,
            radiusM,
            kind,
          }));
        if (!reusable) {
          setPlaces((previous) => [...previous, created]);
          unassignedPlaceRef.current = {
            place: created,
            input,
            lat: centre.lat,
            lon: centre.lon,
          };
        }
        const updated = await api.updateSession(session.id, { placeId: created.id });
        applyUpdated(updated);
        if (unassignedPlaceRef.current?.place.id === created.id) {
          unassignedPlaceRef.current = null;
        }
        // Clear only the point this creation captured: a newer click during
        // the awaits above must survive as the pending centre. Until the
        // assignment succeeds the point is retained, so a retry can never
        // fall back to the session start.
        setPendingPlacePoint((current) =>
          current &&
          capturedPoint &&
          current.lat === capturedPoint.lat &&
          current.lon === capturedPoint.lon
            ? null
            : current,
        );
        setStatusMessage(
          fromClickedPoint
            ? `Saved “${created.name}” from the clicked map point.`
            : `Saved “${created.name}” from this walk's start.`,
        );
      } catch (err) {
        setActionError(err instanceof Error ? err.message : 'Could not create that place.');
        // PlacePicker keeps the entered values only when onCreate rejects;
        // it renders no error of its own, so the alert above stays the one
        // shown to the user.
        throw err;
      } finally {
        setBusy(false);
      }
    },
    [api, applyUpdated, pendingPlacePoint, session, start],
  );

  const remove = useCallback(async () => {
    if (!session) return;
    setBusy(true);
    setActionError(null);
    try {
      await api.deleteSession(session.id);
      setDeleted(true);
    } catch (err) {
      setActionError(err instanceof Error ? err.message : 'Could not delete this walk.');
    } finally {
      setBusy(false);
      setConfirmDelete(false);
    }
  }, [api, session]);

  if (deleted) return <DeletedPanel />;
  if (missing) return <NotFoundPanel />;
  if (!sessionId) return <NotFoundPanel />;

  if (loading && !session) return <DetailSkeleton />;

  if (error) {
    return (
      <div role="alert" className="card p-6 text-center">
        <p className="text-sm font-semibold text-[var(--foreground)]">
          Could not load this walk
        </p>
        <p className="mt-1 break-words text-xs text-[var(--muted)]">{error}</p>
        <button
          type="button"
          className="btn-secondary mt-3 min-h-11 px-4 py-2 text-xs"
          onClick={() => void load()}
        >
          Try again
        </button>
      </div>
    );
  }

  if (!session) return <NotFoundPanel />;

  const date = localDate(session.startedAt, session.tzOffsetMin);
  const isRun = session.kind === 'run';
  const title = place?.name || session.routeLabel || 'Unnamed place';

  return (
    <div className="space-y-4 sm:space-y-5">
      <header className="card min-w-0 p-5">
        <div className="flex flex-wrap items-center gap-2 text-[11px] text-[var(--muted)]">
          <span className="rounded-full bg-potato-500/10 px-2 py-0.5 font-semibold uppercase tracking-wide text-potato-600">
            {KIND_LABELS[session.kind]}
          </span>
          <time dateTime={date}>{dayLabel(date)}</time>
          <span aria-hidden>·</span>
          <span>{timeOfDay(session.startedAt, session.tzOffsetMin)}</span>
          {session.status === 'candidate' && (
            <span className="rounded-full bg-amber-500/10 px-2 py-0.5 font-semibold text-amber-700">
              Unsure
            </span>
          )}
          {session.status === 'dismissed' && (
            <span className="rounded-full bg-slate-500/10 px-2 py-0.5 font-semibold text-slate-600">
              Dismissed
            </span>
          )}
        </div>
        <h1 className="mt-2 break-words text-2xl font-bold tracking-tight text-[var(--foreground)]">
          {title}
        </h1>

        {!session.placeId && (
          <button
            type="button"
            className="btn-primary mt-3 min-h-11 px-4 py-2 text-xs"
            onClick={focusPlacePicker}
          >
            Name this place
          </button>
        )}

        <dl
          data-testid="session-stats"
          className="mt-4 grid grid-cols-2 gap-3 sm:grid-cols-3"
        >
          <div className="min-w-0">
            <dt className="text-[10px] uppercase tracking-wide text-[var(--muted)]">
              Distance
            </dt>
            <dd className="mt-0.5 text-lg font-bold text-[var(--foreground)]">
              {distance(session.distanceM)}
            </dd>
          </div>
          <div className="min-w-0">
            <dt className="text-[10px] uppercase tracking-wide text-[var(--muted)]">
              Moving time
            </dt>
            <dd className="mt-0.5 text-lg font-bold text-[var(--foreground)]">
              {duration(session.movingS)}
            </dd>
          </div>
          <div className="min-w-0">
            <dt className="text-[10px] uppercase tracking-wide text-[var(--muted)]">
              Elapsed
            </dt>
            <dd className="mt-0.5 text-lg font-bold text-[var(--foreground)]">
              {duration(session.durationS)}
            </dd>
          </div>
          <div className="min-w-0">
            <dt className="text-[10px] uppercase tracking-wide text-[var(--muted)]">
              Ascent
            </dt>
            <dd className="mt-0.5 text-base font-semibold text-[var(--foreground)]">
              {elevation(session.ascentM)}
            </dd>
          </div>
          <div className="min-w-0">
            <dt className="text-[10px] uppercase tracking-wide text-[var(--muted)]">
              Moving pace
            </dt>
            <dd
              data-testid={isRun ? 'primary-pace' : 'secondary-pace'}
              className={
                isRun
                  ? 'mt-0.5 text-lg font-bold text-potato-600'
                  : 'mt-0.5 text-sm font-medium text-[var(--muted)]'
              }
            >
              {pace(session.avgPaceSecKm)}
            </dd>
          </div>
        </dl>

        {session.status === 'candidate' && (
          <p className="mt-3 text-[11px] text-[var(--muted)]">
            This automatic detection is unconfirmed, so it is not included in totals.
          </p>
        )}
      </header>

      {statusMessage && (
        <p
          role="status"
          className="rounded-xl border border-emerald-500/20 bg-emerald-500/5 px-3 py-2 text-xs text-emerald-800"
        >
          {statusMessage}
        </p>
      )}

      {actionError && (
        <div role="alert" className="card p-3 text-center">
          <p className="text-sm font-semibold text-[var(--foreground)]">
            Could not update this walk
          </p>
          <p className="mt-1 break-words text-xs text-[var(--muted)]">{actionError}</p>
        </div>
      )}

      {ancillaryError && (
        <div role="alert" className="card p-3 text-center">
          <p className="text-xs text-[var(--muted)]">{ancillaryError}</p>
        </div>
      )}

      <div ref={mapSectionRef} data-testid="map-section" className="min-w-0">
        <MovementMap
          route={route}
          styleUrl={styleUrl}
          coreBaseUrl={serverUrl}
          samples={samples}
          cursorIndex={cursorIndex}
          chevrons
          highlightRange={highlightRange}
          onSampleSelect={handleSampleSelect}
          onMapClick={handleMapClick}
          follow={follow}
          onFollowChange={setFollow}
        />
        {/* The map popup is supplementary; this line is its text equivalent. */}
        <p
          data-testid="sample-readout"
          aria-live="polite"
          className="mt-2 px-1 text-[11px] tabular-nums text-[var(--muted)]"
        >
          {readout}
        </p>
      </div>

      <div className="card min-w-0 p-3">
        <div
          className="flex flex-wrap items-center gap-2"
          role="group"
          aria-label="Chart controls"
          data-testid="replay-controls"
        >
          <div className="flex flex-wrap gap-1" role="group" aria-label="Chart metric">
            <button
              type="button"
              aria-pressed={metric === 'speed'}
              onClick={() => setMetric('speed')}
              className={`btn-secondary min-h-9 px-3 py-1.5 text-xs ${
                metric === 'speed' ? 'bg-potato-500/15 text-potato-600' : ''
              }`}
            >
              Speed
            </button>
            <button
              type="button"
              aria-pressed={metric === 'elevation'}
              onClick={() => setMetric('elevation')}
              className={`btn-secondary min-h-9 px-3 py-1.5 text-xs ${
                metric === 'elevation' ? 'bg-potato-500/15 text-potato-600' : ''
              }`}
            >
              Elevation
            </button>
          </div>
          <button
            type="button"
            aria-pressed={playing}
            onClick={togglePlayback}
            className="btn-secondary min-h-9 px-3 py-1.5 text-xs"
          >
            {playing ? 'Pause' : 'Play'}
          </button>
          <div className="flex items-center gap-2">
            <label
              htmlFor="replay-rate"
              className="text-[10px] font-semibold uppercase tracking-wide text-[var(--muted)]"
            >
              Replay rate
            </label>
            <select
              id="replay-rate"
              value={rate}
              disabled={samples.length < 2}
              onChange={(event) => handleRateChange(event.target.value)}
              className="input-field min-h-9 w-auto"
            >
              <option value={1}>1×</option>
              <option value={2}>2×</option>
              <option value={5}>5×</option>
              <option value={10}>10×</option>
            </select>
          </div>
          <button
            type="button"
            aria-pressed={follow}
            onClick={() => setFollow((current) => !current)}
            className="btn-secondary min-h-9 px-3 py-1.5 text-xs"
          >
            Follow
          </button>
          {samples.length > 0 && (
            <>
              <label htmlFor="replay-position" className="sr-only">
                Replay position
              </label>
              <input
                id="replay-position"
                type="range"
                min={0}
                max={samples.length - 1}
                step={1}
                value={cursorIndex ?? 0}
                disabled={samples.length < 2}
                onChange={(event) => handleScrub(Number(event.target.value))}
                className="min-h-9 min-w-0 flex-1 accent-potato-500"
              />
            </>
          )}
        </div>
      </div>

      <SessionChart
        samples={samples}
        events={session.events}
        cursorIndex={cursorIndex}
        onCursor={handleCursor}
        metric={metric}
      />

      <SplitsTable
        laps={session.laps}
        kind={session.kind}
        selectedIdx={selectedSplit}
        onSelect={handleSplitSelect}
      />

      <section className="card min-w-0 p-4" aria-label="Session details">
        <h2 className="text-sm font-semibold text-[var(--foreground)]">Details</h2>

        <div className="mt-3">
          <label
            htmlFor="session-note"
            className="block text-[10px] font-semibold uppercase tracking-wide text-[var(--muted)]"
          >
            Note
          </label>
          <textarea
            id="session-note"
            aria-label="Note"
            value={note}
            maxLength={NOTE_MAX}
            rows={3}
            disabled={busy}
            onChange={(event) => setNote(event.target.value)}
            className="input-field mt-1 min-h-24 resize-y"
            placeholder="How did it feel?"
          />
          <div className="mt-2 flex flex-wrap items-center justify-between gap-2">
            <span className="text-[10px] text-[var(--muted)]">
              {note.length}/{NOTE_MAX}
            </span>
            <button
              type="button"
              className="btn-secondary min-h-11 px-4 py-2 text-xs"
              disabled={busy}
              onClick={() => void saveNote()}
            >
              Save note
            </button>
          </div>
        </div>

        <div className="mt-4">
          <label
            htmlFor="session-route-label"
            className="block text-[10px] font-semibold uppercase tracking-wide text-[var(--muted)]"
          >
            Route label
          </label>
          <div className="mt-1 flex flex-wrap gap-2">
            <input
              id="session-route-label"
              aria-label="Route label"
              value={routeLabel}
              maxLength={80}
              disabled={busy}
              onChange={(event) => setRouteLabel(event.target.value)}
              placeholder="e.g. Morning loop"
              className="input-field min-h-11 min-w-0 flex-1"
            />
            <button
              type="button"
              className="btn-secondary min-h-11 px-4 py-2 text-xs"
              disabled={busy}
              onClick={() => void saveRouteLabel()}
            >
              Save label
            </button>
          </div>
        </div>

        <div className="mt-4">
          <h3 className="text-sm font-semibold text-[var(--foreground)]">Place</h3>
          <PlacePicker
            id="session-place-picker"
            pickerRef={placePickerRef}
            nameInputRef={placeNameRef}
            places={places}
            value={session.placeId}
            start={start}
            centreOverride={pendingPlacePoint}
            busy={busy}
            onSelect={(placeId) => void changePlace(placeId)}
            onCreate={createPlace}
          />
        </div>
      </section>

      {confirmDelete ? (
        <div
          ref={deleteDialogRef}
          role="alertdialog"
          aria-labelledby="delete-session-title"
          tabIndex={-1}
          className="card border-red-500/30 p-4"
        >
          <h2
            id="delete-session-title"
            className="text-sm font-bold text-[var(--foreground)]"
          >
            Delete this walk permanently?
          </h2>
          <p className="mt-1 text-xs text-[var(--muted)]">
            The route, samples, splits, and any raw import file are removed. This
            cannot be undone.
          </p>
          <div className="mt-3 flex flex-wrap gap-2">
            <button
              type="button"
              className="btn-primary min-h-11 px-4 py-2 text-xs"
              disabled={busy}
              onClick={() => void remove()}
            >
              Delete permanently
            </button>
            <button
              type="button"
              className="btn-secondary min-h-11 px-4 py-2 text-xs"
              disabled={busy}
              onClick={() => setConfirmDelete(false)}
            >
              Cancel
            </button>
          </div>
        </div>
      ) : (
        <div className="flex flex-wrap gap-2">
          <button
            type="button"
            className="btn-secondary min-h-11 px-4 py-2 text-xs"
            disabled={busy}
            onClick={() =>
              void changeStatus(
                session.status === 'dismissed' ? 'recorded' : 'dismissed',
              )
            }
          >
            {session.status === 'dismissed'
              ? 'Restore this walk'
              : 'Dismiss this walk'}
          </button>
          <button
            type="button"
            ref={deleteTriggerRef}
            className="btn-secondary min-h-11 px-4 py-2 text-xs text-red-700"
            disabled={busy}
            onClick={() => setConfirmDelete(true)}
          >
            Delete this walk
          </button>
        </div>
      )}
    </div>
  );
}
