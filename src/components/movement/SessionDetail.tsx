'use client';

import Link from 'next/link';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useCore } from '@/components/providers/CoreProvider';
import { CoreError } from '@/lib/core/client';
import { MovementApi } from '@/lib/movement/api';
import { distance, duration, localDate, pace } from '@/lib/movement/format';
import type {
  MovementKind,
  MovementPlace,
  MovementRoute,
  MovementSample,
  MovementSession,
  MovementSessionDetail,
} from '@/lib/movement/types';
import { MovementMap, DEFAULT_MAP_STYLE_URL } from './MovementMap';
import { PlacePicker } from './PlacePicker';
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

  const requestRef = useRef(0);
  const cursorFrameRef = useRef(0);
  const placePickerRef = useRef<HTMLDivElement | null>(null);
  const placeNameRef = useRef<HTMLInputElement | null>(null);
  const deleteDialogRef = useRef<HTMLDivElement | null>(null);
  const deleteTriggerRef = useRef<HTMLButtonElement | null>(null);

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
      setCursorIndex(index);
    });
  }, []);

  useEffect(() => {
    return () => {
      if (cursorFrameRef.current) cancelAnimationFrame(cursorFrameRef.current);
    };
  }, []);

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

    const [routeResult, samplesResult, placesResult] = await Promise.allSettled([
      api.routeGeoJson(sessionId),
      api.samples(sessionId, { maxPoints: 3000 }),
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
  }, [api, sessionId]);

  useEffect(() => {
    void load();
    return () => {
      requestRef.current += 1;
    };
  }, [load]);

  const start = useMemo(() => startOfRoute(route, samples), [route, samples]);
  const place = session?.place ?? places.find((entry) => entry.id === session?.placeId) ?? null;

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
    async (name: string) => {
      if (!session || !start) return;
      setBusy(true);
      setActionError(null);
      setStatusMessage(null);
      try {
        const created = await api.createPlace({
          name,
          lat: start.lat,
          lon: start.lon,
        });
        setPlaces((previous) => [...previous, created]);
        const updated = await api.updateSession(session.id, { placeId: created.id });
        applyUpdated(updated);
        setStatusMessage(`Saved “${created.name}” from this walk's start.`);
      } catch (err) {
        setActionError(err instanceof Error ? err.message : 'Could not create that place.');
      } finally {
        setBusy(false);
      }
    },
    [api, applyUpdated, session, start],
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

      <MovementMap
        route={route}
        styleUrl={styleUrl}
        coreBaseUrl={serverUrl}
        samples={samples}
        cursorIndex={cursorIndex}
      />

      <SessionChart
        samples={samples}
        cursorIndex={cursorIndex}
        onCursor={handleCursor}
      />

      <SplitsTable laps={session.laps} kind={session.kind} />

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
