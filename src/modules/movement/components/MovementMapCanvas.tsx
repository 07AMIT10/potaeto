'use client';

import { useEffect, useRef } from 'react';
import {
  Map as MapLibreMap,
  Popup,
  addProtocol,
  setWorkerUrl,
  type GeoJSONSource,
  type StyleSpecification,
} from 'maplibre-gl';
import { Protocol } from 'pmtiles';
import 'maplibre-gl/dist/maplibre-gl.css';
import { distance, duration, pace } from '@/modules/movement/lib/format';
import { chevronFeatures, haversineM, slicePath } from '@/modules/movement/lib/geo';
import type {
  MovementLineGeometry,
  MovementRoute,
  MovementRouteFeature,
  MovementSample,
} from '@/modules/movement/lib/types';
import type { MapStyleSpec } from './mapStyle';

/**
 * The worker bundled into `public/`, served by both the web static export and
 * the Tauri asset server.
 *
 * MapLibre v6 ships a self-contained ESM worker instead of the v3/v4
 * `maplibre-gl-csp-worker.js`. Its default `import.meta.url` lookup assumes the
 * worker sits next to the package module, which Turbopack rewrites to a hashed
 * `/_next/static/media/*` name that does not exist; the Tauri asset server then
 * answers with index.html and the module worker is rejected on MIME type. A
 * pinned local copy avoids hashing and CDN use entirely.
 */
export const MAP_WORKER_URL = '/maplibre/maplibre-gl-worker.js';

/**
 * PMTiles support is a MapLibre protocol, which is global and must only be
 * registered once per page lifetime (React Strict Mode mounts twice in dev).
 */
let pmtilesRegistered = false;

/**
 * Point MapLibre at the bundled worker. `setWorkerUrl` writes global config, so
 * a page-lifetime flag keeps repeated renderer mounts (Strict Mode, HMR) from
 * doing redundant work.
 */
let workerConfigured = false;

function configureWorker(): void {
  if (workerConfigured || typeof window === 'undefined') return;
  setWorkerUrl(MAP_WORKER_URL);
  workerConfigured = true;
}

function registerPmtiles(): void {
  if (pmtilesRegistered || typeof window === 'undefined') return;
  try {
    const protocol = new Protocol();
    addProtocol('pmtiles', protocol.tile);
    pmtilesRegistered = true;
  } catch {
    // A second registration on HMR is harmless; the first one still works.
  }
}

registerPmtiles();

function hasWebGL2(): boolean {
  if (typeof window === 'undefined' || typeof WebGL2RenderingContext === 'undefined') {
    return false;
  }
  try {
    const canvas = document.createElement('canvas');
    return Boolean(canvas.getContext('webgl2'));
  } catch {
    return false;
  }
}

/**
 * LineString features that can actually be drawn. The bulk-routes payload can
 * carry degenerate one-point lines (a capped stored route with a single
 * point); they are skipped everywhere here — line source, bounds, and heatmap
 * derivation — instead of being treated as a zero-length route.
 */
function drawableLineFeatures(
  route: MovementRoute | null,
): Array<MovementRouteFeature & { geometry: MovementLineGeometry }> {
  if (!route) return [];
  return route.features.filter(
    (
      feature,
    ): feature is MovementRouteFeature & { geometry: MovementLineGeometry } =>
      feature.geometry.type === 'LineString' &&
      feature.geometry.coordinates.length >= 2,
  );
}

/** Every drawable line coordinate across all features, for merged bounds. */
function lineCoordinates(route: MovementRoute | null): Array<[number, number]> {
  return drawableLineFeatures(route).flatMap((feature) =>
    feature.geometry.coordinates.map(
      ([lon, lat]): [number, number] => [lon, lat],
    ),
  );
}

/** Plain route colour used when no sample speed is available for a gradient. */
const ROUTE_FALLBACK_COLOUR = '#ed751a';

/**
 * Fixed global speed scale (m/s), comparable across activities. The route
 * gradient interpolates between these anchors rather than rescaling to each
 * session, so the same colour always means the same speed.
 */
const SPEED_COLOUR_STOPS: Array<[number, string]> = [
  [0, '#64748b'],
  [1.4, '#2f8f83'],
  [2.5, '#e8a33d'],
  [3.5, '#ed751a'],
  [5, '#dc2626'],
];

function hexToRgb(hex: string): [number, number, number] {
  return [
    Number.parseInt(hex.slice(1, 3), 16),
    Number.parseInt(hex.slice(3, 5), 16),
    Number.parseInt(hex.slice(5, 7), 16),
  ];
}

const SPEED_COLOUR_RGB: Array<[number, [number, number, number]]> =
  SPEED_COLOUR_STOPS.map(([speed, colour]) => [speed, hexToRgb(colour)]);

/** Colour for a speed on the fixed global scale; null speeds use the fallback. */
export function colourForSpeed(mps: number | null): string {
  if (mps === null || Number.isNaN(mps)) return ROUTE_FALLBACK_COLOUR;
  const first = SPEED_COLOUR_RGB[0];
  const last = SPEED_COLOUR_RGB[SPEED_COLOUR_RGB.length - 1];
  if (mps <= first[0]) return SPEED_COLOUR_STOPS[0][1];
  if (mps >= last[0]) return SPEED_COLOUR_STOPS[SPEED_COLOUR_STOPS.length - 1][1];
  for (let index = 1; index < SPEED_COLOUR_RGB.length; index += 1) {
    const [endSpeed, endRgb] = SPEED_COLOUR_RGB[index];
    if (mps > endSpeed) continue;
    const [startSpeed, startRgb] = SPEED_COLOUR_RGB[index - 1];
    const fraction = (mps - startSpeed) / (endSpeed - startSpeed);
    const rgb = startRgb.map((startChannel, channel) =>
      Math.round(startChannel + (endRgb[channel] - startChannel) * fraction),
    );
    return `#${rgb.map((channel) => channel.toString(16).padStart(2, '0')).join('')}`;
  }
  return SPEED_COLOUR_STOPS[SPEED_COLOUR_STOPS.length - 1][1];
}

