'use client';

import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type CSSProperties,
  type KeyboardEvent,
  type PointerEvent,
} from 'react';
import type { GeoJSONSource, Map as MapLibreMap, StyleSpecification } from 'maplibre-gl';
import 'maplibre-gl/dist/maplibre-gl.css';
import type { RouteWaypoint } from '@/modules/movement/lib/types';
import { coreOrigin } from '../MovementMap';
import { loadMapStyle, type MapStyleSpec } from '../mapStyle';

const MAP_WORKER_URL = '/maplibre/maplibre-gl-worker.js';
const EMPTY_COORDINATES: Array<[number, number]> = [];
let pmtilesRegistered = false;
let workerConfigured = false;

const GRID_STYLE: CSSProperties = {
  backgroundImage:
    'linear-gradient(to right, var(--card-border) 1px, transparent 1px), linear-gradient(to bottom, var(--card-border) 1px, transparent 1px)',
  backgroundSize: '24px 24px',
};

export interface PlannerMapCanvasProps {
  styleUrl: string;
  coreBaseUrl?: string;
  waypoints: RouteWaypoint[];
  geometry: Array<[number, number]>;
  traveled?: Array<[number, number]>;
  live?: { lon: number; lat: number; headingDeg: number | null } | null;
  selectedIndex: number | null;
  onMapClick: (lat: number, lon: number) => void;
  onMarkerMove: (index: number, lat: number, lon: number) => void;
  onMarkerSelect: (index: number) => void;
  follow?: boolean;
  /** Center the empty planner on the owner's last walk or saved route. */
  initialCenter?: [number, number];
  /** Zoom for `initialCenter`; ignored once a route is fitted. */
  initialZoom?: number;
}

interface Bounds {
  minLon: number;
  maxLon: number;
  minLat: number;
  maxLat: number;
}

interface DragState {
  index: number;
  pointerId: number;
  offsetX: number;
  offsetY: number;
}

function hasWebGL2(): boolean {
  if (typeof window === 'undefined' || typeof WebGL2RenderingContext === 'undefined') {
    return false;
  }
  try {
    return Boolean(document.createElement('canvas').getContext('webgl2'));
  } catch {
    return false;
  }
}

function configureMapLibrary(
  maplibre: typeof import('maplibre-gl'),
  pmtiles: typeof import('pmtiles'),
): void {
  if (!workerConfigured && typeof window !== 'undefined') {
    maplibre.setWorkerUrl(MAP_WORKER_URL);
    workerConfigured = true;
  }
  if (pmtilesRegistered || typeof window === 'undefined') return;
  try {
    maplibre.addProtocol('pmtiles', new pmtiles.Protocol().tile);
    pmtilesRegistered = true;
  } catch {
    // Another Movement map may have registered the global protocol first.
  }
}

function emptyCollection(): GeoJSON.FeatureCollection {
  return { type: 'FeatureCollection', features: [] };
}

function lineCollection(coordinates: Array<[number, number]>): GeoJSON.FeatureCollection {
  if (coordinates.length < 2) return emptyCollection();
  return {
    type: 'FeatureCollection',
    features: [{
      type: 'Feature',
      properties: {},
      geometry: { type: 'LineString', coordinates },
    }],
  };
}

function liveCollection(
  live: PlannerMapCanvasProps['live'],
): GeoJSON.FeatureCollection {
  if (!live || !Number.isFinite(live.lon) || !Number.isFinite(live.lat)) {
    return emptyCollection();
  }
  return {
    type: 'FeatureCollection',
    features: [{
      type: 'Feature',
      properties: {},
      geometry: { type: 'Point', coordinates: [live.lon, live.lat] },
    }],
  };
}

function waypointCoordinates(waypoints: RouteWaypoint[]): Array<[number, number]> {
  return waypoints.map((waypoint) => [waypoint.lon, waypoint.lat]);
}

