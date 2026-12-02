'use client';

import dynamic from 'next/dynamic';
import { useEffect, useMemo, useState, type CSSProperties } from 'react';
import { resolveCoreBaseUrl } from '@/lib/core/config';
import type { MovementRoute, MovementSample } from '@/lib/movement/types';
import { loadMapStyle, type MapStyleSpec } from './mapStyle';
import type { MovementMapLive } from './MovementMapCanvas';

/**
 * The style is self-hosted by the core: a JSON with local glyphs/sprites and a
 * PMTiles source. No `NEXT_PUBLIC_*` value may leak a bounding box or a
 * third-party tile host, so this only ever names a core-relative path. It is
 * resolved against the core origin at load time (`loadMapStyle`), which is what
 * makes it work inside Tauri, where the document origin is `tauri.localhost`.
 */
export const DEFAULT_MAP_STYLE_URL =
  process.env.NEXT_PUBLIC_MOVEMENT_MAP_STYLE?.trim() || '/map/style.json';

/**
 * Origin of the configured core, when it is not the document origin.
 *
 * On the web the core is same-origin and the resolver returns `''`, so there is
 * nothing to add. On Tauri/Android the app is served from `tauri.localhost`
 * while the core lives at the configured origin, so `connect-src 'self'` alone
 * would block every `/v1/*` call. Only the origin is used: no path, credentials,
 * or wildcard, and never a hardcoded host.
 */