function haversineSampleM(from: MovementSample, to: MovementSample): number {
  const earthRadiusM = 6_371_000;
  const toRadians = Math.PI / 180;
  const halfDeltaLat = ((to.lat - from.lat) * toRadians) / 2;
  const halfDeltaLon = ((to.lon - from.lon) * toRadians) / 2;
  const sinLat = Math.sin(halfDeltaLat);
  const sinLon = Math.sin(halfDeltaLon);
  const a =
    sinLat * sinLat +
    Math.cos(from.lat * toRadians) *
      Math.cos(to.lat * toRadians) *
      sinLon *
      sinLon;
  return 2 * earthRadiusM * Math.asin(Math.min(1, Math.sqrt(a)));
}

/**
 * Colour-bucket boundaries for gradient stops: each anchor segment is split
 * in two, so a monotonic speed sweep emits at most one stop per sub-bucket
 * instead of one per sample. The stop colour is the first sample's exact
 * speed colour in that bucket.
 */
const SPEED_GRADIENT_BUCKETS_PER_SEGMENT = 2;

function speedGradientBucket(mps: number): string {
  const clamped = Math.min(5, Math.max(0, mps));
  for (let index = 1; index < SPEED_COLOUR_STOPS.length; index += 1) {
    const start = SPEED_COLOUR_STOPS[index - 1][0];
    const end = SPEED_COLOUR_STOPS[index][0];
    const isLastSegment = index === SPEED_COLOUR_STOPS.length - 1;
    if (clamped >= start && (clamped < end || isLastSegment)) {
      const subBucket = Math.min(
        SPEED_GRADIENT_BUCKETS_PER_SEGMENT - 1,
        Math.floor(
          ((clamped - start) / (end - start)) * SPEED_GRADIENT_BUCKETS_PER_SEGMENT,
        ),
      );
      return `${index - 1}:${subBucket}`;
    }
  }
  return `${SPEED_COLOUR_STOPS.length - 2}:${SPEED_GRADIENT_BUCKETS_PER_SEGMENT - 1}`;
}

/**
 * MapLibre `line-gradient` stops for the samples-built line: cumulative
 * haversine distance gives each sample's `line-progress` fraction, and the
 * colour is `colourForSpeed` binned per colour bucket. Null speeds keep the
 * last non-null colour (orange before the first speed). An empty result is
 * the fallback signal for the plain orange line (no usable speeds at all).
 * Progress values are strictly increasing: stationary samples share a
 * progress and collapse into the surrounding emitted stops.
 */
export function speedGradientStops(
  samples: MovementSample[],
): Array<[number, string]> {
  if (samples.length === 0) return [];
  if (
    samples.every(
      (sample) => sample.speedMps === null || Number.isNaN(sample.speedMps),
    )
  ) {
    return [];
  }

  const cumulativeM = [0];
  let totalM = 0;
  for (let index = 1; index < samples.length; index += 1) {
    totalM += haversineSampleM(samples[index - 1], samples[index]);
    cumulativeM.push(totalM);
  }

  if (totalM <= 0) {
    let colour = ROUTE_FALLBACK_COLOUR;
    for (const sample of samples) {
      if (sample.speedMps !== null && !Number.isNaN(sample.speedMps)) {
        colour = colourForSpeed(sample.speedMps);
      }
    }
    return [
      [0, colour],
      [1, colour],
    ];
  }

  const stops: Array<[number, string]> = [];
  let forwardColour = ROUTE_FALLBACK_COLOUR;
  let forwardBucket: string | null = null;
  let lastEmittedBucket: string | undefined;
  let lastProgress = -1;
  samples.forEach((sample, index) => {
    if (sample.speedMps !== null && !Number.isNaN(sample.speedMps)) {
      forwardColour = colourForSpeed(sample.speedMps);
      forwardBucket = speedGradientBucket(sample.speedMps);
    }
    const bucket = forwardBucket ?? 'fallback';
    const progress = cumulativeM[index] / totalM;
    if (bucket !== lastEmittedBucket && progress > lastProgress) {
      stops.push([progress, forwardColour]);
      lastEmittedBucket = bucket;
      lastProgress = progress;
    }
  });

  if (stops.length === 0) {
    stops.push([0, forwardColour]);
  }
  const lastStop = stops[stops.length - 1];
  if (lastStop[0] < 1) {
    stops.push([1, forwardColour]);
  } else {
    lastStop[1] = forwardColour;
  }
  return stops;
}

/**
 * The route source collection: the line is built from the decimated samples
 * so gradient stops align exactly with vertices, with the route's start/end
 * Point features kept for the endpoint circles. Before samples arrive (or
 * if they fail to load) the route LineString itself is the line.
 */
function routeCollection(
  route: MovementRoute | null,
  samples: MovementSample[],
): GeoJSON.FeatureCollection {
  const features: GeoJSON.Feature[] = [];
  if (samples.length >= 2) {
    features.push({
      type: 'Feature',
      geometry: {
        type: 'LineString',
        coordinates: samples.map((sample) => [sample.lon, sample.lat]),
      },
      properties: {},
    });
  } else if (route) {
    // One LineString feature per drawable route line, so a bulk overview
    // collection draws every recorded route instead of only the first.
    for (const feature of drawableLineFeatures(route)) {
      features.push({
        type: 'Feature',
        geometry: {
          type: 'LineString',
          coordinates: feature.geometry.coordinates.map(([lon, lat]) => [lon, lat]),
        },
        properties: { ...feature.properties },
      } as GeoJSON.Feature);
    }
  }
  if (route) {
    for (const feature of route.features) {
      if (feature.geometry.type === 'Point') {
        features.push(feature as unknown as GeoJSON.Feature);
      }
    }
  }
  return { type: 'FeatureCollection', features };
}

