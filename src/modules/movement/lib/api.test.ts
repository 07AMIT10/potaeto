import { afterEach, describe, expect, it, vi } from 'vitest';
import { CoreClient, CoreError } from '@/lib/core/client';
import {
  MovementApi,
  normalizePlannedRoute,
  normalizePlannedRouteStep,
  normalizeRoutePlanResult,
} from './api';
import { format } from './format';
import type { PlannedRouteGeometry, PlannedRouteStep } from './types';

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

function client(): CoreClient {
  return new CoreClient({ baseUrl: 'http://core' });
}

function fetchMock(body: unknown, status = 200) {
  const mock = vi.fn().mockResolvedValue(jsonResponse(body, status));
  vi.stubGlobal('fetch', mock);
  return mock;
}

function fetchOnce(response: Response) {
  const mock = vi.fn().mockResolvedValue(response);
  vi.stubGlobal('fetch', mock);
  return mock;
}

function sessionWire(overrides: Record<string, unknown> = {}) {
  return {
    id: 'act_1',
    user_id: 'u1',
    kind: 'walk',
    source: 'tap',
    status: 'recorded',
    started_at: '2026-01-01T23:30:00+00:00',
    ended_at: '2026-01-02T00:12:00+00:00',
    tz_offset_min: 120,
    duration_s: 3725,
    moving_s: 3218,
    distance_m: 3218.4,
    ascent_m: 12.5,
    descent_m: 9.0,
    avg_speed_mps: 1.34,
    avg_pace_s_km: 330,
    steps: 4021,
    cadence_spm: 108.5,
    avg_hr: null,
    max_hr: null,
    point_count: 640,
    confidence: 0.98,
    place_id: 'plc_1',
    route_label: 'morning loop',
    note: '',
    pipeline_ver: '1',
    raw_sha256: null,
    raw_format: null,
    device_id: null,
    created_at: '2026-01-02T00:12:05+00:00',
    updated_at: '2026-01-02T00:12:05+00:00',
    ...overrides,
  };
}

function placeWire(overrides: Record<string, unknown> = {}) {
  return {
    id: 'plc_1',
    name: 'Home',
    lat: 10.0,
    lon: 20.0,
    radius_m: 150,
    kind: 'home',
    ...overrides,
  };
}

afterEach(() => {
  vi.unstubAllGlobals();
  localStorage.clear();
});

describe('movement format', () => {
  it('formats duration as h:mm:ss past an hour and m:ss below', () => {
    expect(format.duration(3725)).toBe('1:02:05');
    expect(format.duration(125)).toBe('2:05');
    expect(format.duration(0)).toBe('0:00');
    expect(format.duration(null)).toBe('—');
  });

  it('formats distance in kilometres with one decimal', () => {
    expect(format.distance(3218)).toBe('3.2 km');
    expect(format.distance(840)).toBe('840 m');
    expect(format.distance(999.4)).toBe('999 m');
    expect(format.distance(999.6)).toBe('1.0 km');
    expect(format.distance(1000)).toBe('1.0 km');
    expect(format.distance(null)).toBe('—');
  });

  it('formats pace and hides a missing or nonsensical value', () => {
    expect(format.pace(330)).toBe('5:30 /km');
    expect(format.pace(3599)).toBe('59:59 /km');
    expect(format.pace(null)).toBe('—');
    expect(format.pace(0)).toBe('—');
  });

  it('renders a local date from UTC and the session offset', () => {
    expect(format.localDate('2026-01-01T23:30:00+00:00', 120)).toBe('2026-01-02');
    expect(format.localDate('2026-01-01T23:30:00+00:00', 0)).toBe('2026-01-01');
    expect(format.localDate('2026-01-01T00:30:00+00:00', -120)).toBe('2025-12-31');
  });
});