function boundsFor(coordinates: Array<[number, number]>): Bounds {
  if (coordinates.length === 0) {
    return { minLon: -1, maxLon: 1, minLat: -1, maxLat: 1 };
  }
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
  const padLon = Math.max((maxLon - minLon) * 0.15, 0.005);
  const padLat = Math.max((maxLat - minLat) * 0.15, 0.005);
  return {
    minLon: Math.max(-180, minLon - padLon),
    maxLon: Math.min(180, maxLon + padLon),
    minLat: Math.max(-90, minLat - padLat),
    maxLat: Math.min(90, maxLat + padLat),
  };
}

function projectFallback([lon, lat]: [number, number], bounds: Bounds): [number, number] {
  return [
    ((lon - bounds.minLon) / (bounds.maxLon - bounds.minLon)) * 100,
    ((bounds.maxLat - lat) / (bounds.maxLat - bounds.minLat)) * 100,
  ];
}

function markerLabel(index: number, count: number): string {
  const role = index === 0
    ? 'Start waypoint'
    : index === count - 1
      ? 'Destination waypoint'
      : `Via waypoint ${index}`;
  return `${role}. Use arrow keys to move.`;
}

function markerColor(index: number, count: number): string {
  if (index === 0) return '#2f8f83';
  if (index === count - 1) return '#b91c1c';
  return '#ed751a';
}

function fitCoordinates(map: MapLibreMap, coordinates: Array<[number, number]>): void {
  if (coordinates.length === 0) return;
  if (coordinates.length === 1) {
    map.easeTo({ center: coordinates[0], zoom: 16, duration: 0 });
    return;
  }
  const bounds = coordinates.reduce(
    (box, coordinate) => [
      [Math.min(box[0][0], coordinate[0]), Math.min(box[0][1], coordinate[1])],
      [Math.max(box[1][0], coordinate[0]), Math.max(box[1][1], coordinate[1])],
    ],
    [
      [coordinates[0][0], coordinates[0][1]],
      [coordinates[0][0], coordinates[0][1]],
    ],
  );
  map.fitBounds(bounds as [[number, number], [number, number]], {
    padding: 32,
    maxZoom: 16,
    duration: 0,
  });
}

/**
 * Client-only planner/guidance map. MapLibre itself is imported after mount so
 * its ESM/WebGL2 code never enters the static-export server path.
 */