function collectionLineCoordinates(
  collection: GeoJSON.FeatureCollection,
): Array<[number, number]> {
  const coordinates: Array<[number, number]> = [];
  for (const feature of collection.features) {
    if (feature.geometry?.type === 'LineString') {
      const geometry = feature.geometry as GeoJSON.LineString;
      // Degenerate lines contribute nothing to the fitted bounds.
      if (geometry.coordinates.length < 2) continue;
      for (const coordinate of geometry.coordinates) {
        coordinates.push([coordinate[0], coordinate[1]]);
      }
    }
  }
  return coordinates;
}

/**
 * Heatmap points derived client-side from every drawable LineString
 * coordinate in the (per-route capped) route payload, each with weight 1 so
 * density accumulates where routes overlap. No second endpoint is fetched.
 */
function heatmapCollection(route: MovementRoute | null): GeoJSON.FeatureCollection {
  const features: GeoJSON.Feature[] = lineCoordinates(route).map(([lon, lat]) => ({
    type: 'Feature',
    geometry: { type: 'Point', coordinates: [lon, lat] },
    properties: { weight: 1 },
  }));
  return { type: 'FeatureCollection', features } as GeoJSON.FeatureCollection;
}

function emptyCollection(): GeoJSON.FeatureCollection {
  return { type: 'FeatureCollection', features: [] };
}

function cursorCollection(
  cursorIndex: number | null,
  samples: MovementSample[],
): GeoJSON.FeatureCollection {
  const sample =
    cursorIndex !== null && cursorIndex >= 0 ? samples[cursorIndex] : undefined;
  if (!sample) return emptyCollection();
  return {
    type: 'FeatureCollection',
    features: [
      {
        type: 'Feature',
        geometry: { type: 'Point', coordinates: [sample.lon, sample.lat] },
        properties: {},
      },
    ],
  };
}

/**
 * Apply the runtime terrain state. A missing `dem` source at effect time is
 * a silent no-op: it must never throw and never trigger the unavailable
 * fallback, so a style without terrain (or a DEM that failed to register)
 * simply stays flat.
 */
function applyTerrain(map: MapLibreMap, enabled: boolean): void {
  try {
    const source = map.getSource('dem');
    if (!source) return;
    if (enabled) {
      map.setTerrain({ source: 'dem', exaggeration: 1.4 });
      const pitch = typeof map.getPitch === 'function' ? map.getPitch() : 0;
      if (pitch < 30) {
        map.easeTo({ pitch: 60 });
      }
    } else {
      map.setTerrain(null);
      map.easeTo({ pitch: 0 });
    }
  } catch {
    // Terrain is decorative: a throwing map call must never tear down the
    // basemap, so the whole application is guarded, not just `getSource`.
  }
}

/**
 * Whether a MapLibre `error` event came from the `dem` source. Bundled
 * MapLibre v6 bubbles source errors source → tile manager → style → map,
 * overwriting `target` at each hop (so a map listener sees the map itself)
 * while stamping the tile manager's parent data (`sourceId`) onto the
 * event; see `Evented.fire` and the tile-manager `setEventedParent` call
 * in `maplibre-gl-dev.mjs`. Check `sourceId` first and fall back to any
 * `id`-ish field defensively, since the typed `ErrorEvent` carries neither.
 */
function isDemSourceError(event: unknown): boolean {
  if (!event || typeof event !== 'object') return false;
  const record = event as Record<string, unknown>;
  if (record.sourceId === 'dem') return true;
  const target = record.target;
  if (target && typeof target === 'object') {
    const targetRecord = target as Record<string, unknown>;
    if (targetRecord.id === 'dem' || targetRecord.sourceId === 'dem') {
      return true;
    }
  }
  return false;
}

/**
 * Swap line and heatmap visibility for the overview mode toggle. Each layer
 * is set independently so a missing layer (or a mock without layout support)
 * can never block the others.
 */
function applyHeatmapVisibility(map: MapLibreMap, enabled: boolean): void {
  if (typeof map.setLayoutProperty !== 'function') return;
  const layerVisibility: Array<[string, 'visible' | 'none']> = [
    ['movement-route-line', enabled ? 'none' : 'visible'],
    ['movement-route-endpoints', enabled ? 'none' : 'visible'],
    ['movement-heatmap', enabled ? 'visible' : 'none'],
  ];
  for (const [layerId, visibility] of layerVisibility) {
    try {
      map.setLayoutProperty(layerId, 'visibility', visibility);
    } catch {
      // The layer may not exist yet; the load handler applies the latest
      // state when the layers are created.
    }
  }
}

/** Distance range along the recorded route, in metres, for split highlights. */
export interface HighlightRange {
  fromM: number;
  toM: number;
}

/** The values shown in a nearest-sample popup and its text equivalent. */
export interface SampleSummary {
  elapsedS: number;
  distanceM: number;
  paceSecKm: number | null;
  elevationM: number | null;
}

/** Nearest recorded sample to a clicked map position, measured in metres. */
export function nearestSampleIndex(
  samples: MovementSample[],
  lon: number,
  lat: number,
): number | null {
  if (!Number.isFinite(lon) || !Number.isFinite(lat) || samples.length === 0) {
    return null;
  }
  let bestIndex = -1;
  let bestMetres = Infinity;
  for (let index = 0; index < samples.length; index += 1) {
    const sample = samples[index];
    if (!Number.isFinite(sample.lon) || !Number.isFinite(sample.lat)) continue;
    const metres = haversineM([lon, lat], [sample.lon, sample.lat]);
    if (metres < bestMetres) {
      bestMetres = metres;
      bestIndex = index;
    }
  }
  return bestIndex >= 0 ? bestIndex : null;
}

