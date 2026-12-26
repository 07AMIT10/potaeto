/**
 * Typed Movement API on top of `CoreClient`.
 *
 * Every call reuses the client's base URL and `credentials: 'include'` (plus
 * the paired-device bearer) so the core authenticates the request. Wire rows
 * are snake_case and are normalized here into the camelCase types in `./types`.
 */

import { CoreClient, CoreError } from '@/lib/core/client';
import type {
  CreateRouteInput,
  ListSessionsParams,
  MovementBulkRoutes,
  MovementEvent,
  MovementEventKind,
  MovementKind,
  MovementPlace,
  MovementPlaceInput,
  MovementPlaceKind,
  MovementPosition,
  MovementRecord,
  MovementRoute,
  MovementRouteFeature,
  MovementSample,
  MovementSession,
  MovementSessionDetail,
  MovementSessionPatch,
  MovementSamples,
  MovementSource,
  MovementSplit,
  MovementStatus,
  MovementSummary,
  MovementSummaryLongest,
  MovementSummaryPeriod,
  MovementTrend,
  MovementTrendWeek,
  PlannedRoute,
  PlannedRouteGeometry,
  PlannedRouteStep,
  RoutePlanInput,
  RoutePlanResult,
  RouteWaypoint,
  RecordsParams,
  RoutesGeoJsonParams,
  SampleParams,
  SummaryParams,
  TrendParams,
} from './types';

type Wire = Record<string, unknown>;

const KINDS: readonly MovementKind[] = ['walk', 'run', 'other'];
const SOURCES: readonly MovementSource[] = ['auto', 'tap', 'manual', 'import'];
const STATUSES: readonly MovementStatus[] = [
  'pending',
  'recorded',
  'candidate',
  'dismissed',
];
const EVENT_KINDS: readonly MovementEventKind[] = [
  'start',
  'pause',
  'resume',
  'stop',
  'gps_gap',
  'auto_start',
  'auto_end',
];
const PLACE_KINDS: readonly MovementPlaceKind[] = [
  'place',
  'home',
  'park',
  'trail',
  'other',
];
const SUMMARY_PERIODS: readonly MovementSummaryPeriod[] = [
  'week',
  'month',
  'year',
  'all',
];

