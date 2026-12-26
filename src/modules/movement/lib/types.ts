/**
 * Domain types for Movement, the owner's private activity archive.
 *
 * The FastAPI core speaks snake_case and SI units (metres, seconds, m/s);
 * `MovementApi` normalizes wire rows into these camelCase shapes. Keep this
 * file free of React and fetch so pages, components, and tests can share it.
 */

export type MovementKind = 'walk' | 'run' | 'other';
export type MovementSource = 'auto' | 'tap' | 'manual' | 'import';
export type MovementStatus = 'pending' | 'recorded' | 'candidate' | 'dismissed';
export type MovementPlaceKind = 'place' | 'home' | 'park' | 'trail' | 'other';
export type MovementEventKind =
  | 'start'
  | 'pause'
  | 'resume'
  | 'stop'
  | 'gps_gap'
  | 'auto_start'
  | 'auto_end';
export type MovementSummaryPeriod = 'week' | 'month' | 'year' | 'all';

/** One session row from `/v1/movement/sessions`. */
export interface MovementSession {
  id: string;
  userId: string;
  kind: MovementKind;
  source: MovementSource;
  status: MovementStatus;
  /** UTC ISO-8601 start instant. */
  startedAt: string;
  /** UTC ISO-8601 end instant. */
  endedAt: string;
  /** Minutes east of UTC at the session's location (display only). */
  tzOffsetMin: number;
  durationS: number;
  movingS: number;
  distanceM: number;
  ascentM: number;
  descentM: number;
  avgSpeedMps: number | null;
  /** Moving seconds per kilometre; null when the pipeline could not compute it. */
  avgPaceSecKm: number | null;
  steps: number | null;
  cadenceSpm: number | null;
  /** Reserved: NULL in v1. */
  avgHr: number | null;
  /** Reserved: NULL in v1. */
  maxHr: number | null;
  pointCount: number;
  confidence: number | null;
  placeId: string | null;
  routeLabel: string;
  note: string;
  pipelineVer: string;
  rawSha256: string | null;
  rawFormat: string | null;
  deviceId: string | null;
  createdAt: string;
  updatedAt: string;
}

/** One derived split (a 1 km lap, final partial lap kept). */
export interface MovementSplit {
  idx: number;
  startMs: number;
  endMs: number;
  distanceM: number;
  durationS: number;
  avgHr: number | null;
  ascentM: number;
}

/** One stored timeline event. */
export interface MovementEvent {
  tMs: number;
  kind: MovementEventKind;
  payload: Record<string, unknown>;
}

/** A named place; sessions are labelled by containment. */
export interface MovementPlace {
  id: string;
  name: string;
  /** Decimal degrees; only the owner's core sees this. */
  lat: number;
  lon: number;
  radiusM: number;
  kind: MovementPlaceKind;
}

/** One session plus its derived laps, event timeline, and resolved place. */
export interface MovementSessionDetail extends MovementSession {
  laps: MovementSplit[];
  events: MovementEvent[];
  place: MovementPlace | null;
}

/** The session with the most moving time in a summary window. */
export interface MovementSummaryLongest {
  activityId: string;
  startedAt: string;
  movingS: number;
  distanceM: number;
}

/** Totals for one local date range; non-recorded rows never count. */
export interface MovementSummary {
  fromDate: string;
  toDate: string;
  sessions: number;
  activeDays: number;
  movingS: number;
  distanceM: number;
  longest: MovementSummaryLongest | null;
  candidateCount: number;
}

/** One Monday-anchored bucket of the weekly trend. */
export interface MovementTrendWeek {
  startDate: string;
  sessions: number;
  movingS: number;
  distanceM: number;
  activeDays: number;
}

/** Weekly buckets, oldest first. */
export interface MovementTrend {
  weeks: MovementTrendWeek[];
}

/** One personal best with the activity that holds it. */
export interface MovementRecord {
  name: string;
  value: number;
  unit: string;
  activityId: string;
  startedAt: string;
}

/** One decimated chart sample. */
export interface MovementSample {
  tMs: number;
  lat: number;
  lon: number;
  eleM: number | null;
  /**
   * Cumulative gated metres; null when an older core omits `distance_m`.
   * Optional because live-track samples never carry it.
   */
  distanceM?: number | null;
  speedMps: number | null;
}

/** A decimated series plus the stride the server actually applied. */
export interface MovementSamples {
  samples: MovementSample[];
  stride: number;
}

export type MovementPosition = [number, number] | [number, number, number];

export interface MovementLineGeometry {
  type: 'LineString';
  /** `[lon, lat]` or `[lon, lat, ele]`, per GeoJSON. */
  coordinates: MovementPosition[];
}

export interface MovementPointGeometry {
  type: 'Point';
  coordinates: MovementPosition;
}

