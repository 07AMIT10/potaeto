'use client';

import {
  useEffect,
  useMemo,
  useState,
  type FormEvent,
} from 'react';
import type { MovementApi } from '@/modules/movement/lib/api';
import { distance, duration } from '@/modules/movement/lib/format';
import { straightLineRoute } from '@/modules/movement/lib/geo';
import type {
  PlannedRoute,
  RoutePlanResult,
  RouteWaypoint,
} from '@/modules/movement/lib/types';
import { PlannerMapCanvas } from './PlannerMapCanvas';
import { RouteThumb } from './RouteThumb';

const MAX_WAYPOINTS = 25;
const PLAN_DEBOUNCE_MS = 400;
const MAX_NAME_LENGTH = 80;

type PlanStatus = 'idle' | 'loading' | 'snapped' | 'fallback';
type DisplayPlan = Pick<
  RoutePlanResult,
  'geometry' | 'distanceM' | 'durationS' | 'steps'
>;

export interface RoutePlannerProps {
  api: MovementApi;
  routes: PlannedRoute[];
  mapStyleUrl: string;
  coreBaseUrl?: string;
  onSaved: (route: PlannedRoute) => void;
  onRenamed: (route: PlannedRoute) => void;
  onDeleted: (id: string) => void;
  onGuide: (route: PlannedRoute) => void;
  /** Center the empty planner on the owner's last walk or saved route. */
  initialCenter?: [number, number];
}

function defaultRouteName(): string {
  const date = new Intl.DateTimeFormat('en-GB', {
    day: 'numeric',
    month: 'short',
  }).format(new Date());
  return `Walk · ${date}`;
}

function errorText(error: unknown, fallback: string): string {
  return error instanceof Error && error.message.trim() ? error.message : fallback;
}

function validWaypoint(lat: number, lon: number): boolean {
  return (
    Number.isFinite(lat) && Number.isFinite(lon) &&
    lat >= -90 && lat <= 90 && lon >= -180 && lon <= 180
  );
}