/**
 * Elapsed time, cumulative haversine distance, pace, and elevation for one
 * sample. Distance is accumulated over the samples in order so the popup never
 * reports a value the recorder did not produce.
 */
export function sampleSummary(
  samples: MovementSample[],
  index: number,
): SampleSummary | null {
  const sample = samples[index];
  const first = samples[0];
  if (!sample || !first) return null;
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
  return {
    elapsedS: Math.max(0, (sample.tMs - first.tMs) / 1000),
    distanceM,
    paceSecKm:
      typeof speed === 'number' && Number.isFinite(speed) && speed > 0
        ? 1000 / speed
        : null,
    elevationM: sample.eleM,
  };
}

/** Popup DOM built node-by-node; never `setHTML` with recorded values. */
function samplePopupNode(summary: SampleSummary): HTMLDivElement {
  const root = document.createElement('div');
  root.className = 'movement-sample-popup';
  const addRow = (label: string, value: string) => {
    const row = document.createElement('p');
    const key = document.createElement('strong');
    key.textContent = `${label}: `;
    row.appendChild(key);
    row.appendChild(document.createTextNode(value));
    root.appendChild(row);
  };
  addRow('Elapsed', duration(summary.elapsedS));
  addRow('Distance', distance(summary.distanceM));
  addRow('Pace', summary.paceSecKm === null ? '--' : pace(summary.paceSecKm));
  addRow(
    'Elevation',
    summary.elevationM === null
      ? '—'
      : `${Math.round(summary.elevationM)} m`,
  );
  return root;
}

function chevronCollection(
  coordinates: Array<[number, number]>,
  enabled: boolean,
): GeoJSON.FeatureCollection {
  if (!enabled || coordinates.length < 2) return emptyCollection();
  return chevronFeatures(coordinates) as unknown as GeoJSON.FeatureCollection;
}

function highlightCollection(
  range: HighlightRange | null | undefined,
  coordinates: Array<[number, number]>,
): GeoJSON.FeatureCollection {
  if (!range || coordinates.length < 2) return emptyCollection();
  const path = slicePath(coordinates, range.fromM, range.toM);
  if (path.length < 2) return emptyCollection();
  return {
    type: 'FeatureCollection',
    features: [
      {
        type: 'Feature',
        geometry: { type: 'LineString', coordinates: path },
        properties: {},
      },
    ],
  };
}

/**
 * Live overlay shared with the Now view. `track` uses GeoJSON `[lon, lat]`
 * order, matching the recorded route, so one renderer serves both views.
 */
export interface MovementMapLive {
  track: Array<[number, number]>;
  last: {
    lon: number;
    lat: number;
    headingDeg: number | null;
    accuracyM: number | null;
  } | null;
  follow?: boolean;
}

/** Mean-radius degree length, matching `src/modules/movement/lib/geo.ts`. */
const METRES_PER_DEGREE_LAT = 111_194.9;

function metresPerDegreeLon(lat: number): number {
  return METRES_PER_DEGREE_LAT * Math.max(Math.cos((lat * Math.PI) / 180), 0.01);
}

function pointFeature(lon: number, lat: number): GeoJSON.Feature {
  return {
    type: 'Feature',
    geometry: { type: 'Point', coordinates: [lon, lat] },
    properties: {},
  };
}

function liveTrackCollection(track: Array<[number, number]>): GeoJSON.FeatureCollection {
  if (track.length < 2) return emptyCollection();
  return {
    type: 'FeatureCollection',
    features: [
      {
        type: 'Feature',
        geometry: { type: 'LineString', coordinates: track },
        properties: {},
      },
    ],
  };
}

function livePointCollection(live: MovementMapLive | undefined): GeoJSON.FeatureCollection {
  return live?.last
    ? { type: 'FeatureCollection', features: [pointFeature(live.last.lon, live.last.lat)] }
    : emptyCollection();
}

/** Approximate GPS accuracy ring as a closed polygon in lon/lat space. */
function accuracyCollection(live: MovementMapLive | undefined): GeoJSON.FeatureCollection {
  const last = live?.last;
  const radius = last?.accuracyM;
  if (!last || typeof radius !== 'number' || !Number.isFinite(radius) || radius <= 0) {
    return emptyCollection();
  }
  const ring: number[][] = [];
  for (let step = 0; step < 32; step += 1) {
    const angle = (step / 32) * Math.PI * 2;
    ring.push([
      last.lon + (radius * Math.cos(angle)) / metresPerDegreeLon(last.lat),
      last.lat + (radius * Math.sin(angle)) / METRES_PER_DEGREE_LAT,
    ]);
  }
  ring.push([...ring[0]]);
  return {
    type: 'FeatureCollection',
    features: [
      {
        type: 'Feature',
        geometry: { type: 'Polygon', coordinates: [ring] },
        properties: {},
      },
    ],
  };
}

/** Heading arrow: tip along the GPS bearing, base spread behind it. */
function headingCollection(live: MovementMapLive | undefined): GeoJSON.FeatureCollection {
  const last = live?.last;
  const heading = last?.headingDeg;
  if (!last || typeof heading !== 'number' || !Number.isFinite(heading)) {
    return emptyCollection();
  }
  const bearing = (heading * Math.PI) / 180;
  const size = 14;
  const tip: number[] = [
    last.lon + (size * Math.sin(bearing)) / metresPerDegreeLon(last.lat),
    last.lat + (size * Math.cos(bearing)) / METRES_PER_DEGREE_LAT,
  ];
  const baseSize = size * 0.7;
  const corner = (offset: number): number[] => {
    const angle = bearing + Math.PI + offset;
    return [
      last.lon + (baseSize * Math.sin(angle)) / metresPerDegreeLon(last.lat),
      last.lat + (baseSize * Math.cos(angle)) / METRES_PER_DEGREE_LAT,
    ];
  };
  const left = corner(-0.5);
  const right = corner(0.5);
  return {
    type: 'FeatureCollection',
    features: [
      {
        type: 'Feature',
        geometry: { type: 'Polygon', coordinates: [[tip, left, right, [...tip]]] },
        properties: {},
      },
    ],
  };
}

