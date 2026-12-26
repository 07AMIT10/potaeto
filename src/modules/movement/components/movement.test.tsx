import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type {
  ListSessionsParams,
  MovementBulkRoutes,
  MovementPlace,
  MovementSession,
  MovementSummary,
  MovementTrend,
} from '@/modules/movement/lib/types';
import { MovementApi } from '@/modules/movement/lib/api';
import { useCore } from '@/components/providers/CoreProvider';
import { HistoryView } from './HistoryView';
import { MovementOverview } from './MovementOverview';

vi.mock('@/modules/movement/lib/api', () => ({ MovementApi: vi.fn() }));
vi.mock('@/components/providers/CoreProvider', () => ({ useCore: vi.fn() }));

// The overview tests assert the props handed to MovementMap (bulk route,
// empty samples, heatmap mode) without loading MapLibre. The canvas-side
// behaviour of those props is covered with the real map in session.test.tsx.
const { movementMapProps } = vi.hoisted(() => ({
  movementMapProps: [] as Array<Record<string, any>>,
}));

vi.mock('./MovementMap', async () => {
  const { createElement } = await import('react');
  return {
    DEFAULT_MAP_STYLE_URL: '/map/style.json',
    MovementMap: (props: Record<string, any>) => {
      movementMapProps.push(props);
      return createElement('div', {
        'data-testid': 'movement-map-stub',
        'data-heatmap': String(props.heatmap === true),
      });
    },
  };
});

const session = (overrides: Partial<MovementSession> = {}): MovementSession => ({
  id: 'act_1',
  userId: 'u1',
  kind: 'walk',
  source: 'auto',
  status: 'recorded',
  startedAt: '2026-11-23T09:00:00+00:00',
  endedAt: '2026-11-23T09:22:00+00:00',
  tzOffsetMin: 0,
  durationS: 1320,
  movingS: 1260,
  distanceM: 2010,
  ascentM: 5,
  descentM: 4,
  avgSpeedMps: 1.5,
  avgPaceSecKm: 627,
  steps: 2600,
  cadenceSpm: 110,
  avgHr: null,
  maxHr: null,
  pointCount: 800,
  confidence: 0.95,
  placeId: 'plc_1',
  routeLabel: '',
  note: '',
  pipelineVer: '1',
  rawSha256: null,
  rawFormat: null,
  deviceId: null,
  createdAt: '2026-11-23T09:22:30+00:00',
  updatedAt: '2026-11-23T09:22:30+00:00',
  ...overrides,
});

const candidate = (overrides: Partial<MovementSession> = {}): MovementSession =>
  session({
    id: 'act_c',
    status: 'candidate',
    source: 'auto',
    confidence: 0.4,
    placeId: null,
    routeLabel: 'Maybe a walk',
    distanceM: 640,
    durationS: 900,
    movingS: 840,
    startedAt: '2026-11-22T18:00:00+00:00',
    endedAt: '2026-11-22T18:15:00+00:00',
    ...overrides,
  });

const dismissed = (overrides: Partial<MovementSession> = {}): MovementSession =>
  session({
    id: 'act_d',
    status: 'dismissed',
    placeId: null,
    routeLabel: 'Old loop',
    startedAt: '2026-11-20T07:00:00+00:00',
    endedAt: '2026-11-20T07:10:00+00:00',
    distanceM: 820,
    durationS: 600,
    movingS: 570,
    ...overrides,
  });

const summary = (overrides: Partial<MovementSummary> = {}): MovementSummary => ({
  fromDate: '2026-11-17',
  toDate: '2026-11-23',
  sessions: 3,
  activeDays: 3,
  movingS: 5400,
  distanceM: 5120,
  longest: null,
  candidateCount: 1,
  ...overrides,
});

const trend = (): MovementTrend => ({
  weeks: [
    { startDate: '2026-11-16', sessions: 2, movingS: 3600, distanceM: 3400, activeDays: 2 },
    { startDate: '2026-11-09', sessions: 1, movingS: 1800, distanceM: 1700, activeDays: 1 },
  ],
});