export function coreOrigin(coreBaseUrl?: string): string | null {
  const base = (coreBaseUrl ?? resolveCoreBaseUrl()).trim();
  if (!base) return null;
  const documentHref =
    typeof window === 'undefined' ? undefined : window.location.href;
  try {
    const origin = new URL(base, documentHref).origin;
    if (!origin || origin === 'null' || !/^https?:\/\//.test(origin)) return null;
    return origin;
  } catch {
    return null;
  }
}

/**
 * Content-Security-Policy for the detail page. MapLibre spawns a same-origin
 * worker and may draw blob images; everything else stays same-origin (plus the
 * configured core origin) so the page cannot contact a third-party tile, font,
 * or analytics host.
 */
export function movementCsp(coreBaseUrl?: string): string {
  const origin = coreOrigin(coreBaseUrl);
  return [
    "default-src 'self'",
    `script-src 'self' 'unsafe-inline'${
      process.env.NODE_ENV === 'production' ? '' : " 'unsafe-eval'"
    }`,
    "style-src 'self' 'unsafe-inline'",
    `img-src 'self' data: blob:${origin ? ` ${origin}` : ''}`,
    "font-src 'self'",
    `connect-src 'self'${origin ? ` ${origin}` : ''}`,
    "worker-src 'self' blob:",
    "child-src 'self' blob:",
    "object-src 'none'",
    "base-uri 'self'",
  ].join('; ');
}

/** Same-origin default; prefer `movementCsp(serverUrl)` once the core resolves. */
export const MOVEMENT_CSP = movementCsp();

// MapLibre v6 is ESM-only and needs WebGL2, so it is only ever imported in a
// client-only chunk. This module itself is safe to prerender.
const MapCanvas = dynamic(() => import('./MovementMapCanvas'), {
  ssr: false,
  loading: () => null,
});

const FALLBACK_PADDING = 8;

interface ProjectedRoute {
  points: string;
  start: [number, number] | null;
  end: [number, number] | null;
  cursor: [number, number] | null;
}

function emptyProjection(): ProjectedRoute {
  return { points: '', start: null, end: null, cursor: null };
}

/**
 * Project lon/lat into a 100x100 viewBox without any map library. Longitude is
 * scaled by cos(latitude) so the fallback keeps a believable aspect ratio.
 */
function projectRoute(
  route: MovementRoute | null,
  cursorSample: MovementSample | undefined,
): ProjectedRoute {
  const line = route?.features.find(
    (feature) => feature.geometry.type === 'LineString',
  );
  const coordinates =
    line && line.geometry.type === 'LineString' ? line.geometry.coordinates : [];
  if (coordinates.length === 0) return emptyProjection();

  let minLon = Infinity;
  let maxLon = -Infinity;
  let minLat = Infinity;
  let maxLat = -Infinity;
  for (const [lon, lat] of coordinates) {
    minLon = Math.min(minLon, lon);
    maxLon = Math.max(maxLon, lon);
    minLat = Math.min(minLat, lat);
    maxLat = Math.max(maxLat, lat);
  }

  const lonSpan = maxLon - minLon;
  const latSpan = maxLat - minLat;
  const lonScale = Math.max(Math.cos((((minLat + maxLat) / 2) * Math.PI) / 180), 0.01);
  const drawWidth = 100 - FALLBACK_PADDING * 2;
  const drawHeight = 100 - FALLBACK_PADDING * 2;
  const scaleX = lonSpan > 0 ? drawWidth / (lonSpan * lonScale) : Infinity;
  const scaleY = latSpan > 0 ? drawHeight / latSpan : Infinity;
  const scale = Number.isFinite(Math.min(scaleX, scaleY))
    ? Math.min(scaleX, scaleY)
    : drawHeight;
  const offsetX =
    FALLBACK_PADDING + (drawWidth - lonSpan * lonScale * scale) / 2;
  const offsetY = FALLBACK_PADDING + (drawHeight - latSpan * scale) / 2;

  const project = (lon: number, lat: number): [number, number] => [
    offsetX + (lon - minLon) * lonScale * scale,
    offsetY + (maxLat - lat) * scale,
  ];

  const points = coordinates
    .map(([lon, lat]) => {
      const [x, y] = project(lon, lat);
      return `${x.toFixed(2)},${y.toFixed(2)}`;
    })
    .join(' ');
  const [firstLon, firstLat] = coordinates[0];
  const last = coordinates[coordinates.length - 1];

  return {
    points,
    start: project(firstLon, firstLat),
    end: project(last[0], last[1]),
    cursor: cursorSample ? project(cursorSample.lon, cursorSample.lat) : null,
  };
}

/**
 * Project the live breadcrumb (and its dot) into the same 100x100 fallback
 * viewBox used for recorded routes. No map library is involved, so this keeps
 * working when WebGL2 is missing.
 */
interface ProjectedLive {
  points: string;
  last: [number, number] | null;
}

function projectLive(live: MovementMapLive | undefined): ProjectedLive {
  if (!live) return { points: '', last: null };
  const track = live.track.filter(
    ([lon, lat]) => Number.isFinite(lon) && Number.isFinite(lat),
  );
  const extra: Array<[number, number]> =
    live.last && Number.isFinite(live.last.lon) && Number.isFinite(live.last.lat)
      ? [[live.last.lon, live.last.lat]]
      : [];
  const all = [...track, ...extra];
  if (all.length === 0) return { points: '', last: null };

  let minLon = Infinity;
  let maxLon = -Infinity;
  let minLat = Infinity;
  let maxLat = -Infinity;
  for (const [lon, lat] of all) {
    minLon = Math.min(minLon, lon);
    maxLon = Math.max(maxLon, lon);
    minLat = Math.min(minLat, lat);
    maxLat = Math.max(maxLat, lat);
  }

  const lonSpan = maxLon - minLon;
  const latSpan = maxLat - minLat;
  const lonScale = Math.max(Math.cos((((minLat + maxLat) / 2) * Math.PI) / 180), 0.01);
  const drawWidth = 100 - FALLBACK_PADDING * 2;
  const drawHeight = 100 - FALLBACK_PADDING * 2;
  const scaleX = lonSpan > 0 ? drawWidth / (lonSpan * lonScale) : Infinity;
  const scaleY = latSpan > 0 ? drawHeight / latSpan : Infinity;
  const scale = Number.isFinite(Math.min(scaleX, scaleY))
    ? Math.min(scaleX, scaleY)
    : drawHeight;
  const offsetX = FALLBACK_PADDING + (drawWidth - lonSpan * lonScale * scale) / 2;
  const offsetY = FALLBACK_PADDING + (drawHeight - latSpan * scale) / 2;
  const project = (lon: number, lat: number): [number, number] => [
    offsetX + (lon - minLon) * lonScale * scale,
    offsetY + (maxLat - lat) * scale,
  ];

  return {
    points: track
      .map(([lon, lat]) => {
        const [x, y] = project(lon, lat);
        return `${x.toFixed(2)},${y.toFixed(2)}`;
      })
      .join(' '),
    last: extra.length > 0 ? project(extra[0][0], extra[0][1]) : null,
  };
}

const GRID_STYLE: CSSProperties = {
  backgroundImage:
    'linear-gradient(to right, var(--card-border) 1px, transparent 1px), linear-gradient(to bottom, var(--card-border) 1px, transparent 1px)',
  backgroundSize: '24px 24px',
};

export interface MovementMapProps {
  route: MovementRoute | null;
  styleUrl: string;
  samples: MovementSample[];
  cursorIndex: number | null;
  /**
   * The core base URL the app client is using. Omitted falls back to the same
   * resolver (`resolveCoreBaseUrl`) the client uses, including the Tauri
   * default, so the style is never fetched from the bundle origin by mistake.
   */
  coreBaseUrl?: string;
  /** Live breadcrumb overlay; additive, recorded-session maps omit it. */
  live?: MovementMapLive;
  /** Called when the user drags the map, so the Now view can stop following. */
  onUserPan?: () => void;
  /** Draw direction chevrons along the recorded route. Defaults to false. */
  chevrons?: boolean;
  /** Thicker overlay for the selected split's distance range. */
  highlightRange?: { fromM: number; toM: number } | null;
  /** Called with the nearest sample index when the recorded route is clicked. */
  onSampleSelect?: (index: number) => void;
  /** Show a nearest-sample popup on route clicks; defaults to onSampleSelect. */
  popupSample?: boolean;
}

/**
 * The route card: a self-hosted basemap when one can render, otherwise a plain
 * grid with the route outline and an explicit "Basemap unavailable" note. It
 * is never a blank card.
 */
export function MovementMap({
  route,
  styleUrl,
  samples,
  cursorIndex,
  coreBaseUrl,
  live,
  onUserPan,
  chevrons = false,
  highlightRange = null,
  onSampleSelect,
  popupSample,
}: MovementMapProps) {
  const origin = useMemo(() => coreOrigin(coreBaseUrl), [coreBaseUrl]);
  // Keyed by URL + origin so a new core or style starts fresh without an
  // effect that resets state.
  const styleKey = `${origin ?? ''}\n${styleUrl}`;

  const [loaded, setLoaded] = useState<{
    key: string;
    style: MapStyleSpec;
  } | null>(null);
  const [failedKey, setFailedKey] = useState<string | null>(null);

  const hasStyle = Boolean(styleUrl);
  const failed = failedKey === styleKey;
  const ready = hasStyle && loaded?.key === styleKey;
  const showFallback = !hasStyle || failed;

  useEffect(() => {
    if (!styleUrl) return;
    let cancelled = false;
    void loadMapStyle(styleUrl, origin)
      .then((result) => {
        if (!cancelled) setLoaded({ key: styleKey, style: result.style });
      })
      .catch(() => {
        // A 404, an HTML SPA fallback, or bad JSON all mean "no basemap"; the
        // grid and the note below stay the honest result.
        if (!cancelled) setFailedKey(styleKey);
      });
    return () => {
      cancelled = true;
    };
  }, [styleUrl, origin, styleKey]);

  const cursorSample =
    cursorIndex !== null && cursorIndex >= 0 ? samples[cursorIndex] : undefined;
  const projected = useMemo(
    () => projectRoute(route, cursorSample),
    [route, cursorSample],
  );

  const routeMissing =
    !route ||
    !route.features.some((feature) => feature.geometry.type === 'LineString');
  const note = live
    ? showFallback
      ? 'Basemap unavailable — showing the live position on a plain grid.'
      : null
    : routeMissing
      ? 'Route unavailable for this session.'
      : showFallback
        ? 'Basemap unavailable — showing the route on a plain grid.'
        : null;

  const projectedLive = useMemo(() => projectLive(live), [live]);
  const liveArtwork =
    live && (projectedLive.points || projectedLive.last) ? (
      <svg
        viewBox="0 0 100 100"
        preserveAspectRatio="xMidYMid meet"
        className="absolute inset-0 h-full w-full"
        role="img"
        aria-label="Live position overview"
      >
        {projectedLive.points && (
          <polyline
            data-testid="live-track-line"
            points={projectedLive.points}
            fill="none"
            stroke="#ed751a"
            strokeWidth={1.8}
            strokeLinecap="round"
            strokeLinejoin="round"
            vectorEffect="non-scaling-stroke"
          />
        )}
        {projectedLive.last && (
          <circle
            data-testid="live-dot"
            cx={projectedLive.last[0]}
            cy={projectedLive.last[1]}
            r={2.6}
            fill="#2f8f83"
            stroke="#ffffff"
            strokeWidth={1}
          />
        )}
      </svg>
    ) : null;

  // Shown while the style loads and when it fails, so the card is never empty.
  const routeArtwork = projected.points ? (
    <svg
      viewBox="0 0 100 100"
      preserveAspectRatio="xMidYMid meet"
      className="absolute inset-0 h-full w-full"
      role="img"
      aria-label="Route overview"
    >
      <polyline
        data-testid="route-line"
        points={projected.points}
        fill="none"
        stroke="#ed751a"
        strokeWidth={1.8}
        strokeLinecap="round"
        strokeLinejoin="round"
        vectorEffect="non-scaling-stroke"
      />
      {projected.start && (
        <circle
          cx={projected.start[0]}
          cy={projected.start[1]}
          r={2.2}
          fill="#2f8f83"
          stroke="#ffffff"
          strokeWidth={0.8}
        />
      )}
      {projected.end && (
        <circle
          cx={projected.end[0]}
          cy={projected.end[1]}
          r={2.2}
          fill="#b91c1c"
          stroke="#ffffff"
          strokeWidth={0.8}
        />
      )}
      {projected.cursor && (
        <circle
          data-testid="map-cursor"
          cx={projected.cursor[0]}
          cy={projected.cursor[1]}
          r={1.8}
          fill="#1f2937"
          stroke="#ffffff"
          strokeWidth={0.8}
        />
      )}
    </svg>
  ) : (
    <p className="absolute inset-0 flex items-center justify-center px-4 text-center text-xs text-[var(--muted)]">
      No route points were recorded for this walk.
    </p>
  );

  return (
    <section
      className="card min-w-0 overflow-hidden"
      aria-label={live ? 'Live map' : 'Route map'}
    >
      <div
        className="relative h-52 w-full bg-[var(--card)] sm:h-72"
        style={GRID_STYLE}
      >
        {(!ready || showFallback) && (
          <div
            data-testid={showFallback ? 'route-fallback' : 'route-loading'}
            data-basemap={showFallback ? 'fallback' : 'loading'}
            className="absolute inset-0 bg-[var(--card)]"
            style={GRID_STYLE}
          >
            {live
              ? (liveArtwork ?? (
                  <p className="absolute inset-0 flex items-center justify-center px-4 text-center text-xs text-[var(--muted)]">
                    Waiting for a GPS fix.
                  </p>
                ))
              : routeArtwork}
          </div>
        )}

        {ready && !showFallback && loaded && (
          <>
            <MapCanvas
              route={route}
              style={loaded.style}
              samples={samples}
              cursorIndex={cursorIndex}
              onUnavailable={() => setFailedKey(styleKey)}
              live={live}
              onUserPan={onUserPan}
              chevrons={chevrons}
              highlightRange={highlightRange}
              onSampleSelect={onSampleSelect}
              popupSample={popupSample}
            />
            <a
              href="https://www.openstreetmap.org/copyright"
              target="_blank"
              rel="noreferrer"
              className="absolute bottom-1 right-1 rounded bg-[var(--card)]/90 px-1.5 py-0.5 text-[10px] text-[var(--muted)] hover:text-[var(--foreground)]"
            >
              © OpenStreetMap
            </a>
          </>
        )}
      </div>
      {note && (
        <p className="border-t border-[var(--card-border)] px-3 py-2 text-[11px] text-[var(--muted)]">
          {note}
        </p>
      )}
    </section>
  );
}
