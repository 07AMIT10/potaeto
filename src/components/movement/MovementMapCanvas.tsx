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
import { distance, duration, pace } from '@/lib/movement/format';
import { chevronFeatures, haversineM, slicePath } from '@/lib/movement/geo';
import type { MovementRoute, MovementSample } from '@/lib/movement/types';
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

function lineCoordinates(route: MovementRoute | null): Array<[number, number]> {
  if (!route) return [];
  for (const feature of route.features) {
    if (feature.geometry.type === 'LineString') {
      return feature.geometry.coordinates.map(([lon, lat]) => [lon, lat]);
    }
  }
  return [];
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

/** Mean-radius degree length, matching `src/lib/movement/geo.ts`. */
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
  const liveFrameRef = useRef(0);
  const followFrameRef = useRef(0);
  const dataFrameRef = useRef(0);
  const popupRef = useRef<Popup | null>(null);
  const latestCursorRef = useRef({ cursorIndex, samples });
  const latestLiveRef = useRef(live);
  const unavailableRef = useRef(onUnavailable);
  const userPanRef = useRef(onUserPan);
  const chevronsRef = useRef(chevrons);
  const highlightRef = useRef(highlightRange);
  const sampleInteractionRef = useRef({ onSampleSelect, showSamplePopup });
  useEffect(() => {
    unavailableRef.current = onUnavailable;
  }, [onUnavailable]);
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

    const coordinates = lineCoordinates(route);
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

    map.on('error', () => {
      unavailableRef.current();
    });

    // Dragging is the user's explicit "stop following me" signal. The Now view
    // shows a re-centre chip in response; recorded-session maps pass no handler.
    map.on('dragstart', () => {
      userPanRef.current?.();
    });

    map.on('load', () => {
      readyRef.current = true;
      const collection: GeoJSON.FeatureCollection = route
        ? (route as unknown as GeoJSON.FeatureCollection)
        : emptyCollection();
      const initialLive = latestLiveRef.current;

      map.addSource('movement-route', { type: 'geojson', data: collection });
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
        layout: { 'line-cap': 'round', 'line-join': 'round' },
        paint: {
          'line-color': '#ed751a',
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
        id: 'movement-route-endpoints',
        type: 'circle',
        source: 'movement-route',
        filter: ['==', ['geometry-type'], 'Point'],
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
    // The map is created once per style; route data is applied on load and
    // refreshed by the cursor/source effect below.
    // eslint-disable-next-line react-hooks/exhaustive-deps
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
    });

    return () => {
      if (cursorFrameRef.current) cancelAnimationFrame(cursorFrameRef.current);
    };
  }, [cursorIndex, samples]);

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