describe('MovementApi sessions', () => {
  it('lists sessions with filters and normalizes snake_case rows', async () => {
    const mock = fetchMock({ sessions: [sessionWire()], count: 1 });
    const api = new MovementApi(client());

    const sessions = await api.listSessions({
      status: 'recorded',
      kind: 'walk',
      from: '2026-01-01',
      to: '2026-01-31',
      placeId: 'plc_1',
      q: 'loop',
      limit: 20,
      offset: 0,
    });

    expect(mock.mock.calls[0][0]).toBe(
      'http://core/v1/movement/sessions?status=recorded&kind=walk&from=2026-01-01&to=2026-01-31&place_id=plc_1&q=loop&limit=20&offset=0',
    );
    expect(sessions).toHaveLength(1);
    expect(sessions[0]).toMatchObject({
      id: 'act_1',
      userId: 'u1',
      kind: 'walk',
      source: 'tap',
      status: 'recorded',
      startedAt: '2026-01-01T23:30:00+00:00',
      endedAt: '2026-01-02T00:12:00+00:00',
      tzOffsetMin: 120,
      durationS: 3725,
      movingS: 3218,
      distanceM: 3218.4,
      ascentM: 12.5,
      descentM: 9,
      avgSpeedMps: 1.34,
      avgPaceSecKm: 330,
      steps: 4021,
      cadenceSpm: 108.5,
      avgHr: null,
      maxHr: null,
      pointCount: 640,
      confidence: 0.98,
      placeId: 'plc_1',
      routeLabel: 'morning loop',
      pipelineVer: '1',
      rawSha256: null,
      rawFormat: null,
      deviceId: null,
    });
  });

  it('sends the paired-device credentials and bearer token', async () => {
    localStorage.setItem('potaeto_device_token', 'test-token');
    const mock = fetchMock({ sessions: [], count: 0 });
    const api = new MovementApi(client());

    await api.listSessions();

    const init = mock.mock.calls[0][1] as RequestInit;
    expect(init.credentials).toBe('include');
    const headers = init.headers as Record<string, string>;
    expect(headers.Authorization).toBe('Bearer test-token');
  });

  it('defaults the list query to no filters', async () => {
    const mock = fetchMock({ sessions: [], count: 0 });
    const api = new MovementApi(client());

    await expect(api.listSessions()).resolves.toEqual([]);
    expect(mock.mock.calls[0][0]).toBe('http://core/v1/movement/sessions');
  });

  it('normalizes a session detail with laps, events, and its place', async () => {
    fetchMock({
      ...sessionWire(),
      laps: [
        {
          idx: 0,
          start_ms: 1767223800000,
          end_ms: 1767224100000,
          distance_m: 1000,
          duration_s: 310,
          avg_hr: null,
          ascent_m: 4.5,
        },
      ],
      events: [{ t_ms: 1767223800000, kind: 'start', payload: {} }],
      place: placeWire(),
    });
    const api = new MovementApi(client());

    const detail = await api.getSession('act_1');

    expect(detail.id).toBe('act_1');
    expect(detail.laps[0]).toMatchObject({
      idx: 0,
      startMs: 1767223800000,
      endMs: 1767224100000,
      distanceM: 1000,
      durationS: 310,
      avgHr: null,
      ascentM: 4.5,
    });
    expect(detail.events[0]).toEqual({
      tMs: 1767223800000,
      kind: 'start',
      payload: {},
    });
    expect(detail.place).toMatchObject({
      id: 'plc_1',
      name: 'Home',
      radiusM: 150,
      kind: 'home',
    });
  });

  it('patches only the supplied fields in snake_case', async () => {
    const mock = fetchMock(sessionWire({ status: 'dismissed' }));
    const api = new MovementApi(client());

    await api.updateSession('act_1', {
      status: 'dismissed',
      routeLabel: 'evening loop',
      placeId: '',
    });

    const init = mock.mock.calls[0][1] as RequestInit;
    expect(mock.mock.calls[0][0]).toBe('http://core/v1/movement/sessions/act_1');
    expect(init.method).toBe('PATCH');
    expect(JSON.parse(String(init.body))).toEqual({
      status: 'dismissed',
      route_label: 'evening loop',
      place_id: '',
    });
  });

  it('deletes a session and tolerates an already-gone id', async () => {
    const mock = fetchOnce(new Response(null, { status: 204 }));
    const api = new MovementApi(client());

    await expect(api.deleteSession('act_1')).resolves.toBeUndefined();
    expect(mock.mock.calls[0][0]).toBe('http://core/v1/movement/sessions/act_1');
    expect((mock.mock.calls[0][1] as RequestInit).method).toBe('DELETE');

    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse({ detail: 'not found' }, 404)));
    await expect(api.deleteSession('act_gone')).resolves.toBeUndefined();
  });
});