function isRecord(value: unknown): value is Wire {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function wire(value: unknown): Wire {
  return isRecord(value) ? value : {};
}

function oneOf<T extends string>(value: unknown, choices: readonly T[], fallback: T): T {
  return typeof value === 'string' && (choices as readonly string[]).includes(value)
    ? (value as T)
    : fallback;
}

function str(value: unknown): string | null {
  return typeof value === 'string' && value.trim() ? value : null;
}

function text(value: unknown, fallback = ''): string {
  return typeof value === 'string' ? value : fallback;
}

function num(value: unknown, fallback = 0): number {
  const parsed = typeof value === 'string' ? Number(value) : value;
  return typeof parsed === 'number' && Number.isFinite(parsed) ? parsed : fallback;
}

function numOrNull(value: unknown): number | null {
  const parsed = typeof value === 'string' ? Number(value) : value;
  return typeof parsed === 'number' && Number.isFinite(parsed) ? parsed : null;
}

function integer(value: unknown, fallback = 0): number {
  return Math.trunc(num(value, fallback));
}

function integerOrNull(value: unknown): number | null {
  const parsed = numOrNull(value);
  return parsed === null ? null : Math.trunc(parsed);
}

function rowsOf(value: unknown, key: string): unknown[] {
  if (Array.isArray(value)) return value;
  return isRecord(value) && Array.isArray(value[key]) ? value[key] : [];
}

/** Normalize one wire session into the camelCase UI shape. */
export function normalizeMovementSession(raw: unknown): MovementSession {
  const row = wire(raw);
  const createdAt = str(row.created_at) ?? '';
  return {
    id: str(row.id) ?? '',
    userId: str(row.user_id) ?? '',
    kind: oneOf(row.kind, KINDS, 'walk'),
    source: oneOf(row.source, SOURCES, 'auto'),
    status: oneOf(row.status, STATUSES, 'recorded'),
    startedAt: str(row.started_at) ?? '',
    endedAt: str(row.ended_at) ?? '',
    tzOffsetMin: integer(row.tz_offset_min),
    durationS: integer(row.duration_s),
    movingS: integer(row.moving_s),
    distanceM: num(row.distance_m),
    ascentM: num(row.ascent_m),
    descentM: num(row.descent_m),
    avgSpeedMps: numOrNull(row.avg_speed_mps),
    avgPaceSecKm: numOrNull(row.avg_pace_s_km),
    steps: integerOrNull(row.steps),
    cadenceSpm: numOrNull(row.cadence_spm),
    avgHr: integerOrNull(row.avg_hr),
    maxHr: integerOrNull(row.max_hr),
    pointCount: integer(row.point_count),
    confidence: numOrNull(row.confidence),
    placeId: str(row.place_id),
    routeLabel: text(row.route_label),
    note: text(row.note),
    pipelineVer: text(row.pipeline_ver, '1'),
    rawSha256: str(row.raw_sha256),
    rawFormat: str(row.raw_format),
    deviceId: str(row.device_id),
    createdAt,
    updatedAt: str(row.updated_at) ?? createdAt,
  };
}

export function normalizeMovementSplit(raw: unknown): MovementSplit {
  const row = wire(raw);
  return {
    idx: integer(row.idx),
    startMs: integer(row.start_ms),
    endMs: integer(row.end_ms),
    distanceM: num(row.distance_m),
    durationS: integer(row.duration_s),
    avgHr: integerOrNull(row.avg_hr),
    ascentM: num(row.ascent_m),
  };
}

export function normalizeMovementEvent(raw: unknown): MovementEvent {
  const row = wire(raw);
  return {
    tMs: integer(row.t_ms),
    kind: oneOf(row.kind, EVENT_KINDS, 'start'),
    payload: isRecord(row.payload) ? row.payload : {},
  };
}

export function normalizeMovementPlace(raw: unknown): MovementPlace {
  const row = wire(raw);
  return {
    id: str(row.id) ?? '',
    name: text(row.name, 'Unnamed place'),
    lat: num(row.lat),
    lon: num(row.lon),
    radiusM: integer(row.radius_m, 150),
    kind: oneOf(row.kind, PLACE_KINDS, 'place'),
  };
}

export function normalizeMovementSummary(raw: unknown): MovementSummary {
  const row = wire(raw);
  return {
    fromDate: text(row.from_date),
    toDate: text(row.to_date),
    sessions: integer(row.sessions),
    activeDays: integer(row.active_days),
    movingS: integer(row.moving_s),
    distanceM: num(row.distance_m),
    longest: normalizeLongest(row.longest),
    candidateCount: integer(row.candidate_count),
  };
}

function normalizeLongest(raw: unknown): MovementSummaryLongest | null {
  if (!isRecord(raw)) return null;
  return {
    activityId: str(raw.activity_id) ?? '',
    startedAt: str(raw.started_at) ?? '',
    movingS: integer(raw.moving_s),
    distanceM: num(raw.distance_m),
  };
}

export function normalizeMovementTrend(raw: unknown): MovementTrend {
  return {
    weeks: rowsOf(raw, 'weeks').map((row): MovementTrendWeek => {
      const week = wire(row);
      return {
        startDate: text(week.start_date),
        sessions: integer(week.sessions),
        movingS: integer(week.moving_s),
        distanceM: num(week.distance_m),
        activeDays: integer(week.active_days),
      };
    }),
  };
}

export function normalizeMovementRecord(raw: unknown): MovementRecord {
  const row = wire(raw);
  return {
    name: text(row.name),
    value: num(row.value),
    unit: text(row.unit),
    activityId: str(row.activity_id) ?? '',
    startedAt: str(row.started_at) ?? '',
  };
}

export function normalizeMovementSample(raw: unknown): MovementSample {
  const row = wire(raw);
  return {
    tMs: integer(row.t_ms),
    lat: num(row.lat),
    lon: num(row.lon),
    eleM: numOrNull(row.ele_m),
    // Null-tolerant: an older core omits distance_m; never fabricate 0.
    distanceM: numOrNull(row.distance_m),
    speedMps: numOrNull(row.speed_mps),
  };
}

function position(raw: unknown): MovementPosition | null {
  if (!Array.isArray(raw) || raw.length < 2) return null;
  const lon = numOrNull(raw[0]);
  const lat = numOrNull(raw[1]);
  if (lon === null || lat === null) return null;
  const ele = raw.length > 2 ? numOrNull(raw[2]) : null;
  return ele === null ? [lon, lat] : [lon, lat, ele];
}

function normalizeRouteFeature(raw: unknown): MovementRouteFeature | null {
  const feature = wire(raw);
  const geometry = wire(feature.geometry);
  const properties = wire(feature.properties);
  const startedAt = str(properties.started_at);
  const kind =
    typeof properties.kind === 'string' &&
    (KINDS as readonly string[]).includes(properties.kind)
      ? (properties.kind as MovementKind)
      : null;
  const base: MovementRouteFeature['properties'] = {
    activityId: str(properties.activity_id) ?? '',
    ...(startedAt !== null ? { startedAt } : {}),
    ...(kind !== null ? { kind } : {}),
    ...(properties.point_count !== undefined
      ? { pointCount: integer(properties.point_count) }
      : {}),
    ...(properties.role === 'start' || properties.role === 'end'
      ? { role: properties.role }
      : {}),
  };

  if (geometry.type === 'LineString' && Array.isArray(geometry.coordinates)) {
    const coordinates = geometry.coordinates
      .map(position)
      .filter((point): point is MovementPosition => point !== null);
    return {
      type: 'Feature',
      geometry: { type: 'LineString', coordinates },
      properties: base,
    };
  }
  if (geometry.type === 'Point') {
    const point = position(geometry.coordinates);
    if (!point) return null;
    return {
      type: 'Feature',
      geometry: { type: 'Point', coordinates: point },
      properties: base,
    };
  }
  return null;
}

/** Normalize the route GeoJSON; unknown geometries are dropped, not guessed. */
export function normalizeMovementRoute(raw: unknown): MovementRoute {
  return {
    type: 'FeatureCollection',
    features: rowsOf(raw, 'features')
      .map(normalizeRouteFeature)
      .filter((feature): feature is MovementRouteFeature => feature !== null),
  };
}

/** Normalize bulk routes; foreign members ride alongside the collection. */
export function normalizeMovementBulkRoutes(raw: unknown): MovementBulkRoutes {
  const row = wire(raw);
  return {
    collection: normalizeMovementRoute(raw),
    sessionCount: integer(row.session_count),
    truncated: row.truncated === true,
    totalPoints: integer(row.total_points),
  };
}

function sessionBody(patch: MovementSessionPatch): Wire {
  const body: Wire = {};
  if (patch.note !== undefined) body.note = patch.note;
  if (patch.kind !== undefined) body.kind = patch.kind;
  if (patch.routeLabel !== undefined) body.route_label = patch.routeLabel;
  if (patch.status !== undefined) body.status = patch.status;
  if (patch.placeId !== undefined) body.place_id = patch.placeId;
  return body;
}

function placeBody(input: MovementPlaceInput): Wire {
  const body: Wire = {
    name: input.name,
    lat: input.lat,
    lon: input.lon,
  };
  if (input.radiusM !== undefined) body.radius_m = input.radiusM;
  if (input.kind !== undefined) body.kind = input.kind;
  return body;
}

function routePosition(raw: unknown): [number, number] | null {
  if (!Array.isArray(raw) || raw.length < 2) return null;
  const lon = numOrNull(raw[0]);
  const lat = numOrNull(raw[1]);
  if (
    lon === null || lat === null ||
    lon < -180 || lon > 180 || lat < -90 || lat > 90
  ) {
    return null;
  }
  return [lon, lat];
}

function routeWaypoint(raw: unknown): RouteWaypoint | null {
  const row = wire(raw);
  const lat = numOrNull(row.lat);
  const lon = numOrNull(row.lon);
  if (
    lat === null || lon === null ||
    lat < -90 || lat > 90 || lon < -180 || lon > 180
  ) {
    return null;
  }
  return { lat, lon };
}

function normalizePlannedRouteGeometry(raw: unknown): PlannedRouteGeometry {
  const row = wire(raw);
  return {
    type: 'LineString',
    coordinates: Array.isArray(row.coordinates)
      ? row.coordinates
          .map(routePosition)
          .filter((point): point is [number, number] => point !== null)
      : [],
  };
}

/** Invalid steps are dropped; optional text/maneuver fields degrade safely. */
export function normalizePlannedRouteStep(raw: unknown): PlannedRouteStep | null {
  const row = wire(raw);
  const location = routePosition(row.location);
  if (!location) return null;
  return {
    index: integer(row.index),
    distanceM: num(row.distanceM ?? row.distance_m),
    durationS: num(row.durationS ?? row.duration_s),
    name: text(row.name),
    type: text(row.type, 'continue'),
    modifier: str(row.modifier),
    location,
  };
}

export function normalizeRoutePlanResult(raw: unknown): RoutePlanResult {
  const row = wire(raw);
  return {
    geometry: normalizePlannedRouteGeometry(row.geometry),
    distanceM: num(row.distanceM ?? row.distance_m),
    durationS: num(row.durationS ?? row.duration_s),
    steps: rowsOf(row.steps, 'steps')
      .map(normalizePlannedRouteStep)
      .filter((step): step is PlannedRouteStep => step !== null),
    waypoints: rowsOf(row.waypoints, 'waypoints')
      .map(routePosition)
      .filter((point): point is [number, number] => point !== null),
    provider: str(row.provider) ?? 'osrm',
  };
}

export function normalizePlannedRoute(raw: unknown): PlannedRoute {
  const row = wire(raw);
  const createdAt = str(row.createdAt) ?? '';
  return {
    id: str(row.id) ?? '',
    userId: str(row.userId) ?? '',
    name: text(row.name),
    profile: 'foot',
    waypoints: rowsOf(row.waypoints, 'waypoints')
      .map(routeWaypoint)
      .filter((point): point is RouteWaypoint => point !== null),
    geometry: normalizePlannedRouteGeometry(row.geometry),
    steps: rowsOf(row.steps, 'steps')
      .map(normalizePlannedRouteStep)
      .filter((step): step is PlannedRouteStep => step !== null),
    distanceM: num(row.distanceM ?? row.distance_m),
    durationS: num(row.durationS ?? row.duration_s),
    createdAt,
    updatedAt: str(row.updatedAt) ?? createdAt,
  };
}

function routePlanBody(input: RoutePlanInput): Wire {
  return {
    profile: input.profile ?? 'foot',
    waypoints: input.waypoints.map(({ lat, lon }) => ({ lat, lon })),
  };
}

function createRouteBody(input: CreateRouteInput): Wire {
  return {
    name: input.name,
    profile: input.profile ?? 'foot',
    waypoints: input.waypoints.map(({ lat, lon }) => ({ lat, lon })),
    geometry: input.geometry,
    steps: input.steps.map((step) => ({
      index: step.index,
      distance_m: step.distanceM,
      duration_s: step.durationS,
      name: step.name,
      type: step.type,
      modifier: step.modifier,
      location: step.location,
    })),
    distance_m: input.distanceM,
    duration_s: Math.max(0, Math.round(input.durationS)),
  };
}

async function errorMessage(response: Response, fallback: string): Promise<string> {
  try {
    const body = (await response.json()) as { detail?: unknown };
    if (typeof body.detail === 'string' && body.detail.trim()) {
      return body.detail;
    }
    if (isRecord(body.detail)) {
      const message = str(body.detail.message);
      if (message) return message;
      const code = str(body.detail.code);
      if (code) return code;
    }
  } catch {
    // Not JSON: keep the status-based fallback.
  }
  return fallback;
}

async function requestJson<T>(
  client: CoreClient,
  path: string,
  init?: RequestInit,
): Promise<T> {
  const response = await client.fetch(path, init);
  if (!response.ok) {
    throw new CoreError(
      await errorMessage(response, `${path} failed (${response.status})`),
      response.status,
    );
  }
  return (await response.json()) as T;
}

function query(params: Record<string, string | number | undefined>): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value === undefined || value === '') continue;
    search.set(key, String(value));
  }
  const suffix = search.toString();
  return suffix ? `?${suffix}` : '';
}