export interface MovementMapCanvasProps {
  route: MovementRoute | null;
  /** The fetched style, already normalized to absolute core-origin assets. */
  style: MapStyleSpec;
  samples: MovementSample[];
  cursorIndex: number | null;
  /**
   * Optional 3D terrain over the style's `dem` source; off by default so the
   * map starts flat. A missing source is a silent no-op.
   */
  terrainEnabled?: boolean;
  /**
   * Overview heatmap mode: when true the line layers hide and a heatmap over
   * points derived from the route coordinates shows instead. Off (the
   * detail-page default) keeps the line exactly as before.
   */
  heatmap?: boolean;
  /** Optional camera follow during replay; off by default. */
  follow?: boolean;
  /** Called with `false` when the user drags the map, ending follow. */
  onFollowChange?: (follow: boolean) => void;
  /**
   * Called with `(lat, lon)` when the user clicks the map. Registered only
   * when present, so maps without a click consumer get no click handling.
   */
  onMapClick?: (lat: number, lon: number) => void;
  /**
   * Called when a `dem`-source error makes terrain unusable, so the page
   * can reset its terrain toggle; the basemap itself stays mounted.
   */
  onTerrainUnavailable?: () => void;
  /** Called when WebGL2 or the style is unavailable, so the page can fall back. */
  onUnavailable: () => void;
  /** Optional live breadcrumb/dot overlay; never affects recorded-session data. */
  live?: MovementMapLive;
  /** Called when the user drags the map, so follow mode can be suspended. */
  onUserPan?: () => void;
  /** Draw direction chevrons along the recorded route. Defaults to false. */
  chevrons?: boolean;
  /** Thicker overlay for the selected split's distance range. */
  highlightRange?: HighlightRange | null;
  /** Called with the nearest sample index when the recorded route is clicked. */
  onSampleSelect?: (index: number) => void;
  /** Show a nearest-sample popup on route clicks; defaults to onSampleSelect. */
  popupSample?: boolean;
}

/**
 * The MapLibre surface. Loaded through `next/dynamic` with `ssr: false` from
 * `MovementMap`; this module must never reach the server bundle.
 *
 * The route is a GeoJSON line with start/end circles and a cursor circle. No
 * symbol layers are used, so no remote glyph or sprite request is possible.
 */