describe('MovementApi analytics', () => {
  it('fetches the summary with a period and timezone', async () => {
    const mock = fetchMock({
      from_date: '2026-01-01',
      to_date: '2026-01-07',
      sessions: 3,
      active_days: 2,
      moving_s: 5400,
      distance_m: 8100.5,
      longest: {
        activity_id: 'act_1',
        started_at: '2026-01-01T23:30:00+00:00',
        moving_s: 3218,
        distance_m: 3218.4,
      },
      candidate_count: 1,
    });
    const api = new MovementApi(client());

    const summary = await api.summary({ period: 'week', tz: 'America/New_York' });

    expect(mock.mock.calls[0][0]).toBe(
      'http://core/v1/movement/summary?period=week&tz=America%2FNew_York',
    );
    expect(summary).toEqual({
      fromDate: '2026-01-01',
      toDate: '2026-01-07',
      sessions: 3,
      activeDays: 2,
      movingS: 5400,
      distanceM: 8100.5,
      longest: {
        activityId: 'act_1',
        startedAt: '2026-01-01T23:30:00+00:00',
        movingS: 3218,
        distanceM: 3218.4,
      },
      candidateCount: 1,
    });
  });

  it('fetches a weekly trend with weeks and timezone', async () => {
    const mock = fetchMock({
      weeks: [
        {
          start_date: '2026-01-05',
          sessions: 2,
          moving_s: 3600,
          distance_m: 5000,
          active_days: 2,
        },
      ],
    });
    const api = new MovementApi(client());

    const trend = await api.trend({ weeks: 4, tz: 'America/New_York' });

    expect(mock.mock.calls[0][0]).toBe(
      'http://core/v1/movement/trend?weeks=4&tz=America%2FNew_York',
    );
    expect(trend.weeks[0]).toEqual({
      startDate: '2026-01-05',
      sessions: 2,
      movingS: 3600,
      distanceM: 5000,
      activeDays: 2,
    });
  });

  it('fetches personal records', async () => {
    const mock = fetchMock({
      records: [
        {
          name: 'longest_duration',
          value: 3725,
          unit: 's',
          activity_id: 'act_1',
          started_at: '2026-01-01T23:30:00+00:00',
        },
      ],
    });
    const api = new MovementApi(client());

    const records = await api.records({ tz: 'America/New_York' });

    expect(mock.mock.calls[0][0]).toBe(
      'http://core/v1/movement/records?tz=America%2FNew_York',
    );
    expect(records[0]).toEqual({
      name: 'longest_duration',
      value: 3725,
      unit: 's',
      activityId: 'act_1',
      startedAt: '2026-01-01T23:30:00+00:00',
    });
  });
});

