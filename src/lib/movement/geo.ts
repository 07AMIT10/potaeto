/**
 * Dependency-free geometry helpers for Movement routes and recorded tracks.
 *
 * Paths use GeoJSON order `[lon, lat]`; fixes use `{ lat, lon }`. Distances are
 * metres and angles are degrees. No browser APIs are used here.
 */

export type LngLat = [number, number];

const EARTH_RADIUS_M = 6_371_008.8;
const DEG_TO_RAD = Math.PI / 180;
const RAD_TO_DEG = 180 / Math.PI;
const METRES_PER_DEGREE = EARTH_RADIUS_M * DEG_TO_RAD;
const WALKING_SPEED_MPS = 1.35;
const CHEVRON_END_MARGIN_M = 20;
const DISTANCE_EPSILON_M = 1e-6;

interface NearestPathPoint {
  segmentIndex: number;
  alongM: number;
  offRouteM: number;
  snapped: LngLat;
}

interface GeoJsonPolygon {
  type: 'Polygon';
  coordinates: LngLat[][];
}

interface GeoJsonFeature {
  type: 'Feature';
  geometry: GeoJsonPolygon;
  properties: { bearing: number };
}

interface GeoJsonFeatureCollection {
  type: 'FeatureCollection';
  features: GeoJsonFeature[];
}

/** Great-circle distance on a sphere with the mean Earth radius. */
export function haversineM(a: LngLat, b: LngLat): number {
  const lat1 = a[1] * DEG_TO_RAD;
  const lat2 = b[1] * DEG_TO_RAD;
  const deltaLat = (b[1] - a[1]) * DEG_TO_RAD;
  const deltaLon = (b[0] - a[0]) * DEG_TO_RAD;
  const sinLat = Math.sin(deltaLat / 2);
  const sinLon = Math.sin(deltaLon / 2);
  const h = sinLat * sinLat + Math.cos(lat1) * Math.cos(lat2) * sinLon * sinLon;
  const clamped = Math.max(0, Math.min(1, h));
  return 2 * EARTH_RADIUS_M * Math.asin(Math.sqrt(clamped));
}

export function pathLengthM(path: LngLat[]): number {
  let total = 0;
  for (let index = 1; index < path.length; index += 1) {
    total += haversineM(path[index - 1], path[index]);
  }
  return total;
}

/** Distance at each vertex, beginning with zero. */
export function cumulativeDistancesM(path: LngLat[]): number[] {
  const cumulative = path.length > 0 ? [0] : [];
  for (let index = 1; index < path.length; index += 1) {
    cumulative.push(cumulative[index - 1] + haversineM(path[index - 1], path[index]));
  }
  return cumulative;
}

function longitudeDelta(a: LngLat, b: LngLat): number {
  let delta = b[0] - a[0];
  while (delta > 180) delta -= 360;
  while (delta < -180) delta += 360;
  return delta;
}

function normalizeLongitude(lon: number): number {
  return ((lon + 180) % 360 + 360) % 360 - 180;
}

function interpolatePoint(a: LngLat, b: LngLat, t: number): LngLat {
  if (t <= 0) return [a[0], a[1]];
  if (t >= 1) return [b[0], b[1]];
  return [
    normalizeLongitude(a[0] + longitudeDelta(a, b) * t),
    a[1] + (b[1] - a[1]) * t,
  ];
}

function distancesFor(path: LngLat[], cumulative?: number[]): number[] {
  return cumulative?.length === path.length ? cumulative : cumulativeDistancesM(path);
}

function clampDistance(value: number, total: number): number {
  if (Number.isNaN(value)) return 0;
  return Math.max(0, Math.min(total, value));
}

function pointAtDistance(
  path: LngLat[],
  distance: number,
  cumulative: number[],
): LngLat {
  if (distance <= 0) return [path[0][0], path[0][1]];
  for (let index = 0; index < cumulative.length; index += 1) {
    if (Math.abs(cumulative[index] - distance) <= DISTANCE_EPSILON_M) {
      return [path[index][0], path[index][1]];
    }
  }
  const total = cumulative[cumulative.length - 1];
  if (distance >= total) {
    const last = path[path.length - 1];
    return [last[0], last[1]];
  }

  let segmentIndex = 0;
  while (
    segmentIndex < path.length - 2
    && distance > cumulative[segmentIndex + 1]
  ) {
    segmentIndex += 1;
  }
  const segmentLength = cumulative[segmentIndex + 1] - cumulative[segmentIndex];
  const t = segmentLength > 0
    ? (distance - cumulative[segmentIndex]) / segmentLength
    : 0;
  return interpolatePoint(path[segmentIndex], path[segmentIndex + 1], t);
}

/**
 * Nearest point on a polyline using a local equirectangular projection for
 * each segment. Along-route distance uses the supplied/great-circle cumulative
 * distances; off-route distance is the great-circle distance to the snap.
 */