export class MovementApi {
  constructor(private readonly client: CoreClient) {}

  getClient(): CoreClient {
    return this.client;
  }

  /** List sessions; the core defaults to `status=recorded`. */
  async listSessions(params: ListSessionsParams = {}): Promise<MovementSession[]> {
    const suffix = query({
      status: params.status,
      kind: params.kind,
      from: params.from,
      to: params.to,
      place_id: params.placeId,
      q: params.q?.trim() || undefined,
      limit: params.limit,
      offset: params.offset,
    });
    const raw = await requestJson<unknown>(
      this.client,
      `/v1/movement/sessions${suffix}`,
    );
    return rowsOf(raw, 'sessions').map(normalizeMovementSession);
  }

  /** One session with its derived splits, event timeline, and place. */
  async getSession(sessionId: string): Promise<MovementSessionDetail> {
    const body = wire(
      await requestJson<unknown>(
        this.client,
        `/v1/movement/sessions/${encodeURIComponent(sessionId)}`,
      ),
    );
    return {
      ...normalizeMovementSession(body),
      laps: rowsOf(body.laps, 'laps').map(normalizeMovementSplit),
      events: rowsOf(body.events, 'events').map(normalizeMovementEvent),
      place: isRecord(body.place) ? normalizeMovementPlace(body.place) : null,
    };
  }