export interface MovementRouteFeatureProperties {
  activityId: string;
  /** Bulk routes only: the session's UTC ISO-8601 start instant. */
  startedAt?: string;
  /** Bulk routes only: the session kind. */
  kind?: MovementKind;
  /** Returned (decimated) point count for this feature, not the stored total. */
  pointCount?: number;
  role?: 'start' | 'end';
}

/** The route as a GeoJSON FeatureCollection (LineString plus start/end). */
export interface MovementRouteFeature {
  type: 'Feature';
  geometry: MovementLineGeometry | MovementPointGeometry;
  properties: MovementRouteFeatureProperties;
}

export interface MovementRoute {
  type: 'FeatureCollection';
  features: MovementRouteFeature[];
}

/** Bulk overview routes plus the core's foreign-member budget counters. */
export interface MovementBulkRoutes {
  collection: MovementRoute;
  sessionCount: number;
  truncated: boolean;
  totalPoints: number;
}

/** Chat card contract: ids and display strings only, never coordinates. */
/** The chat wire card lives in the core contract; re-exported for module callers. */
export type { MovementCard } from '@/lib/core/types';

/** The spec names the chat payload `MovementRouteCard`; it is the same shape. */
export type MovementRouteCard = import('@/lib/core/types').MovementCard;

/** Filters accepted by `MovementApi.listSessions`. */
export interface ListSessionsParams {
  /** Inclusive local start date (`YYYY-MM-DD`). */
  from?: string;
  /** Inclusive local end date (`YYYY-MM-DD`). */
  to?: string;
  kind?: MovementKind;
  status?: MovementStatus | 'all';
  placeId?: string;
  q?: string;
  limit?: number;
  offset?: number;
}

/** Window accepted by `MovementApi.summary`. */
export interface SummaryParams {
  period?: MovementSummaryPeriod;
  from?: string;
  to?: string;
  /** IANA zone name; the core falls back to its configured zone. */
  tz?: string;
}

/** Options for `MovementApi.trend`. */
export interface TrendParams {
  weeks?: number;
  tz?: string;
}

/** Options for `MovementApi.records`. */
export interface RecordsParams {
  tz?: string;
}

/** Options for `MovementApi.samples`; `maxPoints` is capped at 10 000. */
export interface SampleParams {
  stride?: number;
  maxPoints?: number;
}

/** Options for `MovementApi.routesGeoJson`; the core defaults to recorded. */
export interface RoutesGeoJsonParams {
  status?: MovementStatus | 'all';
  /** Inclusive local start date (`YYYY-MM-DD`). */
  from?: string;
  /** Inclusive local end date (`YYYY-MM-DD`). */
  to?: string;
  kind?: MovementKind;
  /** Per-route point cap; the core clamps it. */
  maxPointsPerRoute?: number;
}

/** Display-only fields; an omitted field is left unchanged by the core. */
export interface MovementSessionPatch {
  note?: string;
  kind?: MovementKind;
  routeLabel?: string;
  status?: Exclude<MovementStatus, 'pending'>;
  /** `''` clears the place; omit to leave it unchanged. */
  placeId?: string;
}

/** Body for naming a place. */
export interface MovementPlaceInput {
  name: string;
  lat: number;
  lon: number;
  radiusM?: number;
  kind?: MovementPlaceKind;
}

/** One ordered point in a planned walking route. */
export interface RouteWaypoint {
  lat: number;
  lon: number;
}

export type RouteProfile = 'foot';

/** A planned LineString uses GeoJSON `[lon, lat]` order. */
export interface PlannedRouteGeometry {
  type: 'LineString';
  coordinates: Array<[number, number]>;
}

/** One normalized router maneuver. */
export interface PlannedRouteStep {
  index: number;
  distanceM: number;
  durationS: number;
  name: string;
  type: string;
  modifier: string | null;
  location: [number, number];
}

/** Input for the server-side foot-router proxy. */
export interface RoutePlanInput {
  profile?: RouteProfile;
  waypoints: RouteWaypoint[];
}

/** A snapped route returned by `/v1/movement/routes/plan`. */
export interface RoutePlanResult {
  geometry: PlannedRouteGeometry;
  distanceM: number;
  durationS: number;
  steps: PlannedRouteStep[];
  /** Snapped waypoints in GeoJSON `[lon, lat]` order. */
  waypoints: Array<[number, number]>;
  provider: string;
}

/** A route persisted by the core. Fallback/direct lines use the same shape. */
export interface PlannedRoute {
  id: string;
  userId: string;
  name: string;
  profile: RouteProfile;
  waypoints: RouteWaypoint[];
  geometry: PlannedRouteGeometry;
  steps: PlannedRouteStep[];
  distanceM: number;
  durationS: number;
  createdAt: string;
  updatedAt: string;
}

/** Body for saving a snapped or direct-line route. */
export interface CreateRouteInput {
  name: string;
  profile?: RouteProfile;
  waypoints: RouteWaypoint[];
  geometry: PlannedRouteGeometry;
  steps: PlannedRouteStep[];
  distanceM: number;
  durationS: number;
}