export function nearestOnPath(
  path: LngLat[],
  point: LngLat,
  cumulative?: number[],
): NearestPathPoint | null {
  if (path.length < 2) return null;
  const distances = distancesFor(path, cumulative);
  let nearest: NearestPathPoint | null = null;

  for (let index = 0; index < path.length - 1; index += 1) {
    const a = path[index];
    const b = path[index + 1];
    const segmentLengthM = distances[index + 1] - distances[index];
    const lat0 = ((a[1] + b[1]) / 2) * DEG_TO_RAD;
    const lonScale = Math.cos(lat0);
    const bx = longitudeDelta(a, b) * lonScale * METRES_PER_DEGREE;
    const by = (b[1] - a[1]) * METRES_PER_DEGREE;
    const px = longitudeDelta(a, point) * lonScale * METRES_PER_DEGREE;
    const py = (point[1] - a[1]) * METRES_PER_DEGREE;
    const lengthSquared = bx * bx + by * by;
    const projectedT = lengthSquared > 0 ? (px * bx + py * by) / lengthSquared : 0;
    const t = Math.max(0, Math.min(1, projectedT));
    const snapped = interpolatePoint(a, b, t);
    const candidate: NearestPathPoint = {
      segmentIndex: index,
      alongM: distances[index] + segmentLengthM * t,
      offRouteM: haversineM(point, snapped),
      snapped,
    };

    if (nearest === null || candidate.offRouteM < nearest.offRouteM) {
      nearest = candidate;
    }
  }

  return nearest;
}

/**
 * Extract a distance range, including exact interpolated endpoints and every
 * intermediate vertex strictly inside the range. Reversed ranges are swapped.
 */
export function slicePath(
  path: LngLat[],
  fromM: number,
  toM: number,
  cumulative?: number[],
): LngLat[] {
  if (path.length === 0) return [];
  const distances = distancesFor(path, cumulative);
  const total = distances[distances.length - 1];
  const first = clampDistance(fromM, total);
  const last = clampDistance(toM, total);
  const start = Math.min(first, last);
  const end = Math.max(first, last);

  if (start === end) return [pointAtDistance(path, start, distances)];
  const result = [pointAtDistance(path, start, distances)];
  for (let index = 1; index < path.length - 1; index += 1) {
    if (distances[index] > start && distances[index] < end) {
      result.push([path[index][0], path[index][1]]);
    }
  }
  result.push(pointAtDistance(path, end, distances));
  return result;
}

/** Initial great-circle bearing from a to b, clockwise from north. */
export function bearingDeg(a: LngLat, b: LngLat): number {
  const lat1 = a[1] * DEG_TO_RAD;
  const lat2 = b[1] * DEG_TO_RAD;
  const deltaLon = longitudeDelta(a, b) * DEG_TO_RAD;
  const y = Math.sin(deltaLon) * Math.cos(lat2);
  const x = Math.cos(lat1) * Math.sin(lat2)
    - Math.sin(lat1) * Math.cos(lat2) * Math.cos(deltaLon);
  return ((Math.atan2(y, x) * RAD_TO_DEG) + 360) % 360;
}

/**
 * Direction triangles for map rendering. `sizeM` is the distance from the
 * base centre to the tip; the base is the same width. Polygon rings are
 * closed and wound counter-clockwise in lon/lat space.
 */
export function chevronFeatures(
  path: LngLat[],
  options?: { everyM?: number; sizeM?: number },
): GeoJsonFeatureCollection {
  const everyM = options?.everyM ?? 150;
  const sizeM = options?.sizeM ?? 8;
  const features: GeoJsonFeature[] = [];
  if (
    path.length < 2
    || !Number.isFinite(everyM)
    || everyM <= 0
    || !Number.isFinite(sizeM)
    || sizeM <= 0
  ) {
    return { type: 'FeatureCollection', features };
  }

  const cumulative = cumulativeDistancesM(path);
  const total = cumulative[cumulative.length - 1];
  let segmentIndex = 0;

  for (let alongM = everyM; alongM < total - CHEVRON_END_MARGIN_M; alongM += everyM) {
    if (alongM <= CHEVRON_END_MARGIN_M) continue;
    while (
      segmentIndex < path.length - 2
      && alongM >= cumulative[segmentIndex + 1]
    ) {
      segmentIndex += 1;
    }
    const segmentLengthM = cumulative[segmentIndex + 1] - cumulative[segmentIndex];
    if (segmentLengthM <= 0) continue;

    const a = path[segmentIndex];
    const b = path[segmentIndex + 1];
    const t = (alongM - cumulative[segmentIndex]) / segmentLengthM;
    const center = interpolatePoint(a, b, t);
    const bearing = bearingDeg(a, b);
    const bearingRad = bearing * DEG_TO_RAD;
    const forwardEast = Math.sin(bearingRad);
    const forwardNorth = Math.cos(bearingRad);
    const rightEast = Math.cos(bearingRad);
    const rightNorth = -Math.sin(bearingRad);
    const cosLat = Math.max(Math.abs(Math.cos(center[1] * DEG_TO_RAD)), 1e-6);
    const lonPerM = 1 / (METRES_PER_DEGREE * cosLat);
    const latPerM = 1 / METRES_PER_DEGREE;
    const offset = (eastM: number, northM: number): LngLat => [
      normalizeLongitude(center[0] + eastM * lonPerM),
      Math.max(-90, Math.min(90, center[1] + northM * latPerM)),
    ];
    const half = sizeM / 2;
    const tip = offset(sizeM * forwardEast, sizeM * forwardNorth);
    const leftBase = offset(
      -half * forwardEast - half * rightEast,
      -half * forwardNorth - half * rightNorth,
    );
    const rightBase = offset(
      -half * forwardEast + half * rightEast,
      -half * forwardNorth + half * rightNorth,
    );

    features.push({
      type: 'Feature',
      geometry: {
        type: 'Polygon',
        coordinates: [[tip, leftBase, rightBase, tip]],
      },
      properties: { bearing },
    });
  }

  return { type: 'FeatureCollection', features };
}