  /** Totals over recorded sessions for a period or an explicit date range. */
  async summary(params: SummaryParams = {}): Promise<MovementSummary> {
    const suffix = query({
      period: oneOf(params.period, SUMMARY_PERIODS, 'week'),
      from: params.from,
      to: params.to,
      tz: params.tz,
    });
    return normalizeMovementSummary(
      await requestJson<unknown>(this.client, `/v1/movement/summary${suffix}`),
    );
  }

  /** Monday-anchored weekly buckets, oldest first. */
  async trend(params: TrendParams = {}): Promise<MovementTrend> {
    const suffix = query({
      weeks: params.weeks,
      tz: params.tz,
    });
    return normalizeMovementTrend(
      await requestJson<unknown>(this.client, `/v1/movement/trend${suffix}`),
    );
  }

  /** Personal bests: longest duration, longest distance, fastest run pace. */
  async records(params: RecordsParams = {}): Promise<MovementRecord[]> {
    const suffix = query({ tz: params.tz });
    const raw = await requestJson<unknown>(
      this.client,
      `/v1/movement/records${suffix}`,
    );
    return rowsOf(raw, 'records').map(normalizeMovementRecord);
  }

  /** The owner's named places, by name. */
  async places(): Promise<MovementPlace[]> {
    const raw = await requestJson<unknown>(this.client, '/v1/movement/places');
    return rowsOf(raw, 'places').map(normalizeMovementPlace);
  }