const place = (overrides: Partial<MovementPlace> = {}): MovementPlace => ({
  id: 'plc_1',
  name: 'Riverside Park',
  lat: 0,
  lon: 0,
  radiusM: 150,
  kind: 'park',
  ...overrides,
});

const bulkRoutes = (
  overrides: Partial<MovementBulkRoutes> = {},
): MovementBulkRoutes => ({
  collection: {
    type: 'FeatureCollection',
    features: [
      {
        type: 'Feature',
        geometry: {
          type: 'LineString',
          coordinates: [
            [0, 0],
            [0.01, 0.008],
          ],
        },
        properties: { activityId: 'act_1' },
      },
      {
        type: 'Feature',
        geometry: {
          type: 'LineString',
          coordinates: [
            [0.05, 0.04],
            [0.06, 0.05],
          ],
        },
        properties: { activityId: 'act_2' },
      },
    ],
  },
  sessionCount: 2,
  truncated: false,
  totalPoints: 4,
  ...overrides,
});

const api = {
  listSessions: vi.fn(),
  summary: vi.fn(),
  trend: vi.fn(),
  places: vi.fn(),
  updateSession: vi.fn(),
  routesGeoJson: vi.fn(),
};

let restored = false;

function sessionsFor(params: ListSessionsParams = {}): MovementSession[] {
  if (params.status === 'candidate') return [candidate()];
  if (params.status === 'dismissed') return restored ? [] : [dismissed()];
  if (params.kind === 'run') {
    return [session({ id: 'act_r', kind: 'run', placeId: null, routeLabel: 'Morning run' })];
  }
  if (params.kind === 'walk') return [session()];
  return [session()];
}