function streetName(name: string | null | undefined): string {
  return name?.trim() ?? '';
}

function withStreet(text: string, name: string, preposition = 'onto'): string {
  return name ? `${text} ${preposition} ${name}` : text;
}

function turnAction(modifier: string | null | undefined): string {
  switch (modifier) {
    case 'left':
    case 'right':
      return `Turn ${modifier}`;
    case 'slight left':
    case 'slight right':
      return `Bear ${modifier.slice('slight '.length)}`;
    case 'sharp left':
    case 'sharp right':
      return `Turn ${modifier}`;
    case 'uturn':
      return 'Make a U-turn';
    default:
      return 'Turn';
  }
}

function modifierPhrase(modifier: string | null | undefined): string {
  switch (modifier) {
    case 'left':
    case 'right':
      return modifier;
    case 'slight left':
    case 'slight right':
      return `slightly ${modifier.slice('slight '.length)}`;
    case 'sharp left':
    case 'sharp right':
      return modifier;
    case 'slight':
      return 'slightly';
    case 'sharp':
      return 'sharply';
    case 'uturn':
      return 'around';
    default:
      return '';
  }
}

function rampSide(modifier: string | null | undefined): string {
  return modifier === 'left' || modifier === 'right' ? modifier : '';
}

/** Short English instructions for the OSRM maneuver shapes used by Movement. */
export function instructionText(step: {
  type: string;
  modifier?: string | null;
  name?: string | null;
}): string {
  const name = streetName(step.name);
  switch (step.type) {
    case 'depart':
      return name ? `Depart on ${name}` : 'Depart';
    case 'continue':
      return withStreet('Continue', name, 'on');
    case 'turn':
    case 'end of road':
      return withStreet(turnAction(step.modifier), name);
    case 'merge': {
      const modifier = modifierPhrase(step.modifier);
      return withStreet(modifier ? `Merge ${modifier}` : 'Merge', name);
    }
    case 'fork': {
      const modifier = modifierPhrase(step.modifier);
      return withStreet(modifier ? `Keep ${modifier}` : 'Keep', name);
    }
    case 'roundabout': {
      const modifier = modifierPhrase(step.modifier);
      const action = modifier
        ? `Enter the roundabout and turn ${modifier}`
        : 'Enter the roundabout';
      return withStreet(action, name);
    }
    case 'ramp':
    case 'exit': {
      const side = rampSide(step.modifier);
      const action = `Take the ${step.type}${side ? ` on the ${side}` : ''}`;
      return withStreet(action, name);
    }
    case 'arrive':
      return name ? `You have arrived at ${name}` : 'You have arrived';
    default:
      return withStreet('Continue', name, 'on');
  }
}

/** Offline fallback: connect fixes directly, without claiming road snapping. */
export function straightLineRoute(waypoints: { lat: number; lon: number }[]): {
  geometry: { type: 'LineString'; coordinates: LngLat[] };
  distanceM: number;
  durationS: number;
  steps: [];
} {
  const coordinates: LngLat[] = [];
  for (const waypoint of waypoints) {
    const coordinate: LngLat = [waypoint.lon, waypoint.lat];
    const previous = coordinates[coordinates.length - 1];
    if (
      previous === undefined
      || previous[0] !== coordinate[0]
      || previous[1] !== coordinate[1]
    ) {
      coordinates.push(coordinate);
    }
  }

  const distanceM = pathLengthM(coordinates);
  return {
    geometry: { type: 'LineString', coordinates },
    distanceM,
    durationS: distanceM / WALKING_SPEED_MPS,
    steps: [],
  };
}

export function progressPercent(alongM: number, totalM: number): number {
  if (Number.isNaN(alongM) || Number.isNaN(totalM) || totalM <= 0 || alongM <= 0) {
    return 0;
  }
  if (alongM >= totalM) return 100;
  return (alongM / totalM) * 100;
}