/** Build, save, rename, delete, and launch planned walking routes. */
export function RoutePlanner({
  api,
  routes,
  mapStyleUrl,
  coreBaseUrl,
  onSaved,
  onRenamed,
  onDeleted,
  onGuide,
  initialCenter,
}: RoutePlannerProps) {
  const [waypoints, setWaypoints] = useState<RouteWaypoint[]>([]);
  const [selectedIndex, setSelectedIndex] = useState<number | null>(null);
  const [name, setName] = useState(defaultRouteName);
  const [plan, setPlan] = useState<DisplayPlan | null>(null);
  const [planStatus, setPlanStatus] = useState<PlanStatus>('idle');
  const [planError, setPlanError] = useState<string | null>(null);
  const [limitReached, setLimitReached] = useState(false);
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [saveMessage, setSaveMessage] = useState<string | null>(null);
  const [editingId, setEditingId] = useState<string | null>(null);
  const [renameValue, setRenameValue] = useState('');
  const [renaming, setRenaming] = useState(false);
  const [deleteTarget, setDeleteTarget] = useState<PlannedRoute | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [listError, setListError] = useState<string | null>(null);
  const [listMessage, setListMessage] = useState<string | null>(null);

  const uniqueWaypoints = useMemo(() => {
    const unique: RouteWaypoint[] = [];
    for (const waypoint of waypoints) {
      const previous = unique[unique.length - 1];
      if (
        !previous ||
        previous.lat !== waypoint.lat ||
        previous.lon !== waypoint.lon
      ) {
        unique.push(waypoint);
      }
    }
    return unique;
  }, [waypoints]);

  useEffect(() => {
    setPlan(null);
    setPlanError(null);
    setSaveMessage(null);
    if (uniqueWaypoints.length < 2) {
      setPlanStatus('idle');
      return;
    }

    const controller = new AbortController();
    setPlanStatus('loading');
    const timer = setTimeout(() => {
      void api.planRoute(
        { profile: 'foot', waypoints: uniqueWaypoints },
        controller.signal,
      )
        .then((result) => {
          if (controller.signal.aborted) return;
          setPlan(result);
          setPlanStatus('snapped');
        })
        .catch((error: unknown) => {
          if (controller.signal.aborted) return;
          setPlan(straightLineRoute(uniqueWaypoints));
          setPlanStatus('fallback');
          setPlanError(errorText(error, 'The routing service is unavailable.'));
        });
    }, PLAN_DEBOUNCE_MS);

    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [api, uniqueWaypoints]);

  useEffect(() => {
    if (!deleteTarget) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && !deleting) setDeleteTarget(null);
    };
    document.addEventListener('keydown', onKeyDown);
    return () => document.removeEventListener('keydown', onKeyDown);
  }, [deleteTarget, deleting]);

  const displayPlan = useMemo<DisplayPlan | null>(
    () => planStatus === 'loading'
      ? straightLineRoute(uniqueWaypoints)
      : plan,
    [planStatus, plan, uniqueWaypoints],
  );
  const canSave =
    uniqueWaypoints.length >= 2 &&
    plan !== null &&
    (planStatus === 'snapped' || planStatus === 'fallback') &&
    name.trim().length > 0 &&
    !saving;

  const addWaypoint = (lat: number, lon: number) => {
    if (!validWaypoint(lat, lon)) return;
    if (waypoints.length >= MAX_WAYPOINTS) {
      setLimitReached(true);
      return;
    }
    setLimitReached(false);
    setWaypoints((previous) => [...previous, { lat, lon }]);
    setSelectedIndex(waypoints.length);
  };

  const moveWaypoint = (index: number, lat: number, lon: number) => {
    if (!validWaypoint(lat, lon)) return;
    setWaypoints((previous) => previous.map((waypoint, pointIndex) =>
      pointIndex === index ? { lat, lon } : waypoint,
    ));
    setSelectedIndex(index);
  };

  const undo = () => {
    setWaypoints((previous) => previous.slice(0, -1));
    setSelectedIndex((current) =>
      current !== null && current >= waypoints.length - 1 ? null : current,
    );
    setLimitReached(false);
  };

  const clear = () => {
    setWaypoints([]);
    setSelectedIndex(null);
    setLimitReached(false);
  };

  const save = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!canSave || !plan) return;
    setSaving(true);
    setSaveError(null);
    setSaveMessage(null);
    try {
      const created = await api.createRoute({
        name: name.trim(),
        profile: 'foot',
        waypoints: uniqueWaypoints,
        geometry: plan.geometry,
        steps: plan.steps,
        distanceM: plan.distanceM,
        durationS: plan.durationS,
      });
      onSaved(created);
      setSaveMessage('Route saved.');
    } catch (error) {
      setSaveError(errorText(error, 'Could not save this route.'));
    } finally {
      setSaving(false);
    }
  };

  const startRename = (route: PlannedRoute) => {
    setEditingId(route.id);
    setRenameValue(route.name);
    setListError(null);
    setListMessage(null);
  };

  const rename = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!editingId || !renameValue.trim() || renaming) return;
    setRenaming(true);
    setListError(null);
    try {
      const updated = await api.renameRoute(editingId, renameValue.trim());
      onRenamed(updated);
      setEditingId(null);
      setListMessage('Route renamed.');
    } catch (error) {
      setListError(errorText(error, 'Could not rename this route.'));
    } finally {
      setRenaming(false);
    }
  };

  const remove = async () => {
    if (!deleteTarget || deleting) return;
    setDeleting(true);
    setListError(null);
    try {
      await api.deleteRoute(deleteTarget.id);
      onDeleted(deleteTarget.id);
      setDeleteTarget(null);
      setListMessage('Route deleted.');
    } catch (error) {
      setListError(errorText(error, 'Could not delete this route.'));
    } finally {
      setDeleting(false);
    }
  };

  return (
    <div className="flex min-w-0 flex-col gap-5">
      <section className="flex min-w-0 flex-col gap-3" aria-labelledby="route-builder-title">
        <div className="flex flex-wrap items-end justify-between gap-2">
          <div>
            <h2 id="route-builder-title" className="text-base font-semibold text-[var(--foreground)]">
              Build a route
            </h2>
            <p className="mt-1 text-xs text-[var(--muted)]">
              Tap the map to add your start, then your destination. Add up to 25 points.
            </p>
          </div>
          <div className="flex gap-2">
            <button
              type="button"
              className="btn-secondary min-h-11 px-4 py-2 text-xs"
              disabled={waypoints.length === 0}
              onClick={undo}
            >
              Undo
            </button>
            <button
              type="button"
              className="btn-secondary min-h-11 px-4 py-2 text-xs"
              disabled={waypoints.length === 0}
              onClick={clear}
            >
              Clear
            </button>
          </div>
        </div>

        <PlannerMapCanvas
          styleUrl={mapStyleUrl}
          coreBaseUrl={coreBaseUrl}
          waypoints={waypoints}
          geometry={displayPlan?.geometry.coordinates ?? []}
          selectedIndex={selectedIndex}
          onMapClick={addWaypoint}
          onMarkerMove={moveWaypoint}
          onMarkerSelect={setSelectedIndex}
          initialCenter={initialCenter}
        />

        <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
          <span className="text-[var(--muted)]">{waypoints.length}/{MAX_WAYPOINTS} points</span>
          {selectedIndex !== null && waypoints[selectedIndex] && (
            <span role="status" className="text-[var(--muted)]">
              Waypoint {selectedIndex + 1} selected. Drag it on the map to adjust.
            </span>
          )}
        </div>
        {limitReached && (
          <p role="status" className="text-xs text-amber-700">
            The 25-point limit has been reached. Undo or clear a point to add another.
          </p>
        )}
        {uniqueWaypoints.length < 2 && (
          <p className="text-xs text-[var(--muted)]">
            Add at least two different points to plan a route.
          </p>
        )}

        {displayPlan && uniqueWaypoints.length >= 2 && (
          <div className="card flex flex-wrap items-center justify-between gap-3 p-3">
            <dl className="flex gap-5">
              <div>
                <dt className="text-[10px] uppercase tracking-wide text-[var(--muted)]">Distance</dt>
                <dd className="mt-0.5 text-lg font-bold text-[var(--foreground)]">
                  {distance(displayPlan.distanceM)}
                </dd>
              </div>
              <div>
                <dt className="text-[10px] uppercase tracking-wide text-[var(--muted)]">Walk time</dt>
                <dd className="mt-0.5 text-lg font-bold text-[var(--foreground)]">
                  {duration(displayPlan.durationS)}
                </dd>
              </div>
            </dl>
            <span
              role="status"
              className={`rounded-full border px-3 py-1 text-[11px] font-semibold ${
                planStatus === 'fallback'
                  ? 'border-amber-500/40 bg-amber-500/10 text-amber-800'
                  : 'border-potato-500 text-potato-600'
              }`}
            >
              {planStatus === 'loading'
                ? 'Planning…'
                : planStatus === 'fallback'
                  ? 'Direct line (router unavailable)'
                  : 'Snapped'}
            </span>
          </div>
        )}
        {planError && (
          <p className="text-[11px] text-[var(--muted)]">
            {planError} Showing a direct line instead.
          </p>
        )}

        <form className="card flex flex-wrap items-end gap-2 p-3" onSubmit={save}>
          <div className="min-w-0 flex-1">
            <label
              htmlFor="route-name"
              className="block text-[10px] font-semibold uppercase tracking-wide text-[var(--muted)]"
            >
              Route name
            </label>
            <input
              id="route-name"
              className="input-field mt-1 min-h-11 w-full"
              value={name}
              maxLength={MAX_NAME_LENGTH}
              disabled={saving}
              onChange={(event) => setName(event.target.value)}
            />
          </div>
          <button
            type="submit"
            className="btn-primary min-h-11 px-4 py-2 text-xs"
            disabled={!canSave}
          >
            {saving ? 'Saving…' : 'Save route'}
          </button>
        </form>
        {saveError && <p role="alert" className="text-xs text-red-600">{saveError}</p>}
        {saveMessage && <p role="status" className="text-xs text-emerald-700">{saveMessage}</p>}
      </section>

      <section className="flex min-w-0 flex-col gap-3" aria-labelledby="saved-routes-title">
        <h2 id="saved-routes-title" className="text-base font-semibold text-[var(--foreground)]">
          Saved routes
        </h2>
        {routes.length === 0 ? (
          <p className="card p-4 text-xs text-[var(--muted)]">No saved routes yet.</p>
        ) : (
          <ul className="flex flex-col gap-2">
            {routes.map((route) => (
              <li key={route.id} className="card flex min-w-0 flex-wrap items-center gap-3 p-3">
                <RouteThumb geometry={route.geometry} />
                <div className="min-w-0 flex-1">
                  {editingId === route.id ? (
                    <form className="flex flex-wrap items-center gap-2" onSubmit={rename}>
                      <label htmlFor={`rename-${route.id}`} className="sr-only">
                        New name for {route.name}
                      </label>
                      <input
                        id={`rename-${route.id}`}
                        aria-label={`New name for ${route.name}`}
                        className="input-field min-h-11 min-w-0 flex-1"
                        value={renameValue}
                        maxLength={MAX_NAME_LENGTH}
                        disabled={renaming}
                        onChange={(event) => setRenameValue(event.target.value)}
                      />
                      <button
                        type="submit"
                        className="btn-primary min-h-11 px-3 py-1.5 text-xs"
                        disabled={!renameValue.trim() || renaming}
                      >
                        Save name
                      </button>
                      <button
                        type="button"
                        className="btn-secondary min-h-11 px-3 py-1.5 text-xs"
                        disabled={renaming}
                        onClick={() => setEditingId(null)}
                      >
                        Cancel
                      </button>
                    </form>
                  ) : (
                    <>
                      <h3 className="truncate text-sm font-semibold text-[var(--foreground)]">
                        {route.name}
                      </h3>
                      <p className="mt-0.5 text-xs text-[var(--muted)]">
                        {distance(route.distanceM)} · {duration(route.durationS)}
                      </p>
                    </>
                  )}
                </div>
                <div className="flex flex-wrap gap-2">
                  <button
                    type="button"
                    className="btn-primary min-h-11 px-3 py-1.5 text-xs"
                    aria-label={`Walk this: ${route.name}`}
                    onClick={() => onGuide(route)}
                  >
                    Walk this
                  </button>
                  <button
                    type="button"
                    className="btn-secondary min-h-11 px-3 py-1.5 text-xs"
                    aria-label={`Rename ${route.name}`}
                    disabled={renaming}
                    onClick={() => startRename(route)}
                  >
                    Rename
                  </button>
                  <button
                    type="button"
                    className="btn-secondary min-h-11 px-3 py-1.5 text-xs text-red-700"
                    aria-label={`Delete ${route.name}`}
                    disabled={renaming}
                    onClick={() => {
                      setDeleteTarget(route);
                      setListError(null);
                    }}
                  >
                    Delete
                  </button>
                </div>
              </li>
            ))}
          </ul>
        )}
        {listError && <p role="alert" className="text-xs text-red-600">{listError}</p>}
        {listMessage && <p role="status" className="text-xs text-emerald-700">{listMessage}</p>}
      </section>

      {deleteTarget && (
        <section
          role="alertdialog"
          aria-labelledby="delete-route-title"
          aria-describedby="delete-route-description"
          className="card border-red-500/30 p-4"
        >
          <h2 id="delete-route-title" className="text-sm font-bold text-[var(--foreground)]">
            Delete this route permanently?
          </h2>
          <p id="delete-route-description" className="mt-1 text-xs text-[var(--muted)]">
            “{deleteTarget.name}” and its planned line will be removed. This cannot be undone.
          </p>
          {listError && <p role="alert" className="mt-2 text-xs text-red-600">{listError}</p>}
          <div className="mt-3 flex flex-wrap gap-2">
            <button
              type="button"
              className="btn-primary min-h-11 px-4 py-2 text-xs"
              disabled={deleting}
              onClick={() => void remove()}
            >
              {deleting ? 'Deleting…' : 'Delete route'}
            </button>
            <button
              type="button"
              autoFocus
              className="btn-secondary min-h-11 px-4 py-2 text-xs"
              disabled={deleting}
              onClick={() => setDeleteTarget(null)}
            >
              Cancel
            </button>
          </div>
        </section>
      )}
    </div>
  );
}
