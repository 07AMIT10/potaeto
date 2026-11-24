'use client';

import { useEffect, useRef } from 'react';
import {
  Map as MapLibreMap,
  addProtocol,
  setWorkerUrl,
  type GeoJSONSource,
  type StyleSpecification,
} from 'maplibre-gl';
import { Protocol } from 'pmtiles';
import 'maplibre-gl/dist/maplibre-gl.css';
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

export interface MovementMapCanvasProps {
  route: MovementRoute | null;
  /** The fetched style, already normalized to absolute core-origin assets. */
  style: MapStyleSpec;
  samples: MovementSample[];
  cursorIndex: number | null;
  /** Called when WebGL2 or the style is unavailable, so the page can fall back. */
  onUnavailable: () => void;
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
}: MovementMapCanvasProps) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const mapRef = useRef<MapLibreMap | null>(null);
  const readyRef = useRef(false);
  const cursorFrameRef = useRef(0);
  const latestCursorRef = useRef({ cursorIndex, samples });
  const unavailableRef = useRef(onUnavailable);
  useEffect(() => {
    unavailableRef.current = onUnavailable;
  }, [onUnavailable]);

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

    map.on('load', () => {
      readyRef.current = true;
      const collection: GeoJSON.FeatureCollection = route
        ? (route as unknown as GeoJSON.FeatureCollection)
        : emptyCollection();

      map.addSource('movement-route', { type: 'geojson', data: collection });
      map.addSource('movement-cursor', {
        type: 'geojson',
        data: emptyCollection(),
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

      // A chart hover can happen while the style is still loading; apply the
      // latest cursor once the source exists.
      const cursorSource = map.getSource('movement-cursor') as
        | GeoJSONSource
        | undefined;
      void cursorSource?.setData(
        cursorCollection(
          latestCursorRef.current.cursorIndex,
          latestCursorRef.current.samples,
        ),
      );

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
    });

    return () => {
      readyRef.current = false;
      mapRef.current = null;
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

  return (
    <div
      ref={containerRef}
      data-testid="maplibre-canvas"
      className="absolute inset-0 h-full w-full"
    />
  );
}