beforeEach(() => {
  restored = false;
  movementMapProps.length = 0;
  Object.values(api).forEach((mock) => mock.mockReset());

  api.listSessions.mockImplementation(async (params: ListSessionsParams = {}) =>
    sessionsFor(params),
  );
  api.summary.mockResolvedValue(summary());
  api.trend.mockResolvedValue(trend());
  api.places.mockResolvedValue([place()]);
  api.routesGeoJson.mockResolvedValue(bulkRoutes());
  api.updateSession.mockImplementation(async () => {
    restored = true;
    return session({ status: 'recorded' });
  });

  vi.mocked(MovementApi).mockImplementation(function () {
    return api as unknown as MovementApi;
  });
  vi.mocked(useCore).mockReturnValue({
    client: {},
  } as unknown as ReturnType<typeof useCore>);
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe('HistoryView', () => {
  it('renders moving minutes, distance, and active days from the summary', async () => {
    render(<HistoryView />);

    expect(await screen.findByText('90 min')).toBeInTheDocument();
    expect(screen.getByText('5.1 km')).toBeInTheDocument();
    expect(screen.getByText('3 days')).toBeInTheDocument();
    expect(api.summary).toHaveBeenCalledWith(expect.objectContaining({ period: 'week' }));
  });

  it('fetches by status and filters walk/run kinds locally', async () => {
    api.listSessions.mockImplementation(async (params: ListSessionsParams = {}) => {
      if (params.status === 'candidate') return [candidate()];
      if (params.status === 'dismissed') return [dismissed()];
      return [
        session(),
        session({ id: 'act_r', kind: 'run', placeId: null, routeLabel: 'Morning run' }),
      ];
    });

    render(<HistoryView />);
    await screen.findByText('90 min');
    expect(await screen.findByText('Riverside Park')).toBeInTheDocument();
    expect(await screen.findByText('Morning run')).toBeInTheDocument();
    expect(api.listSessions).toHaveBeenCalledWith({ status: 'recorded', limit: 100 });

    fireEvent.click(screen.getByRole('tab', { name: /^Runs/ }));
    expect(await screen.findByRole('link', { name: /morning run/i })).toBeInTheDocument();
    await waitFor(() =>
      expect(screen.queryByText('Riverside Park')).not.toBeInTheDocument(),
    );
    expect(api.listSessions).not.toHaveBeenCalledWith(
      expect.objectContaining({ kind: 'run' }),
    );

    fireEvent.click(screen.getByRole('tab', { name: /^Walks/ }));
    expect(await screen.findByText('Riverside Park')).toBeInTheDocument();
    expect(screen.queryByText('Morning run')).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('tab', { name: /^Dismissed/ }));
    expect(await screen.findByText('Old loop')).toBeInTheDocument();
    expect(api.listSessions).toHaveBeenCalledWith({ status: 'dismissed', limit: 100 });

    fireEvent.click(screen.getByRole('tab', { name: /^All/ }));
    expect(await screen.findByText('Riverside Park')).toBeInTheDocument();
    expect(await screen.findByText('Morning run')).toBeInTheDocument();
  });

  it('appends the next page on Load more until a short page ends the list', async () => {
    const pageOne = Array.from({ length: 100 }, (_, index) =>
      session({ id: `act_${index}` }),
    );
    api.listSessions.mockImplementation(async (params: ListSessionsParams = {}) =>
      params.offset ? [session({ id: 'act_old', placeId: null })] : pageOne,
    );

    render(<HistoryView />);

    expect(await screen.findByText(/newest 100 shown/i)).toBeInTheDocument();
    expect(api.listSessions).toHaveBeenCalledWith(
      expect.objectContaining({ limit: 100 }),
    );

    fireEvent.click(screen.getByRole('button', { name: 'Load more' }));

    expect(await screen.findByText('101 sessions in this view')).toBeInTheDocument();
    expect(api.listSessions).toHaveBeenLastCalledWith(
      expect.objectContaining({ limit: 100, offset: 100 }),
    );
    // A page shorter than the page size means everything is loaded.
    expect(screen.queryByRole('button', { name: 'Load more' })).not.toBeInTheDocument();
  });

  it('keeps the loaded rows and retries when a Load more page fails', async () => {
    const pageOne = Array.from({ length: 100 }, (_, index) =>
      session({ id: `act_${index}` }),
    );
    let calls = 0;
    api.listSessions.mockImplementation(async (params: ListSessionsParams = {}) => {
      calls += 1;
      if (params.offset) {
        if (calls === 2) throw new Error('page 2 failed');
        return [session({ id: 'act_old', placeId: null })];
      }
      return pageOne;
    });

    render(<HistoryView />);

    expect(await screen.findByText(/newest 100 shown/i)).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Load more' }));

    const alert = await screen.findByRole('alert');
    expect(within(alert).getByText(/could not load older walks/i)).toBeInTheDocument();
    expect(within(alert).getByText(/page 2 failed/i)).toBeInTheDocument();
    // The first page stays on screen; only the extra page is missing.
    expect(screen.getByText(/newest 100 shown/i)).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Load more' }));

    expect(await screen.findByText('101 sessions in this view')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Load more' })).not.toBeInTheDocument();
  });

  it('commits the search box after a pause and composes it with the filter', async () => {
    render(<HistoryView />);
    await screen.findByText('90 min');

    const input = screen.getByLabelText('Search sessions');
    fireEvent.change(input, { target: { value: 'ri' } });
    fireEvent.change(input, { target: { value: 'riverside' } });

    await waitFor(
      () => {
        expect(api.listSessions).toHaveBeenCalledWith(
          expect.objectContaining({ q: 'riverside', status: 'recorded' }),
        );
      },
      { timeout: 2_000 },
    );
    // One committed query, not one request per keystroke.
    expect(api.listSessions).toHaveBeenCalledTimes(2);
    expect(screen.getByRole('button', { name: 'Clear search' })).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Clear search' }));
    expect(input).toHaveValue('');
    await waitFor(() => {
      expect(api.listSessions).toHaveBeenLastCalledWith({ status: 'recorded', limit: 100 });
    });
  });

  it('replaces the list from offset 0 when a search commits', async () => {
    const pageOne = Array.from({ length: 100 }, (_, index) =>
      session({ id: `act_${index}` }),
    );
    api.listSessions.mockImplementation(async (params: ListSessionsParams = {}) => {
      if (params.offset) return [session({ id: 'act_old', placeId: null })];
      if (params.q) {
        return [session({ id: 'act_found', placeId: null, routeLabel: 'River loop' })];
      }
      return pageOne;
    });

    render(<HistoryView />);
    expect(await screen.findByText(/newest 100 shown/i)).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Load more' }));
    expect(await screen.findByText('101 sessions in this view')).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText('Search sessions'), {
      target: { value: 'river' },
    });

    expect(
      await screen.findByText('River loop', undefined, { timeout: 3_000 }),
    ).toBeInTheDocument();
    // The search restarts paging: no offset, a fresh one-row view.
    expect(api.listSessions).toHaveBeenLastCalledWith({
      status: 'recorded',
      q: 'river',
      limit: 100,
    });
    expect(screen.getByText('1 session in this view')).toBeInTheDocument();
  });

  it('ignores an older filter response that resolves after the newer one', async () => {
    let resolveAll!: (rows: MovementSession[]) => void;
    api.listSessions.mockImplementation((params: ListSessionsParams = {}) => {
      if (params.status === 'dismissed') return Promise.resolve([dismissed()]);
      return new Promise<MovementSession[]>((resolve) => {
        resolveAll = resolve;
      });
    });

    render(<HistoryView />);
    await screen.findByText('90 min');

    fireEvent.click(screen.getByRole('tab', { name: /^Dismissed/ }));
    expect(await screen.findByText('Old loop')).toBeInTheDocument();

    await act(async () => {
      resolveAll([session()]);
    });

    // The stale All response must not replace the Dismissed rows.
    expect(screen.getByText('Old loop')).toBeInTheDocument();
    expect(screen.queryByText('Riverside Park')).not.toBeInTheDocument();
  });

  it('shows an action error without hiding the list behind a load error', async () => {
    api.updateSession.mockRejectedValue(new Error('patch rejected'));

    render(<HistoryView />);
    await screen.findByText('90 min');

    fireEvent.click(screen.getByRole('tab', { name: /^Dismissed/ }));
    expect(await screen.findByText('Old loop')).toBeInTheDocument();
    fireEvent.click(screen.getByText('Dismissed sessions'));

    fireEvent.click(screen.getByRole('button', { name: /restore session act_d/i }));

    const alert = await screen.findByRole('alert');
    expect(within(alert).getByText(/could not update this session/i)).toBeInTheDocument();
    expect(within(alert).getByText(/patch rejected/i)).toBeInTheDocument();
    expect(screen.queryByText('Could not load your movement')).not.toBeInTheDocument();
    expect(screen.getByText('Old loop')).toBeInTheDocument();
  });

  it('keeps a successful summary and trend when places fail', async () => {
    api.places.mockRejectedValue(new Error('places unreachable'));

    render(<HistoryView />);

    expect(await screen.findByText('90 min')).toBeInTheDocument();
    expect(screen.getByText('5.1 km')).toBeInTheDocument();
    const alert = screen.getByRole('alert');
    expect(within(alert).getByText(/places unreachable/i)).toBeInTheDocument();
  });

  it('keeps a candidate in the Unsure inbox and out of the main list', async () => {
    render(<HistoryView />);
    await screen.findByText('90 min');

    expect(await screen.findByText('Riverside Park')).toBeInTheDocument();
    expect(screen.queryByText('Maybe a walk')).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('tab', { name: /^Unsure/ }));

    expect(await screen.findByText('Maybe a walk')).toBeInTheDocument();
    expect(screen.queryByText('Riverside Park')).not.toBeInTheDocument();
    expect(api.listSessions).toHaveBeenCalledWith(
      expect.objectContaining({ status: 'candidate' }),
    );
  });

  it('shows a dismissed session only in the Dismissed view and restores it', async () => {
    render(<HistoryView />);
    await screen.findByText('90 min');

    expect(screen.queryByText('Old loop')).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('tab', { name: /^Dismissed/ }));
    expect(await screen.findByText('Old loop')).toBeInTheDocument();
    fireEvent.click(screen.getByText('Dismissed sessions'));

    fireEvent.click(screen.getByRole('button', { name: /restore session act_d/i }));

    await waitFor(() => {
      expect(api.updateSession).toHaveBeenCalledWith('act_d', { status: 'recorded' });
    });
    expect(await screen.findByText('Nothing dismissed')).toBeInTheDocument();
  });

  it('shows an empty archive with a chat link instead of zeros', async () => {
    api.listSessions.mockResolvedValue([]);
    api.summary.mockResolvedValue(summary({ sessions: 0, activeDays: 0, movingS: 0, distanceM: 0 }));
    api.trend.mockResolvedValue({ weeks: [] });
    api.places.mockResolvedValue([]);

    render(<HistoryView />);

    expect(
      await screen.findByText('Your archive is ready for its first session'),
    ).toBeInTheDocument();
    const link = screen.getByRole('link', { name: /talk to po in chat/i });
    expect(link).toHaveAttribute('href', '/chat');
    expect(screen.queryByText(/0 min/)).not.toBeInTheDocument();
  });

  it('renders an error banner when the session list fails, not an empty state', async () => {
    api.listSessions.mockRejectedValue(new Error('core unreachable'));

    render(<HistoryView />);

    const alert = await screen.findByRole('alert');
    expect(within(alert).getByText(/could not load your movement/i)).toBeInTheDocument();
    expect(within(alert).getByText(/core unreachable/i)).toBeInTheDocument();
    expect(
      screen.queryByText('Your archive is ready for its first session'),
    ).not.toBeInTheDocument();
  });

  it('links each session card to its detail page with date, distance, duration, and place', async () => {
    render(<HistoryView />);

    const link = await screen.findByRole('link', { name: /riverside park/i });
    expect(link).toHaveAttribute('href', '/movement/session?id=act_1');
    expect(within(link).getByText('23 Nov 2026')).toBeInTheDocument();
    expect(within(link).getByText('2.0 km')).toBeInTheDocument();
    expect(within(link).getByText('22:00')).toBeInTheDocument();
    expect(within(link).getByText('Riverside Park')).toBeInTheDocument();
    expect(within(link).getByText(/moving pace/i)).toBeInTheDocument();
  });

  it('uses neutral copy for a session with no named place', async () => {
    api.listSessions.mockResolvedValue([
      session({ id: 'act_u', placeId: null, routeLabel: '' }),
    ]);

    render(<HistoryView />);

    const link = await screen.findByRole('link', { name: /unnamed place/i });
    expect(within(link).getByText('Unnamed place')).toBeInTheDocument();
    expect(screen.queryByText(/no place label/i)).not.toBeInTheDocument();
  });

  it('switches between list and overview from the view toggle', async () => {
    render(<HistoryView />);

    await screen.findByText('90 min');
    expect(api.routesGeoJson).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: /^overview$/i }));
    expect(await screen.findByTestId('movement-map-stub')).toBeInTheDocument();
    expect(api.routesGeoJson).toHaveBeenCalledWith({ status: 'recorded' });
    expect(
      screen.queryByRole('link', { name: /riverside park/i }),
    ).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /^list$/i }));
    expect(
      await screen.findByRole('link', { name: /riverside park/i }),
    ).toBeInTheDocument();
  });
});

