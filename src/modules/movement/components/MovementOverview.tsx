'use client';

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useCore } from '@/components/providers/CoreProvider';
import { MovementApi } from '@/modules/movement/lib/api';
import type { MovementBulkRoutes } from '@/modules/movement/lib/types';
import { MovementMap, DEFAULT_MAP_STYLE_URL } from './MovementMap';

export interface MovementOverviewProps {
  /**
   * Same-origin map style URL. `''` forces the tested plain-grid fallback;
   * omitted uses `NEXT_PUBLIC_MOVEMENT_MAP_STYLE` or `/map/style.json`.
   */
  mapStyleUrl?: string;
}

type OverviewMode = 'lines' | 'heatmap';

const MODE_BUTTONS: Array<{ id: OverviewMode; label: string }> = [
  { id: 'lines', label: 'Lines' },
  { id: 'heatmap', label: 'Heatmap' },
];

/**
 * Every recorded route on one map: the bulk routes payload drawn as lines, or
 * as a density heatmap derived from the same coordinates. Loading, empty, and
 * failure states are explicit notes — never a blank or guessed map. The map
 * is the shared `MovementMap`, so the terrain toggle works here exactly as it
 * does on a session page.
 */
export function MovementOverview({ mapStyleUrl }: MovementOverviewProps = {}) {
  const { client, serverUrl } = useCore();
  const api = useMemo(() => new MovementApi(client), [client]);
  const styleUrl = mapStyleUrl ?? DEFAULT_MAP_STYLE_URL;

  const [bulk, setBulk] = useState<MovementBulkRoutes | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [mode, setMode] = useState<OverviewMode>('lines');
  // Only the newest load may write state; unmount invalidates in-flight work.
  const requestRef = useRef(0);

  const load = useCallback(async () => {
    const requestId = requestRef.current + 1;
    requestRef.current = requestId;
    setLoading(true);
    setError(null);
    try {
      const routes = await api.routesGeoJson({ status: 'recorded' });
      if (requestId !== requestRef.current) return;
      setBulk(routes);
    } catch (err) {
      if (requestId !== requestRef.current) return;
      setBulk(null);
      setError(err instanceof Error ? err.message : 'Could not load your routes.');
    } finally {
      if (requestId === requestRef.current) setLoading(false);
    }
  }, [api]);

  useEffect(() => {
    void load();
    return () => {
      requestRef.current += 1;
    };
  }, [load]);

  const empty = !loading && !error && bulk !== null && bulk.sessionCount === 0;

  return (
    <section
      className="flex min-w-0 flex-col gap-3"
      aria-label="Movement overview"
      aria-busy={loading}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="text-sm font-semibold text-[var(--foreground)]">All routes</h2>
        <div className="flex flex-wrap gap-2" role="group" aria-label="Overview mode">
          {MODE_BUTTONS.map((entry) => {
            const active = mode === entry.id;
            return (
              <button
                key={entry.id}
                type="button"
                aria-pressed={active}
                className={`min-h-11 rounded-xl border px-3 py-2 text-xs font-semibold transition-all ${
                  active
                    ? 'border-potato-500 bg-potato-500 text-white shadow-sm'
                    : 'border-[var(--card-border)] bg-[var(--card)] text-[var(--muted)] hover:text-[var(--foreground)]'
                }`}
                onClick={() => setMode(entry.id)}
              >
                {entry.label}
              </button>
            );
          })}
        </div>
      </div>

      {loading && (
        <div
          data-testid="overview-loading"
          className="card h-52 animate-pulse sm:h-72"
          aria-busy="true"
        >
          <span className="sr-only">Loading your routes…</span>
        </div>
      )}

      {!loading && error && (
        <div className="card p-4 text-center" role="alert">
          <p className="text-sm font-semibold text-[var(--foreground)]">
            Your routes could not load
          </p>
          <p className="mt-1 break-words text-xs text-[var(--muted)]">{error}</p>
          <button
            type="button"
            className="btn-secondary mt-3 px-4 py-2 text-xs"
            onClick={() => void load()}
          >
            Try again
          </button>
        </div>
      )}

      {empty && (
        <div className="card p-6 text-center">
          <h3 className="text-sm font-semibold text-[var(--foreground)]">
            No recorded routes yet.
          </h3>
          <p className="mx-auto mt-1 max-w-sm text-xs text-[var(--muted)]">
            Record a walk and it will appear here alongside every other route
            you have recorded.
          </p>
        </div>
      )}

      {!loading && !error && bulk !== null && bulk.sessionCount > 0 && (
        <>
          <MovementMap
            route={bulk.collection}
            styleUrl={styleUrl}
            coreBaseUrl={serverUrl}
            samples={[]}
            cursorIndex={null}
            heatmap={mode === 'heatmap'}
          />
          <div className="flex flex-wrap items-baseline justify-between gap-2 text-[11px] text-[var(--muted)]">
            <p>
              {bulk.sessionCount}{' '}
              {bulk.sessionCount === 1 ? 'recorded route' : 'recorded routes'}
            </p>
            {bulk.truncated && (
              <p data-testid="overview-truncated-note" role="status">
                Showing capped routes — the overview draws a limited set of
                your recorded routes.
              </p>
            )}
          </div>
        </>
      )}
    </section>
  );
}