describe('MovementApi places and routes', () => {
  it('lists places and creates one with snake_case coordinates', async () => {
    const mock = fetchMock({ places: [placeWire()], count: 1 });
    const api = new MovementApi(client());

    const places = await api.places();
    expect(mock.mock.calls[0][0]).toBe('http://core/v1/movement/places');
    expect(places[0]).toEqual({
      id: 'plc_1',
      name: 'Home',
      lat: 10,
      lon: 20,
      radiusM: 150,
      kind: 'home',
    });

    const created = fetchMock(placeWire({ id: 'plc_2' }), 201);
    const place = await api.createPlace({
      name: 'Home',
      lat: 10,
      lon: 20,
      radiusM: 200,
      kind: 'home',
    });
    expect(created.mock.calls[0][0]).toBe('http://core/v1/movement/places');
    expect((created.mock.calls[0][1] as RequestInit).method).toBe('POST');
    expect(JSON.parse(String((created.mock.calls[0][1] as RequestInit).body))).toEqual({
      name: 'Home',
      lat: 10,
      lon: 20,
      radius_m: 200,
      kind: 'home',
    });
    expect(place.id).toBe('plc_2');
  });

  it('normalizes the route GeoJSON feature properties', async () => {
    const mock = fetchMock({
      type: 'FeatureCollection',
      features: [
        {
          type: 'Feature',
          geometry: {
            type: 'LineString',
            coordinates: [
              [20, 10],
              [20.001, 10.001],
            ],
          },
          properties: { activity_id: 'act_1', point_count: 2 },
        },
        {
          type: 'Feature',
          geometry: { type: 'Point', coordinates: [20, 10] },
          properties: { role: 'start', activity_id: 'act_1' },
        },
      ],
    });
    const api = new MovementApi(client());

    const route = await api.routeGeoJson('act_1');

    expect(mock.mock.calls[0][0]).toBe(
      'http://core/v1/movement/sessions/act_1/route.geojson',
    );
    expect(route.type).toBe('FeatureCollection');
    expect(route.features[0]).toMatchObject({
      type: 'Feature',
      geometry: { type: 'LineString' },
      properties: { activityId: 'act_1', pointCount: 2 },
    });
    expect(route.features[1]).toMatchObject({
      geometry: { type: 'Point', coordinates: [20, 10] },
      properties: { role: 'start', activityId: 'act_1' },
    });
  });

  it('fetches decimated samples with stride and max_points', async () => {
    const mock = fetchMock({
      samples: [
        {
          t_ms: 1767223800000,
          lat: 10,
          lon: 20,
          ele_m: 3.5,
          distance_m: 125.5,
          speed_mps: 1.2,
        },
        { t_ms: 1767223810000, lat: 10.0001, lon: 20.0001, ele_m: null, speed_mps: null },
      ],
      stride: 5,
    });
    const api = new MovementApi(client());

    const series = await api.samples('act_1', { stride: 5, maxPoints: 1200 });

    expect(mock.mock.calls[0][0]).toBe(
      'http://core/v1/movement/sessions/act_1/samples?stride=5&max_points=1200',
    );
    expect(series.stride).toBe(5);
    expect(series.samples[0]).toEqual({
      tMs: 1767223800000,
      lat: 10,
      lon: 20,
      eleM: 3.5,
      distanceM: 125.5,
      speedMps: 1.2,
    });
    expect(series.samples[1].eleM).toBeNull();
    // Older cores omit distance_m: stay null, never a fabricated 0.
    expect(series.samples[1].distanceM).toBeNull();
  });

  it('fetches bulk routes with filters and normalizes foreign members', async () => {
    const mock = fetchMock({
      type: 'FeatureCollection',
      features: [
        {
          type: 'Feature',
          geometry: {
            type: 'LineString',
            coordinates: [
              [20, 10],
              [20.001, 10.001],
            ],
          },
          properties: {
            activity_id: 'act_2',
            started_at: '2026-01-02T06:00:00+00:00',
            kind: 'run',
            point_count: 2,
          },
        },
        {
          type: 'Feature',
          // Degenerate <2-point features are preserved as-is; the
          // overview view (not the normalizer) decides to skip them.
          geometry: { type: 'LineString', coordinates: [[21, 11]] },
          properties: {
            activity_id: 'act_1',
            started_at: '2026-01-01T23:30:00+00:00',
            kind: 'walk',
            point_count: 1,
          },
        },
      ],
      session_count: 2,
      truncated: true,
      total_points: 3,
    });
    const api = new MovementApi(client());

    const bulk = await api.routesGeoJson({
      status: 'recorded',
      from: '2026-01-01',
      to: '2026-01-31',
      kind: 'run',
      maxPointsPerRoute: 500,
    });

    expect(mock.mock.calls[0][0]).toBe(
      'http://core/v1/movement/routes.geojson?status=recorded&from=2026-01-01&to=2026-01-31&kind=run&max_points_per_route=500',
    );
    expect(bulk.sessionCount).toBe(2);
    expect(bulk.truncated).toBe(true);
    expect(bulk.totalPoints).toBe(3);
    expect(bulk.collection.type).toBe('FeatureCollection');
    expect(bulk.collection.features).toHaveLength(2);
    expect(bulk.collection.features[0]).toEqual({
      type: 'Feature',
      geometry: {
        type: 'LineString',
        coordinates: [
          [20, 10],
          [20.001, 10.001],
        ],
      },
      properties: {
        activityId: 'act_2',
        startedAt: '2026-01-02T06:00:00+00:00',
        kind: 'run',
        pointCount: 2,
      },
    });
    expect(bulk.collection.features[1].geometry).toEqual({
      type: 'LineString',
      coordinates: [[21, 11]],
    });
    expect(bulk.collection.features[1].properties).toEqual({
      activityId: 'act_1',
      startedAt: '2026-01-01T23:30:00+00:00',
      kind: 'walk',
      pointCount: 1,
    });

    const emptyMock = fetchMock({
      type: 'FeatureCollection',
      features: [],
      session_count: 0,
      truncated: false,
      total_points: 0,
    });
    const empty = await api.routesGeoJson();
    expect(emptyMock.mock.calls[0][0]).toBe('http://core/v1/movement/routes.geojson');
    expect(empty).toEqual({
      collection: { type: 'FeatureCollection', features: [] },
      sessionCount: 0,
      truncated: false,
      totalPoints: 0,
    });
  });
});