describe('MovementOverview', () => {
  it('shows a loading state, then passes the bulk collection to the map in lines mode', async () => {
    let resolveRoutes!: (value: MovementBulkRoutes) => void;
    api.routesGeoJson.mockImplementation(
      () =>
        new Promise<MovementBulkRoutes>((resolve) => {
          resolveRoutes = resolve;
        }),
    );

    render(<MovementOverview />);

    expect(screen.getByTestId('overview-loading')).toBeInTheDocument();
    expect(screen.queryByTestId('movement-map-stub')).not.toBeInTheDocument();

    await act(async () => {
      resolveRoutes(bulkRoutes());
    });

    expect(await screen.findByTestId('movement-map-stub')).toBeInTheDocument();
    expect(screen.queryByTestId('overview-loading')).not.toBeInTheDocument();
    expect(api.routesGeoJson).toHaveBeenCalledWith({ status: 'recorded' });
    const props = movementMapProps.at(-1)!;
    expect(props.route).toEqual(bulkRoutes().collection);
    expect(props.samples).toEqual([]);
    expect(props.cursorIndex).toBeNull();
    expect(props.heatmap).toBe(false);
  });

  it('shows a capped-routes note when the bulk payload is truncated', async () => {
    api.routesGeoJson.mockResolvedValue(bulkRoutes({ truncated: true }));

    render(<MovementOverview />);

    expect(await screen.findByTestId('movement-map-stub')).toBeInTheDocument();
    expect(screen.getByTestId('overview-truncated-note')).toHaveTextContent(
      /capped routes/i,
    );
  });

  it('shows an explicit empty note instead of a map when no routes are recorded', async () => {
    api.routesGeoJson.mockResolvedValue(
      bulkRoutes({
        sessionCount: 0,
        truncated: false,
        totalPoints: 0,
        collection: { type: 'FeatureCollection', features: [] },
      }),
    );

    render(<MovementOverview />);

    expect(await screen.findByText(/no recorded routes yet/i)).toBeInTheDocument();
    expect(screen.queryByTestId('movement-map-stub')).not.toBeInTheDocument();
  });

  it('shows a failure note with retry, and the retry loads the routes', async () => {
    api.routesGeoJson.mockRejectedValueOnce(new Error('routes unreachable'));

    render(<MovementOverview />);

    const alert = await screen.findByRole('alert');
    expect(within(alert).getByText(/could not load/i)).toBeInTheDocument();
    expect(within(alert).getByText(/routes unreachable/i)).toBeInTheDocument();
    expect(screen.queryByTestId('movement-map-stub')).not.toBeInTheDocument();

    api.routesGeoJson.mockResolvedValue(bulkRoutes());
    fireEvent.click(within(alert).getByRole('button', { name: /try again/i }));

    expect(await screen.findByTestId('movement-map-stub')).toBeInTheDocument();
  });

  it('flips the heatmap prop passed to the map from the mode toggle', async () => {
    render(<MovementOverview />);

    const stub = await screen.findByTestId('movement-map-stub');
    const lines = screen.getByRole('button', { name: /^lines$/i });
    const heatmap = screen.getByRole('button', { name: /^heatmap$/i });
    expect(lines).toHaveAttribute('aria-pressed', 'true');
    expect(heatmap).toHaveAttribute('aria-pressed', 'false');
    expect(stub).toHaveAttribute('data-heatmap', 'false');

    fireEvent.click(heatmap);
    expect(screen.getByTestId('movement-map-stub')).toHaveAttribute(
      'data-heatmap',
      'true',
    );
    expect(movementMapProps.at(-1)?.heatmap).toBe(true);
    expect(heatmap).toHaveAttribute('aria-pressed', 'true');
    expect(lines).toHaveAttribute('aria-pressed', 'false');

    fireEvent.click(lines);
    expect(screen.getByTestId('movement-map-stub')).toHaveAttribute(
      'data-heatmap',
      'false',
    );
    expect(movementMapProps.at(-1)?.heatmap).toBe(false);
  });
});
