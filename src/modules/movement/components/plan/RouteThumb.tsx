import type { PlannedRouteGeometry } from '@/modules/movement/lib/types';

const WIDTH = 120;
const HEIGHT = 72;
const PADDING = 6;

export interface RouteThumbProps {
  geometry: PlannedRouteGeometry;
  className?: string;
}

/** A decorative route trace; longitude is scaled by cos(latitude). */
export function RouteThumb({ geometry, className }: RouteThumbProps) {
  const coordinates = geometry.coordinates.filter(
    ([lon, lat]) =>
      Number.isFinite(lon) && Number.isFinite(lat) &&
      lon >= -180 && lon <= 180 && lat >= -90 && lat <= 90,
  );

  let points = '';
  let start: [number, number] | null = null;
  let end: [number, number] | null = null;
  if (coordinates.length > 0) {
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
    const lonScale = Math.max(
      Math.abs(Math.cos((((minLat + maxLat) / 2) * Math.PI) / 180)),
      0.01,
    );
    const drawWidth = WIDTH - PADDING * 2;
    const drawHeight = HEIGHT - PADDING * 2;
    const scaleX = lonSpan > 0 ? drawWidth / (lonSpan * lonScale) : Infinity;
    const scaleY = latSpan > 0 ? drawHeight / latSpan : Infinity;
    const scale = Number.isFinite(Math.min(scaleX, scaleY))
      ? Math.min(scaleX, scaleY)
      : drawHeight;
    const offsetX = PADDING + (drawWidth - lonSpan * lonScale * scale) / 2;
    const offsetY = PADDING + (drawHeight - latSpan * scale) / 2;
    const project = ([lon, lat]: [number, number]): [number, number] => [
      offsetX + (lon - minLon) * lonScale * scale,
      offsetY + (maxLat - lat) * scale,
    ];

    points = coordinates
      .map((coordinate) => project(coordinate).map((value) => value.toFixed(2)).join(','))
      .join(' ');
    start = project(coordinates[0]);
    end = project(coordinates[coordinates.length - 1]);
  }

  return (
    <svg
      aria-hidden="true"
      focusable="false"
      viewBox={`0 0 ${WIDTH} ${HEIGHT}`}
      preserveAspectRatio="xMidYMid meet"
      className={className ?? 'h-12 w-20 shrink-0'}
    >
      {points && (
        <polyline
          points={points}
          fill="none"
          stroke="#2f8f83"
          strokeWidth={3}
          strokeLinecap="round"
          strokeLinejoin="round"
          vectorEffect="non-scaling-stroke"
        />
      )}
      {start && (
        <circle cx={start[0]} cy={start[1]} r={3} fill="#2f8f83" />
      )}
      {end && (
        <circle cx={end[0]} cy={end[1]} r={3} fill="#b91c1c" />
      )}
    </svg>
  );
}