describe('MovementApi errors', () => {
  it('turns a 404 into a CoreError carrying the server message', async () => {
    fetchOnce(jsonResponse({ detail: 'not found' }, 404));
    const api = new MovementApi(client());

    await expect(api.getSession('act_missing')).rejects.toMatchObject({
      name: 'CoreError',
      status: 404,
      message: 'not found',
    });
    await expect(api.getSession('act_missing')).rejects.toBeInstanceOf(CoreError);
  });
});

describe('MovementApi planned routes', () => {
  const geometry: PlannedRouteGeometry = {
    type: 'LineString',
    coordinates: [[20, 10], [20.001, 10.001]],
  };
  const steps: PlannedRouteStep[] = [{
    index: 0,
    distanceM: 125.4,
    durationS: 93,
    name: 'Park Lane',
    type: 'turn',
    modifier: 'left',
    location: [20.001, 10.001],
  }];

  function planWire() {
    return {
      geometry,
      distanceM: 125.4,
      durationS: 93,
      steps: [{
        index: 0,
        distanceM: 125.4,
        durationS: 93,
        name: 'Park Lane',
        type: 'turn',
        modifier: 'left',
        location: [20.001, 10.001],
      }],
      waypoints: [[20, 10], [20.001, 10.001]],
      provider: 'osrm',
    };
  }

  function routeWire(overrides: Record<string, unknown> = {}) {
    return {
      id: 'route_1',
      userId: 'u1',
      name: 'Park loop',
      profile: 'foot',
      waypoints: [{ lat: 10, lon: 20 }, { lat: 10.001, lon: 20.001 }],
      geometry,
      steps: [{
        index: 0,
        distanceM: 125.4,
        durationS: 93,
        name: 'Park Lane',
        type: 'turn',
        modifier: 'left',
        location: [20.001, 10.001],
      }],
      distanceM: 125.4,
      durationS: 93,
      createdAt: '2026-11-29T09:00:00+00:00',
      updatedAt: '2026-11-29T09:00:00+00:00',
      ignored: 'future-field',
      ...overrides,
    };
  }

  it('plans a foot route with snake_case input, an abort signal, and camelCase output', async () => {
    const mock = fetchMock(planWire());
    const api = new MovementApi(client());
    const controller = new AbortController();

    const result = await api.planRoute({
      profile: 'foot',
      waypoints: [{ lat: 10, lon: 20 }, { lat: 10.001, lon: 20.001 }],
    }, controller.signal);

    expect(mock.mock.calls[0][0]).toBe('http://core/v1/movement/routes/plan');
    const init = mock.mock.calls[0][1] as RequestInit;
    expect(init.method).toBe('POST');
    expect(init.signal).toBe(controller.signal);
    expect(JSON.parse(String(init.body))).toEqual({
      profile: 'foot',
      waypoints: [{ lat: 10, lon: 20 }, { lat: 10.001, lon: 20.001 }],
    });
    expect(result).toEqual({
      geometry,
      distanceM: 125.4,
      durationS: 93,
      steps,
      waypoints: [[20, 10], [20.001, 10.001]],
      provider: 'osrm',
    });
  });

  it('normalizes saved-route CRUD and sends snake_case create/rename bodies', async () => {
    const api = new MovementApi(client());
    const listMock = fetchMock({ routes: [routeWire()], count: 1 });
    await expect(api.listRoutes()).resolves.toEqual([{
      id: 'route_1',
      userId: 'u1',
      name: 'Park loop',
      profile: 'foot',
      waypoints: [{ lat: 10, lon: 20 }, { lat: 10.001, lon: 20.001 }],
      geometry,
      steps,
      distanceM: 125.4,
      durationS: 93,
      createdAt: '2026-11-29T09:00:00+00:00',
      updatedAt: '2026-11-29T09:00:00+00:00',
    }]);
    expect(listMock.mock.calls[0][0]).toBe('http://core/v1/movement/routes');

    const getMock = fetchMock(routeWire());
    expect((await api.getRoute('route/1')).id).toBe('route_1');
    expect(getMock.mock.calls[0][0]).toBe('http://core/v1/movement/routes/route%2F1');

    const createMock = fetchMock(routeWire({ id: 'route_2' }), 201);
    const created = await api.createRoute({
      name: 'Park loop',
      profile: 'foot',
      waypoints: [{ lat: 10, lon: 20 }, { lat: 10.001, lon: 20.001 }],
      geometry,
      steps,
      distanceM: 125.4,
      durationS: 93.4,
    });
    expect(created.id).toBe('route_2');
    const createInit = createMock.mock.calls[0][1] as RequestInit;
    expect(createMock.mock.calls[0][0]).toBe('http://core/v1/movement/routes');
    expect(createInit.method).toBe('POST');
    expect(JSON.parse(String(createInit.body))).toEqual({
      name: 'Park loop',
      profile: 'foot',
      waypoints: [{ lat: 10, lon: 20 }, { lat: 10.001, lon: 20.001 }],
      geometry,
      steps: [{
        index: 0,
        distance_m: 125.4,
        duration_s: 93,
        name: 'Park Lane',
        type: 'turn',
        modifier: 'left',
        location: [20.001, 10.001],
      }],
      distance_m: 125.4,
      duration_s: 93,
    });

    const renameMock = fetchMock(routeWire({ name: 'Evening loop' }));
    expect((await api.renameRoute('route_2', 'Evening loop')).name).toBe('Evening loop');
    const renameInit = renameMock.mock.calls[0][1] as RequestInit;
    expect(renameInit.method).toBe('PATCH');
    expect(JSON.parse(String(renameInit.body))).toEqual({ name: 'Evening loop' });

    const deleteMock = fetchOnce(new Response(null, { status: 204 }));
    await expect(api.deleteRoute('route_2')).resolves.toBeUndefined();
    expect((deleteMock.mock.calls[0][1] as RequestInit).method).toBe('DELETE');
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse({ detail: 'gone' }, 404)));
    await expect(api.deleteRoute('route_gone')).resolves.toBeUndefined();
  });

  it('drops invalid coordinates and steps without throwing on missing or unknown fields', () => {
    expect(normalizeRoutePlanResult({ ignored: true })).toEqual({
      geometry: { type: 'LineString', coordinates: [] },
      distanceM: 0,
      durationS: 0,
      steps: [],
      waypoints: [],
      provider: 'osrm',
    });
    expect(normalizePlannedRoute({})).toMatchObject({
      id: '',
      userId: '',
      name: '',
      profile: 'foot',
      waypoints: [],
      geometry: { type: 'LineString', coordinates: [] },
      steps: [],
      distanceM: 0,
      durationS: 0,
      createdAt: '',
      updatedAt: '',
    });
    expect(normalizePlannedRouteStep({ type: 'turn', modifier: null })).toBeNull();
    expect(normalizeRoutePlanResult({
      geometry: { type: 'LineString', coordinates: [[20, 10], [999, 10], [20, 'bad']] },
      waypoints: [[20, 10], [20, 91]],
      steps: [{ name: 'missing location' }, {
        index: '2', distance_m: '12.5', duration_s: '9', name: 'Lane',
        type: 'continue', modifier: '', location: [20.001, 10.001],
      }],
    })).toMatchObject({
      geometry: { coordinates: [[20, 10]] },
      waypoints: [[20, 10]],
      steps: [{
        index: 2, distanceM: 12.5, durationS: 9, name: 'Lane',
        type: 'continue', modifier: null, location: [20.001, 10.001],
      }],
    });
  });

  it('surfaces the router_unavailable detail as a CoreError', async () => {
    fetchOnce(jsonResponse({
      detail: { code: 'router_unavailable', message: 'routing service unavailable' },
    }, 502));
    const api = new MovementApi(client());

    await expect(api.planRoute({
      waypoints: [{ lat: 10, lon: 20 }, { lat: 10.001, lon: 20.001 }],
    })).rejects.toMatchObject({
      name: 'CoreError', status: 502, message: 'routing service unavailable',
    });
  });
});