  /** Name a place once; sessions are then labelled by containment. */
  async createPlace(input: MovementPlaceInput): Promise<MovementPlace> {
    const raw = await requestJson<unknown>(this.client, '/v1/movement/places', {
      method: 'POST',
      body: JSON.stringify(placeBody(input)),
    });
    return normalizeMovementPlace(raw);
  }

  /** Edit display fields; `placeId: ''` clears the place, omitted fields stay. */
  async updateSession(
    sessionId: string,
    patch: MovementSessionPatch,
  ): Promise<MovementSession> {
    const raw = await requestJson<unknown>(
      this.client,
      `/v1/movement/sessions/${encodeURIComponent(sessionId)}`,
      {
        method: 'PATCH',
        body: JSON.stringify(sessionBody(patch)),
      },
    );
    return normalizeMovementSession(raw);
  }

  /** Hard-delete a session; a missing id is treated as already gone. */
  async deleteSession(sessionId: string): Promise<void> {
    const path = `/v1/movement/sessions/${encodeURIComponent(sessionId)}`;
    const response = await this.client.fetch(path, { method: 'DELETE' });
    if (!response.ok && response.status !== 404) {
      throw new CoreError(
        await errorMessage(response, `delete session failed (${response.status})`),
        response.status,
      );
    }
  }