export default function MovementMapCanvas({
  route,
  style,
  samples,
  cursorIndex,
  terrainEnabled = false,
  heatmap = false,
  follow,
  onFollowChange,
  onMapClick,
  onTerrainUnavailable,
  onUnavailable,
  live,
  onUserPan,
  chevrons = false,
  highlightRange = null,
  onSampleSelect,
  popupSample,
}: MovementMapCanvasProps) {
  const showSamplePopup = popupSample ?? Boolean(onSampleSelect);
  const containerRef = useRef<HTMLDivElement | null>(null);
  const mapRef = useRef<MapLibreMap | null>(null);
  const readyRef = useRef(false);
  const cursorFrameRef = useRef(0);
  const latestTerrainEnabledRef = useRef(Boolean(terrainEnabled));
  const latestHeatmapRef = useRef(Boolean(heatmap));
  const latestCursorRef = useRef({ cursorIndex, samples });
  const latestRouteRef = useRef<MovementRoute | null>(route);
  const liveFrameRef = useRef(0);
  const followFrameRef = useRef(0);
  const dataFrameRef = useRef(0);
  const popupRef = useRef<Popup | null>(null);
  const latestLiveRef = useRef(live);
  const unavailableRef = useRef(onUnavailable);
  const userPanRef = useRef(onUserPan);
  const chevronsRef = useRef(chevrons);
  const highlightRef = useRef(highlightRange);
  const sampleInteractionRef = useRef({ onSampleSelect, showSamplePopup });
  useEffect(() => {
    unavailableRef.current = onUnavailable;
  }, [onUnavailable]);
  const terrainUnavailableRef = useRef(onTerrainUnavailable);
  useEffect(() => {
    terrainUnavailableRef.current = onTerrainUnavailable;
  }, [onTerrainUnavailable]);
  const followChangeRef = useRef(onFollowChange);
  useEffect(() => {
    followChangeRef.current = onFollowChange;
  }, [onFollowChange]);
  const mapClickRef = useRef(onMapClick);
  useEffect(() => {
    mapClickRef.current = onMapClick;
  }, [onMapClick]);
  useEffect(() => {
    userPanRef.current = onUserPan;
  }, [onUserPan]);
  useEffect(() => {
    chevronsRef.current = chevrons;
    highlightRef.current = highlightRange;
  }, [chevrons, highlightRange]);
  useEffect(() => {
    sampleInteractionRef.current = { onSampleSelect, showSamplePopup };
  }, [onSampleSelect, showSamplePopup]);

  useEffect(() => {
    const container = containerRef.current;
    if (!container) return;
    if (!hasWebGL2()) {
      unavailableRef.current();
      return;
    }

    configureWorker();

    let map: MapLibreMap;
    try {
      map = new MapLibreMap({
        container,
        style: style as unknown as StyleSpecification,
        center: [0, 0],
        zoom: 2,
        attributionControl: false,
      });
    } catch {
      unavailableRef.current();
      return;
    }
    mapRef.current = map;

    map.on('error', (event) => {
      if (isDemSourceError(event)) {
        // A DEM tile failure (missing/corrupt/non-PMTiles terrain data)
        // must not flip the whole map to the plain-grid fallback: drop
        // terrain, flatten the pitch, and let the page reset its toggle.
        try {
          map.setTerrain(null);
        } catch {
          // Clearing terrain is best-effort; the toggle reset below still
          // names the state honestly.
        }
        try {
          map.easeTo({ pitch: 0 });
        } catch {
          // As above: a throwing ease must not block the toggle reset.
        }
        terrainUnavailableRef.current?.();
        return;
      }
      unavailableRef.current();
    });

    // Dragging is the user's explicit "stop following me" signal. The Now view
    // shows a re-centre chip in response, replay turns camera follow off, and
    // recorded-session maps pass neither handler.
    map.on('dragstart', () => {
      followChangeRef.current?.(false);
      userPanRef.current?.();
    });

    map.on('load', () => {
      readyRef.current = true;
      // A click drops the pending place centre; only registered when the
      // page passed a click consumer.
      if (mapClickRef.current) {
        map.on('click', (event) => {
          const { lat } = event.lngLat;
          const lngLat = event.lngLat as unknown as { lng?: number; lon?: number };
          const lon = lngLat.lng ?? lngLat.lon;
          if (typeof lat !== 'number' || typeof lon !== 'number') return;
          mapClickRef.current?.(lat, lon);
        });
      }
      // Route/samples may have arrived while the style was loading; build
      // the initial collection from the latest props, not the mount-time
      // closure. The route-source effect below rebuilds it after load.
      const latestSamples = latestCursorRef.current.samples;
      const collection = routeCollection(latestRouteRef.current, latestSamples);
      const coordinates = collectionLineCoordinates(collection);
      const gradientStops =
        latestSamples.length >= 2 ? speedGradientStops(latestSamples) : [];
      const heatmapData = heatmapCollection(latestRouteRef.current);
      const heatmapOn = latestHeatmapRef.current;
      const initialLive = latestLiveRef.current;

      map.addSource('movement-route', {
        type: 'geojson',
        lineMetrics: true,
        data: collection,
      });
      map.addSource('movement-chevrons', {
        type: 'geojson',
        data: chevronCollection(coordinates, chevronsRef.current),
      });
      map.addSource('movement-highlight', {
        type: 'geojson',
        data: highlightCollection(highlightRef.current, coordinates),
      });
      map.addSource('movement-cursor', {
        type: 'geojson',
        data: emptyCollection(),
      });
      map.addSource('movement-heatmap', {
        type: 'geojson',
        data: heatmapData,
      });
      map.addSource('movement-live-track', {
        type: 'geojson',
        data: liveTrackCollection(initialLive?.track ?? []),
      });
      map.addSource('movement-live-accuracy', {
        type: 'geojson',
        data: accuracyCollection(initialLive),
      });
      map.addSource('movement-live-point', {
        type: 'geojson',
        data: livePointCollection(initialLive),
      });
      map.addSource('movement-live-heading', {
        type: 'geojson',
        data: headingCollection(initialLive),
      });

      map.addLayer({
        id: 'movement-route-line',
        type: 'line',
        source: 'movement-route',
        filter: ['==', ['geometry-type'], 'LineString'],
        layout: {
          'line-cap': 'round',
          'line-join': 'round',
          visibility: heatmapOn ? 'none' : 'visible',
        },
        paint: {
          ...(gradientStops.length > 0
            ? {
                'line-gradient': [
                  'interpolate',
                  ['linear'],
                  ['line-progress'],
                  ...gradientStops.flat(),
                ],
              }
            : { 'line-color': ROUTE_FALLBACK_COLOUR }),
          'line-width': 4,
          'line-opacity': 0.9,
        },
      });
      // Direction cues and the selected split sit above the route line but
      // below the cursor, so the current position is never hidden.
      map.addLayer({
        id: 'movement-chevrons',
        type: 'fill',
        source: 'movement-chevrons',
        filter: ['==', ['geometry-type'], 'Polygon'],
        paint: { 'fill-color': '#2f8f83', 'fill-opacity': 0.95 },
      });
      map.addLayer({
        id: 'movement-highlight',
        type: 'line',
        source: 'movement-highlight',
        filter: ['==', ['geometry-type'], 'LineString'],
        layout: { 'line-cap': 'round', 'line-join': 'round' },
        paint: {
          'line-color': '#1f2937',
          'line-width': 8,
          'line-opacity': 0.7,
        },
      });
      map.addLayer({
        id: 'movement-heatmap',
        type: 'heatmap',
        source: 'movement-heatmap',
        layout: { visibility: heatmapOn ? 'visible' : 'none' },
        paint: {
          'heatmap-weight': ['get', 'weight'],
          'heatmap-intensity': 0.6,
          'heatmap-radius': [
            'interpolate',
            ['linear'],
            ['zoom'],
            10,
            10,
            14,
            16,
            18,
            24,
          ],
          'heatmap-opacity': 0.75,
          'heatmap-color': [
            'interpolate',
            ['linear'],
            ['heatmap-density'],
            0,
            'rgba(47, 143, 131, 0)',
            0.3,
            '#2f8f83',
            0.6,
            '#e8a33d',
            1,
            '#dc2626',
          ],
        },
      });
      map.addLayer({
        id: 'movement-route-endpoints',
        type: 'circle',
        source: 'movement-route',
        filter: ['==', ['geometry-type'], 'Point'],
        layout: { visibility: heatmapOn ? 'none' : 'visible' },
        paint: {
          'circle-radius': 5,
          'circle-color': [
            'match',
            ['get', 'role'],
            'start',
            '#2f8f83',
            'end',
            '#b91c1c',
            '#ed751a',
          ],
          'circle-stroke-color': '#ffffff',
          'circle-stroke-width': 2,
        },
      });
      map.addLayer({
        id: 'movement-cursor-point',
        type: 'circle',
        source: 'movement-cursor',
        paint: {
          'circle-radius': 7,
          'circle-color': '#1f2937',
          'circle-stroke-color': '#ffffff',
          'circle-stroke-width': 2,
        },
      });

      // Live overlay. These layers are always present but empty on the detail
      // page, so the Now view can start streaming without remounting the map.
      map.addLayer({
        id: 'movement-live-track-line',
        type: 'line',
        source: 'movement-live-track',
        layout: { 'line-cap': 'round', 'line-join': 'round' },
        paint: {
          'line-color': '#ed751a',
          'line-width': 4,
          'line-opacity': 0.95,
        },
      });
      map.addLayer({
        id: 'movement-live-accuracy-fill',
        type: 'fill',
        source: 'movement-live-accuracy',
        paint: { 'fill-color': '#2f8f83', 'fill-opacity': 0.12 },
      });
      map.addLayer({
        id: 'movement-live-accuracy-ring',
        type: 'line',
        source: 'movement-live-accuracy',
        paint: {
          'line-color': '#2f8f83',
          'line-width': 1,
          'line-opacity': 0.6,
        },
      });
      map.addLayer({
        id: 'movement-live-point',
        type: 'circle',
        source: 'movement-live-point',
        paint: {
          'circle-radius': 7,
          'circle-color': '#2f8f83',
          'circle-stroke-color': '#ffffff',
          'circle-stroke-width': 2,
        },
      });
      map.addLayer({
        id: 'movement-live-heading',
        type: 'fill',
        source: 'movement-live-heading',
        paint: { 'fill-color': '#ed751a', 'fill-opacity': 0.9 },
      });

      // A chart hover or a GPS fix can arrive while the style loads; apply the
      // latest data once the sources exist.
      const cursorSource = map.getSource('movement-cursor') as
        | GeoJSONSource
        | undefined;
      void cursorSource?.setData(
        cursorCollection(
          latestCursorRef.current.cursorIndex,
          latestCursorRef.current.samples,
        ),
      );
      const liveNow = latestLiveRef.current;
      const liveSources: Array<[string, GeoJSON.FeatureCollection]> = [
        ['movement-live-track', liveTrackCollection(liveNow?.track ?? [])],
        ['movement-live-accuracy', accuracyCollection(liveNow)],
        ['movement-live-point', livePointCollection(liveNow)],
        ['movement-live-heading', headingCollection(liveNow)],
      ];
      for (const [id, data] of liveSources) {
        const source = map.getSource(id) as GeoJSONSource | undefined;
        void source?.setData(data);
      }

      if (coordinates.length > 0) {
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
          padding: 28,
          maxZoom: 16,
          duration: 0,
        });
      }

      // Terrain may have been requested (prop or toggle) while the style
      // was still loading; apply the latest state once the dem source
      // exists. Disabled is already the flat default, so only an enabled
      // request needs applying here.
      if (latestTerrainEnabledRef.current) {
        applyTerrain(map, true);
      }
      // A tap on the recorded line reads out the closest sample. Popup content
      // is assembled from DOM nodes so recorded values are never parsed as HTML.
      map.on('click', 'movement-route-line', (event) => {
        const interaction = sampleInteractionRef.current;
        if (!interaction.onSampleSelect && !interaction.showSamplePopup) return;
        const currentSamples = latestCursorRef.current.samples;
        const index = nearestSampleIndex(
          currentSamples,
          event.lngLat.lng,
          event.lngLat.lat,
        );
        if (index === null) return;
        interaction.onSampleSelect?.(index);
        if (!interaction.showSamplePopup) return;
        const summary = sampleSummary(currentSamples, index);
        if (!summary) return;
        popupRef.current?.remove();
        popupRef.current = new Popup({ closeButton: true, maxWidth: '260px' })
          .setLngLat([event.lngLat.lng, event.lngLat.lat])
          .setDOMContent(samplePopupNode(summary))
          .addTo(map);
      });
    });

    return () => {
      readyRef.current = false;
      mapRef.current = null;
      popupRef.current?.remove();
      popupRef.current = null;
      if (cursorFrameRef.current) cancelAnimationFrame(cursorFrameRef.current);
      if (liveFrameRef.current) cancelAnimationFrame(liveFrameRef.current);
      if (followFrameRef.current) cancelAnimationFrame(followFrameRef.current);
      if (dataFrameRef.current) cancelAnimationFrame(dataFrameRef.current);
      map.remove();
    };
    // The map is created once per style; route data is applied on load from
    // the latest refs and refreshed by the route-source effect below.
  }, [style]);

  useEffect(() => {
    latestCursorRef.current = { cursorIndex, samples };
    if (!readyRef.current) return;
    const map = mapRef.current;
    const source = map?.getSource('movement-cursor') as
      | GeoJSONSource
      | undefined;
    if (!source) return;

    if (cursorFrameRef.current) cancelAnimationFrame(cursorFrameRef.current);
    cursorFrameRef.current = requestAnimationFrame(() => {
      cursorFrameRef.current = 0;
      void source.setData(cursorCollection(cursorIndex, samples));
      if (!follow || !map) return;
      const sample =
        cursorIndex !== null && cursorIndex >= 0 ? samples[cursorIndex] : undefined;
      if (!sample) return;
      const bounds = map.getBounds?.();
      if (bounds && !bounds.contains([sample.lon, sample.lat])) {
        map.easeTo({ center: [sample.lon, sample.lat], duration: 250 });
      }
    });

    return () => {
      if (cursorFrameRef.current) cancelAnimationFrame(cursorFrameRef.current);
    };
  }, [cursorIndex, samples, follow]);

  // Rebuild the samples-built route line (and its gradient paint) when the
  // route or samples arrive or change after the map has loaded. The load
  // handler above reads `latestRouteRef`/`latestCursorRef` for its first
  // paint; this effect keeps the refs current before load as well.
  useEffect(() => {
    latestRouteRef.current = route;
    if (!readyRef.current) return;
    const map = mapRef.current;
    if (!map) return;
    const source = map.getSource('movement-route') as GeoJSONSource | undefined;
    if (!source) return;

    void source.setData(routeCollection(route, samples));

    const heatmapSource = map.getSource('movement-heatmap') as
      | GeoJSONSource
      | undefined;
    if (heatmapSource) {
      void heatmapSource.setData(heatmapCollection(route));
    }

    const layerExists =
      typeof map.getLayer !== 'function' || map.getLayer('movement-route-line');
    if (!layerExists) return;
    const gradientStops =
      samples.length >= 2 ? speedGradientStops(samples) : [];
    if (gradientStops.length > 0) {
      try {
        map.setPaintProperty('movement-route-line', 'line-gradient', [
          'interpolate',
          ['linear'],
          ['line-progress'],
          ...gradientStops.flat(),
        ] as never);
      } catch {
        // The load handler applies the latest gradient when the layer is
        // created; a failed paint update must not tear down the map.
      }
    } else {
      // Unset any previous gradient first: MapLibre gives `line-gradient`
      // precedence over `line-color`, so setting the colour alone would
      // leave stale stops from an earlier sample set on screen. Keep the
      // unset and the colour set in separate try blocks so a throwing
      // unset cannot skip the colour fallback.
      try {
        map.setPaintProperty(
          'movement-route-line',
          'line-gradient',
          undefined as never,
        );
      } catch {
        // Fall through: the line-color set below must still be attempted.
      }
      try {
        map.setPaintProperty(
          'movement-route-line',
          'line-color',
          ROUTE_FALLBACK_COLOUR,
        );
      } catch {
        // The load handler applies the latest gradient when the layer is
        // created; a failed paint update must not tear down the map.
      }
    }
  }, [route, samples]);

  // Runtime terrain toggle. Mirrors the cursor effect's latest-ref and
  // ready-guard pattern: the ref is updated even before load (the load
  // handler applies it then), and after load each toggle applies directly.
  // No rAF coalescing is needed here — toggles are discrete user actions,
  // unlike the high-frequency cursor moves above.
  useEffect(() => {
    latestTerrainEnabledRef.current = Boolean(terrainEnabled);
    if (!readyRef.current) return;
    const map = mapRef.current;
    if (!map) return;
    applyTerrain(map, Boolean(terrainEnabled));
  }, [terrainEnabled]);

  // Overview mode toggle. Mirrors the terrain effect: the ref is current
  // before load (the load handler reads it), and after load each flip swaps
  // line/heatmap visibility directly. The route effect above keeps both
  // sources' data current regardless of which layer is visible.
  useEffect(() => {
    latestHeatmapRef.current = Boolean(heatmap);
    if (!readyRef.current) return;
    const map = mapRef.current;
    if (!map) return;
    applyHeatmapVisibility(map, Boolean(heatmap));
  }, [heatmap]);

  // Chevrons and split highlights are derived from the route and the selected
  // range. Updating the existing sources keeps the layer order (and the cursor)
  // untouched when the owner selects a different split.
  useEffect(() => {
    if (!readyRef.current) return;
    const map = mapRef.current;
    if (!map) return;
    const coordinates = lineCoordinates(route);
    if (dataFrameRef.current) cancelAnimationFrame(dataFrameRef.current);
    dataFrameRef.current = requestAnimationFrame(() => {
      dataFrameRef.current = 0;
      const chevronSource = map.getSource('movement-chevrons') as
        | GeoJSONSource
        | undefined;
      void chevronSource?.setData(chevronCollection(coordinates, chevrons));
      const highlightSource = map.getSource('movement-highlight') as
        | GeoJSONSource
        | undefined;
      void highlightSource?.setData(
        highlightCollection(highlightRange, coordinates),
      );
    });
    return () => {
      if (dataFrameRef.current) cancelAnimationFrame(dataFrameRef.current);
    };
  }, [route, chevrons, highlightRange]);

  useEffect(() => {
    latestLiveRef.current = live;
    if (!readyRef.current) return;
    const map = mapRef.current;
    if (!map) return;

    if (liveFrameRef.current) cancelAnimationFrame(liveFrameRef.current);
    liveFrameRef.current = requestAnimationFrame(() => {
      liveFrameRef.current = 0;
      const updates: Array<[string, GeoJSON.FeatureCollection]> = [
        ['movement-live-track', liveTrackCollection(live?.track ?? [])],
        ['movement-live-accuracy', accuracyCollection(live)],
        ['movement-live-point', livePointCollection(live)],
        ['movement-live-heading', headingCollection(live)],
      ];
      for (const [id, data] of updates) {
        const source = map.getSource(id) as GeoJSONSource | undefined;
        void source?.setData(data);
      }
    });

    return () => {
      if (liveFrameRef.current) cancelAnimationFrame(liveFrameRef.current);
    };
  }, [live]);

  // Follow is a camera effect, not a layer. A user drag clears `follow` in the
  // Now view; setting it back eases the camera to the newest fix at >= zoom 16.
  useEffect(() => {
    const last = live?.last;
    if (!live?.follow || !last || !readyRef.current) return;
    const map = mapRef.current;
    if (!map || typeof map.easeTo !== 'function') return;

    if (followFrameRef.current) cancelAnimationFrame(followFrameRef.current);
    followFrameRef.current = requestAnimationFrame(() => {
      followFrameRef.current = 0;
      const zoom = typeof map.getZoom === 'function' ? map.getZoom() : 0;
      map.easeTo({ center: [last.lon, last.lat], zoom: Math.max(zoom, 16) });
    });
    return () => {
      if (followFrameRef.current) cancelAnimationFrame(followFrameRef.current);
    };
  }, [live?.follow, live?.last]);

  return (
    <div
      ref={containerRef}
      data-testid="maplibre-canvas"
      className="absolute inset-0 h-full w-full"
    />
  );
}
