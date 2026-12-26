'use client';

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useCore } from '@/components/providers/CoreProvider';
import { MovementApi } from '@/modules/movement/lib/api';
import type { PlannedRoute } from '@/modules/movement/lib/types';
import { DEFAULT_MAP_STYLE_URL } from './MovementMap';
import { RouteGuide } from './plan/RouteGuide';
import { RoutePlanner } from './plan/RoutePlanner';

export interface PlanViewProps {
  /** Empty in tests to force the planner map's plain-grid fallback. */
  mapStyleUrl?: string;
  /** Notified when the saved routes change, so the shell can refresh its badge. */
  onRoutesChange?: (count: number) => void;
}

function errorText(error: unknown): string {
  return error instanceof Error && error.message.trim()
    ? error.message
    : 'Could not load your saved routes.';
}

/** Movement → Plan: saved routes, route building, and full-screen guidance. */
export function PlanView({ mapStyleUrl, onRoutesChange }: PlanViewProps) {
  const { client, serverUrl } = useCore();
  const api = useMemo(() => new MovementApi(client), [client]);
  const [routes, setRoutes] = useState<PlannedRoute[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [guideRoute, setGuideRoute] = useState<PlannedRoute | null>(null);
  const [fallbackCenter, setFallbackCenter] = useState<[number, number] | null>(null);
  const fallbackAttempted = useRef(false);
  const requestRef = useRef(0);

  const routesChangeRef = useRef(onRoutesChange);
  const lastCountRef = useRef(routes.length);
  useEffect(() => {
    routesChangeRef.current = onRoutesChange;
  }, [onRoutesChange]);
  useEffect(() => {
    const count = routes.length;
    if (count === lastCountRef.current) return;
    lastCountRef.current = count;
    routesChangeRef.current?.(count);
  }, [routes]);

  const loadRoutes = useCallback(async () => {
    const request = requestRef.current + 1;
    requestRef.current = request;
    setLoading(true);
    setError(null);
    try {
      const next = await api.listRoutes();
      if (request === requestRef.current) setRoutes(next);
    } catch (loadError) {
      if (request === requestRef.current) setError(errorText(loadError));
    } finally {
      if (request === requestRef.current) setLoading(false);
    }
  }, [api]);

  useEffect(() => {
    void loadRoutes();
    return () => {
      requestRef.current += 1;
    };
  }, [loadRoutes]);

  // First visit with no saved route: start the planner where the owner last
  // walked instead of over the ocean at [0, 0]. Best effort only; the map
  // still works if the core is offline.
  useEffect(() => {
    if (loading || routes.length > 0 || fallbackAttempted.current) return;
    fallbackAttempted.current = true;
    let cancelled = false;
    void (async () => {
      try {
        const recent = await api.listSessions({ limit: 1, status: 'recorded' });
        const sessionId = recent[0]?.id;
        if (!sessionId) return;
        const route = await api.routeGeoJson(sessionId);
        const line = route.features.find(
          (feature) => feature.geometry.type === 'LineString',
        );
        if (cancelled || !line || line.geometry.type !== 'LineString') return;
        const [lon, lat] = line.geometry.coordinates[0];
        if (Number.isFinite(lon) && Number.isFinite(lat)) {
          setFallbackCenter([lon, lat]);
        }
      } catch {
        // The planner keeps its neutral default when there is no hint.
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [api, loading, routes.length]);

  const plannerCenter = useMemo<[number, number] | undefined>(() => {
    const first = routes[0]?.geometry.coordinates[0];
    if (first && Number.isFinite(first[0]) && Number.isFinite(first[1])) {
      return [first[0], first[1]];
    }
    return fallbackCenter ?? undefined;
  }, [routes, fallbackCenter]);

  if (guideRoute) {
    return (
      <RouteGuide
        key={guideRoute.id}
        api={api}
        route={guideRoute}
        mapStyleUrl={mapStyleUrl ?? DEFAULT_MAP_STYLE_URL}
        coreBaseUrl={serverUrl}
        saved={routes.some((route) => route.id === guideRoute.id)}
        onExit={() => setGuideRoute(null)}
      />
    );
  }

  return (
    <section className="flex min-w-0 flex-col gap-5" aria-label="Movement plan">
      <div>
        <h1 className="text-2xl font-bold tracking-tight text-[var(--foreground)]">
          Plan
        </h1>
        <p className="mt-1 text-sm text-[var(--muted)]">
          Shape a walk, save it, and follow the route with live guidance.
        </p>
      </div>

      {loading ? (
        <div data-testid="plan-loading" role="status" className="card p-4">
          <p className="text-sm font-semibold text-[var(--foreground)]">Loading saved routes…</p>
          <div className="mt-3 h-12 animate-pulse rounded-xl bg-[var(--card-border)]" />
        </div>
      ) : error ? (
        <div role="alert" className="card border-red-500/30 p-4">
          <h2 className="text-sm font-bold text-[var(--foreground)]">
            Could not load saved routes
          </h2>
          <p className="mt-1 text-xs text-[var(--muted)]">{error}</p>
          <button
            type="button"
            className="btn-secondary mt-3 min-h-11 px-4 py-2 text-xs"
            onClick={() => void loadRoutes()}
          >
            Retry
          </button>
        </div>
      ) : (
        <RoutePlanner
          api={api}
          routes={routes}
          mapStyleUrl={mapStyleUrl ?? DEFAULT_MAP_STYLE_URL}
          coreBaseUrl={serverUrl}
          onSaved={(created) => setRoutes((previous) => [
            created,
            ...previous.filter((route) => route.id !== created.id),
          ])}
          onRenamed={(updated) => setRoutes((previous) =>
            previous.map((route) => route.id === updated.id ? updated : route),
          )}
          onDeleted={(id) => setRoutes((previous) =>
            previous.filter((route) => route.id !== id),
          )}
          onGuide={setGuideRoute}
          initialCenter={plannerCenter}
        />
      )}
    </section>
  );
}