  /** The full recorded route as a GeoJSON FeatureCollection (never trimmed). */
  async routeGeoJson(sessionId: string): Promise<MovementRoute> {
    return normalizeMovementRoute(
      await requestJson<unknown>(
        this.client,
        `/v1/movement/sessions/${encodeURIComponent(sessionId)}/route.geojson`,
      ),
    );
  }

  /** Every matching route for the overview, capped per route by the core. */
  async routesGeoJson(
    params: RoutesGeoJsonParams = {},
  ): Promise<MovementBulkRoutes> {
    const suffix = query({
      status: params.status,
      from: params.from,
      to: params.to,
      kind: params.kind,
      max_points_per_route: params.maxPointsPerRoute,
    });
    return normalizeMovementBulkRoutes(
      await requestJson<unknown>(
        this.client,
        `/v1/movement/routes.geojson${suffix}`,
      ),
    );
  }

  /** A decimated series for charts only; the core caps `maxPoints` at 10 000. */
  async samples(
    sessionId: string,
    params: SampleParams = {},
  ): Promise<MovementSamples> {
    const suffix = query({
      stride: params.stride ?? 1,
      max_points: params.maxPoints ?? 3000,
    });
    const body = wire(
      await requestJson<unknown>(
        this.client,
        `/v1/movement/sessions/${encodeURIComponent(sessionId)}/samples${suffix}`,
      ),
    );
    return {
      samples: rowsOf(body.samples, 'samples').map(normalizeMovementSample),
      stride: integer(body.stride, 1),
    };
  }

  /** Snap 2–25 ordered waypoints to the configured foot router. */
  async planRoute(
    input: RoutePlanInput,
    signal?: AbortSignal,
  ): Promise<RoutePlanResult> {
    return normalizeRoutePlanResult(
      await requestJson<unknown>(this.client, '/v1/movement/routes/plan', {
        method: 'POST',
        body: JSON.stringify(routePlanBody(input)),
        ...(signal ? { signal } : {}),
      }),
    );
  }

  /** The owner's saved routes, newest first. */
  async listRoutes(): Promise<PlannedRoute[]> {
    const raw = await requestJson<unknown>(this.client, '/v1/movement/routes');
    return rowsOf(raw, 'routes').map(normalizePlannedRoute);
  }

  async getRoute(id: string): Promise<PlannedRoute> {
    return normalizePlannedRoute(
      await requestJson<unknown>(
        this.client,
        `/v1/movement/routes/${encodeURIComponent(id)}`,
      ),
    );
  }

  /** Save either a snapped route or an honestly labelled direct-line fallback. */
  async createRoute(input: CreateRouteInput): Promise<PlannedRoute> {
    return normalizePlannedRoute(
      await requestJson<unknown>(this.client, '/v1/movement/routes', {
        method: 'POST',
        body: JSON.stringify(createRouteBody(input)),
      }),
    );
  }

  async renameRoute(id: string, name: string): Promise<PlannedRoute> {
    return normalizePlannedRoute(
      await requestJson<unknown>(
        this.client,
        `/v1/movement/routes/${encodeURIComponent(id)}`,
        {
          method: 'PATCH',
          body: JSON.stringify({ name }),
        },
      ),
    );
  }

  /** Hard-delete a route; an already-gone id is treated as success. */
  async deleteRoute(id: string): Promise<void> {
    const path = `/v1/movement/routes/${encodeURIComponent(id)}`;
    const response = await this.client.fetch(path, { method: 'DELETE' });
    if (!response.ok && response.status !== 404) {
      throw new CoreError(
        await errorMessage(response, `delete route failed (${response.status})`),
        response.status,
      );
    }
  }
}