export function PlannerMapCanvas(props: PlannerMapCanvasProps) {
  const {
    styleUrl,
    coreBaseUrl,
    waypoints,
    geometry,
    traveled = EMPTY_COORDINATES,
    live = null,
    selectedIndex,
    onMapClick,
    onMarkerMove,
    onMarkerSelect,
    follow = false,
    initialCenter,
    initialZoom = 15,
  } = props;
  const containerRef = useRef<HTMLDivElement | null>(null);
  const mapContainerRef = useRef<HTMLDivElement | null>(null);
  const mapRef = useRef<MapLibreMap | null>(null);
  const readyRef = useRef(false);
  const fittedRef = useRef(false);
  const dragRef = useRef<DragState | null>(null);
  const [mapReady, setMapReady] = useState(false);
  const [markerPositions, setMarkerPositions] = useState<Record<number, [number, number]>>({});
  const [following, setFollowing] = useState(follow);
  const [announcement, setAnnouncement] = useState('');

  const latestRef = useRef({ waypoints, geometry, traveled, live, onMapClick });
  const markerMoveRef = useRef(onMarkerMove);
  useEffect(() => {
    latestRef.current = { waypoints, geometry, traveled, live, onMapClick };
    markerMoveRef.current = onMarkerMove;
  }, [waypoints, geometry, traveled, live, onMapClick, onMarkerMove]);

  const origin = useMemo(() => coreOrigin(coreBaseUrl), [coreBaseUrl]);
  const styleKey = `${origin ?? ''}\n${styleUrl}`;
  const [loaded, setLoaded] = useState<{ key: string; style: MapStyleSpec } | null>(null);
  const [failedKey, setFailedKey] = useState<string | null>(styleUrl ? null : styleKey);
  const style = loaded?.key === styleKey ? loaded.style : null;
  const showFallback = !style || failedKey === styleKey;

  useEffect(() => {
    if (!styleUrl) return;
    let cancelled = false;
    setFailedKey(styleUrl ? null : styleKey);
    void loadMapStyle(styleUrl, origin)
      .then((result) => {
        if (!cancelled) setLoaded({ key: styleKey, style: result.style });
      })
      .catch(() => {
        if (!cancelled) setFailedKey(styleKey);
      });
    return () => {
      cancelled = true;
    };
  }, [styleUrl, origin, styleKey]);

  useEffect(() => {
    if (follow) setFollowing(true);
  }, [follow]);

  const updateMarkerPositions = useCallback((map: MapLibreMap) => {
    const positions: Record<number, [number, number]> = {};
    latestRef.current.waypoints.forEach((waypoint, index) => {
      const point = map.project([waypoint.lon, waypoint.lat]);
      positions[index] = [point.x, point.y];
    });
    setMarkerPositions(positions);
  }, []);

  const fitOnce = useCallback((map: MapLibreMap) => {
    if (fittedRef.current) return;
    const current = latestRef.current;
    const coordinates = current.geometry.length > 0
      ? current.geometry
      : waypointCoordinates(current.waypoints);
    if (coordinates.length === 0) return;
    fitCoordinates(map, coordinates);
    fittedRef.current = true;
  }, []);

  useEffect(() => {
    if (!style || showFallback) return;
    const container = mapContainerRef.current;
    if (!container) return;
    if (!hasWebGL2()) {
      setFailedKey(styleKey);
      return;
    }

    let cancelled = false;
    let map: MapLibreMap | null = null;
    setMapReady(false);
    readyRef.current = false;
    fittedRef.current = false;

    void Promise.all([import('maplibre-gl'), import('pmtiles')])
      .then(([maplibre, pmtiles]) => {
        if (cancelled) return;
        configureMapLibrary(maplibre, pmtiles);
        try {
          map = new maplibre.Map({
            container,
            style: style as unknown as StyleSpecification,
            center: initialCenter ?? [0, 0],
            zoom: initialCenter ? initialZoom : 2,
            attributionControl: false,
          });
        } catch {
          setFailedKey(styleKey);
          return;
        }
        mapRef.current = map;
        const currentMap = map;
        currentMap.on('error', () => {
          if (!cancelled) setFailedKey(styleKey);
        });
        currentMap.on('dragstart', () => setFollowing(false));
        currentMap.on('move', () => updateMarkerPositions(currentMap));
        currentMap.on('click', (event) => {
          latestRef.current.onMapClick(event.lngLat.lat, event.lngLat.lng);
        });
        currentMap.on('load', () => {
          if (cancelled) return;
          readyRef.current = true;
          setMapReady(true);
          const current = latestRef.current;
          currentMap.addSource('planner-route', {
            type: 'geojson', data: lineCollection(current.geometry),
          });
          currentMap.addSource('planner-traveled', {
            type: 'geojson', data: lineCollection(current.traveled),
          });
          currentMap.addSource('planner-live', {
            type: 'geojson', data: liveCollection(current.live),
          });
          currentMap.addLayer({
            id: 'planner-route-line',
            type: 'line',
            source: 'planner-route',
            layout: { 'line-cap': 'round', 'line-join': 'round' },
            paint: { 'line-color': '#2f8f83', 'line-width': 4, 'line-opacity': 0.9 },
          });
          currentMap.addLayer({
            id: 'planner-traveled-line',
            type: 'line',
            source: 'planner-traveled',
            layout: { 'line-cap': 'round', 'line-join': 'round' },
            paint: { 'line-color': '#ed751a', 'line-width': 5, 'line-opacity': 0.95 },
          });
          currentMap.addLayer({
            id: 'planner-live-dot',
            type: 'circle',
            source: 'planner-live',
            paint: {
              'circle-radius': 7,
              'circle-color': '#2f8f83',
              'circle-stroke-color': '#ffffff',
              'circle-stroke-width': 2,
            },
          });
          updateMarkerPositions(currentMap);
          fitOnce(currentMap);
        });
      })
      .catch(() => {
        if (!cancelled) setFailedKey(styleKey);
      });

    return () => {
      cancelled = true;
      readyRef.current = false;
      mapRef.current = null;
      map?.remove();
    };
  }, [style, showFallback, styleKey, updateMarkerPositions, fitOnce]);

  useEffect(() => {
    const map = mapRef.current;
    if (!map || !readyRef.current) return;
    const route = map.getSource('planner-route') as GeoJSONSource | undefined;
    const traveledSource = map.getSource('planner-traveled') as GeoJSONSource | undefined;
    const liveSource = map.getSource('planner-live') as GeoJSONSource | undefined;
    void route?.setData(lineCollection(geometry));
    void traveledSource?.setData(lineCollection(traveled));
    void liveSource?.setData(liveCollection(live));
    updateMarkerPositions(map);
    fitOnce(map);
  }, [geometry, traveled, live, waypoints, mapReady, updateMarkerPositions, fitOnce]);

  // The owner's last walk arrives after the map mounts. Center the empty
  // planner on it instead of leaving the view over [0, 0] in the Gulf of
  // Guinea; never move a map the owner has already drawn on.
  useEffect(() => {
    const map = mapRef.current;
    if (!map || !mapReady || !initialCenter) return;
    if (waypoints.length > 0 || geometry.length > 0) return;
    map.easeTo({ center: initialCenter, zoom: initialZoom, duration: 0 });
  }, [initialCenter, initialZoom, mapReady, waypoints.length, geometry.length]);

  useEffect(() => {
    const map = mapRef.current;
    if (!map || !readyRef.current || !following || !live) return;
    map.easeTo({
      center: [live.lon, live.lat],
      zoom: Math.max(typeof map.getZoom === 'function' ? map.getZoom() : 0, 16.5),
    });
  }, [following, live, mapReady]);

  const fallbackCoordinates = geometry.length > 0 ? geometry : waypointCoordinates(waypoints);
  const fallbackBounds = useMemo(
    () => boundsFor(fallbackCoordinates),
    [fallbackCoordinates],
  );

  const coordinateAtPointer = useCallback((
    clientX: number,
    clientY: number,
    offsetX = 0,
    offsetY = 0,
  ): { lat: number; lon: number } | null => {
    const container = containerRef.current;
    if (!container) return null;
    const rect = container.getBoundingClientRect();
    const width = rect.width || Number.POSITIVE_INFINITY;
    const height = rect.height || Number.POSITIVE_INFINITY;
    const x = Math.max(0, Math.min(width, clientX - rect.left - offsetX));
    const y = Math.max(0, Math.min(height, clientY - rect.top - offsetY));
    const map = mapRef.current;
    if (map && readyRef.current) {
      const point = map.unproject([x, y]);
      return { lat: point.lat, lon: point.lng };
    }
    const lon = fallbackBounds.minLon +
      (x / (Number.isFinite(width) ? width : 300)) * (fallbackBounds.maxLon - fallbackBounds.minLon);
    const lat = fallbackBounds.maxLat -
      (y / (Number.isFinite(height) ? height : 200)) * (fallbackBounds.maxLat - fallbackBounds.minLat);
    return {
      lat: Math.max(-90, Math.min(90, lat)),
      lon: Math.max(-180, Math.min(180, lon)),
    };
  }, [fallbackBounds]);

  const markerPosition = (index: number): [number, number] => {
    if (mapReady && markerPositions[index]) return markerPositions[index];
    const waypoint = waypoints[index];
    if (!waypoint) return [50, 50];
    return projectFallback([waypoint.lon, waypoint.lat], fallbackBounds);
  };

  const moveMarker = (index: number, lat: number, lon: number) => {
    markerMoveRef.current(index, lat, lon);
    setAnnouncement(`${markerLabel(index, waypoints.length).split('.')[0]} moved.`);
  };

  const onPointerDown = (event: PointerEvent<HTMLButtonElement>, index: number) => {
    if (event.button !== 0) return;
    event.preventDefault();
    event.currentTarget.focus();
    const containerRect = containerRef.current?.getBoundingClientRect();
    const position = markerPosition(index);
    const markerRect = event.currentTarget.getBoundingClientRect();
    const centerX = (containerRect?.left ?? 0) +
      (mapReady ? position[0] : (position[0] / 100) * (containerRect?.width ?? 0));
    const centerY = (containerRect?.top ?? 0) +
      (mapReady ? position[1] : (position[1] / 100) * (containerRect?.height ?? 0));
    dragRef.current = {
      index,
      pointerId: event.pointerId,
      offsetX: event.clientX - (markerRect.width > 0 ? markerRect.left + markerRect.width / 2 : centerX),
      offsetY: event.clientY - (markerRect.height > 0 ? markerRect.top + markerRect.height / 2 : centerY),
    };
    event.currentTarget.setPointerCapture?.(event.pointerId);
    onMarkerSelect(index);
  };

  const onPointerMove = (event: PointerEvent<HTMLButtonElement>) => {
    const drag = dragRef.current;
    if (!drag || drag.pointerId !== event.pointerId) return;
    if (
      typeof event.currentTarget.hasPointerCapture === 'function' &&
      !event.currentTarget.hasPointerCapture(event.pointerId)
    ) {
      return;
    }
    const point = coordinateAtPointer(
      event.clientX, event.clientY, drag.offsetX, drag.offsetY,
    );
    if (point) moveMarker(drag.index, point.lat, point.lon);
  };

  const endDrag = (event: PointerEvent<HTMLButtonElement>) => {
    if (dragRef.current?.pointerId !== event.pointerId) return;
    dragRef.current = null;
    event.currentTarget.releasePointerCapture?.(event.pointerId);
  };

  const onMarkerKeyDown = (event: KeyboardEvent<HTMLButtonElement>, index: number) => {
    const delta: Record<string, [number, number]> = {
      ArrowLeft: [-15, 0],
      ArrowRight: [15, 0],
      ArrowUp: [0, -15],
      ArrowDown: [0, 15],
    };
    const movement = delta[event.key];
    if (!movement) return;
    event.preventDefault();
    const position = markerPosition(index);
    const containerRect = containerRef.current?.getBoundingClientRect();
    const x = mapReady
      ? position[0] + movement[0]
      : ((position[0] / 100) * (containerRect?.width ?? 0)) + movement[0];
    const y = mapReady
      ? position[1] + movement[1]
      : ((position[1] / 100) * (containerRect?.height ?? 0)) + movement[1];
    const point = coordinateAtPointer(
      (containerRect?.left ?? 0) + x,
      (containerRect?.top ?? 0) + y,
    );
    if (point) moveMarker(index, point.lat, point.lon);
  };

  const fallbackLine = (coordinates: Array<[number, number]>) => coordinates
    .map((coordinate) => projectFallback(coordinate, fallbackBounds)
      .map((value) => value.toFixed(2)).join(','))
    .join(' ');
  const fallbackLive = live
    ? projectFallback([live.lon, live.lat], fallbackBounds)
    : null;

  return (
    <section className="card min-w-0 overflow-hidden" aria-label="Route planner map">
      <div
        ref={containerRef}
        className="relative h-72 w-full bg-[var(--card)] sm:h-96"
        style={GRID_STYLE}
      >
        {showFallback && (
          <button
            type="button"
            data-testid="planner-map-fallback"
            aria-label="Route grid. Click to add a waypoint."
            className="absolute inset-0 h-full w-full cursor-crosshair"
            onClick={(event) => {
              const point = coordinateAtPointer(event.clientX, event.clientY);
              if (point) onMapClick(point.lat, point.lon);
            }}
          >
            <svg
              aria-hidden="true"
              viewBox="0 0 100 100"
              preserveAspectRatio="none"
              className="absolute inset-0 h-full w-full"
            >
              {geometry.length > 1 && (
                <polyline
                  points={fallbackLine(geometry)}
                  fill="none"
                  stroke="#2f8f83"
                  strokeWidth={1.5}
                  strokeLinecap="round"
                  strokeLinejoin="round"
                  vectorEffect="non-scaling-stroke"
                />
              )}
              {traveled.length > 1 && (
                <polyline
                  points={fallbackLine(traveled)}
                  fill="none"
                  stroke="#ed751a"
                  strokeWidth={2}
                  strokeLinecap="round"
                  strokeLinejoin="round"
                  vectorEffect="non-scaling-stroke"
                />
              )}
              {fallbackLive && (
                <circle
                  cx={fallbackLive[0]}
                  cy={fallbackLive[1]}
                  r={1.8}
                  fill="#2f8f83"
                  stroke="#ffffff"
                  strokeWidth={0.6}
                />
              )}
            </svg>
            <span className="absolute left-3 top-3 rounded-full bg-[var(--card)]/90 px-2.5 py-1 text-[11px] font-semibold text-[var(--muted)]">
              {styleUrl && failedKey !== styleKey ? 'Loading basemap…' : 'Basemap unavailable'}
            </span>
            <span className="absolute inset-x-0 bottom-8 px-4 text-center text-xs text-[var(--muted)]">
              Tap anywhere on the grid to add a waypoint.
            </span>
          </button>
        )}

        {!showFallback && (
          <div ref={mapContainerRef} className="absolute inset-0 h-full w-full" />
        )}

        {waypoints.map((_waypoint, index) => {
          const position = markerPosition(index);
          const style = mapReady
            ? { left: position[0], top: position[1] }
            : { left: `${position[0]}%`, top: `${position[1]}%` };
          return (
            <button
              key={index}
              type="button"
              data-testid={`planner-marker-${index}`}
              aria-label={markerLabel(index, waypoints.length)}
              aria-pressed={selectedIndex === index}
              className="absolute z-10 flex h-8 min-w-8 -translate-x-1/2 -translate-y-1/2 cursor-grab items-center justify-center rounded-full border-[3px] border-white text-[10px] font-bold text-white shadow-md focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-potato-500 active:cursor-grabbing"
              style={{
                ...style,
                backgroundColor: markerColor(index, waypoints.length),
                touchAction: 'none',
                userSelect: 'none',
                WebkitUserSelect: 'none',
                ...(selectedIndex === index
                  ? { boxShadow: '0 0 0 4px rgba(47,143,131,0.28)' }
                  : {}),
              }}
              onPointerDown={(event) => onPointerDown(event, index)}
              onPointerMove={onPointerMove}
              onPointerUp={endDrag}
              onPointerCancel={endDrag}
              onLostPointerCapture={() => { dragRef.current = null; }}
              onKeyDown={(event) => onMarkerKeyDown(event, index)}
              onClick={(event) => {
                event.stopPropagation();
                onMarkerSelect(index);
              }}
            >
              {index + 1}
            </button>
          );
        })}

        {!showFallback && (
          <a
            href="https://www.openstreetmap.org/copyright"
            target="_blank"
            rel="noreferrer"
            className="absolute bottom-1 right-1 z-10 rounded bg-[var(--card)]/90 px-1.5 py-0.5 text-[10px] text-[var(--muted)]"
          >
            © OpenStreetMap
          </a>
        )}
        {!following && live && (
          <button
            type="button"
            className="btn-secondary absolute bottom-2 left-2 z-10 min-h-11 px-3 py-1.5 text-xs"
            onClick={() => setFollowing(true)}
          >
            Re-center
          </button>
        )}
      </div>
      <p className="sr-only" aria-live="polite">{announcement}</p>
    </section>
  );
}
