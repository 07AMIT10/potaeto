import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type {
  ListSessionsParams,
  MovementPlace,
  MovementSession,
  MovementSummary,
  MovementTrend,
} from '@/modules/movement/lib/types';
import { MovementApi } from '@/modules/movement/lib/api';
import { useCore } from '@/components/providers/CoreProvider';
import { HistoryView } from './HistoryView';

const navigation = vi.hoisted(() => ({ push: vi.fn() }));

vi.mock('@/modules/movement/lib/api', () => ({ MovementApi: vi.fn() }));
vi.mock('@/components/providers/CoreProvider', () => ({ useCore: vi.fn() }));
vi.mock('next/navigation', () => ({
  useRouter: () => ({
    push: navigation.push,
    replace: vi.fn(),
    prefetch: vi.fn(),
    refresh: vi.fn(),
    back: vi.fn(),
    forward: vi.fn(),
  }),
}));

const session = (overrides: Partial<MovementSession> = {}): MovementSession => ({
  id: 'act_1',
  userId: 'u1',
  kind: 'walk',
  source: 'auto',
  status: 'recorded',
  startedAt: '2026-11-18T09:00:00+00:00',
  endedAt: '2026-11-18T09:22:00+00:00',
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
  placeId: null,
  routeLabel: 'Riverside loop',
  note: '',
  pipelineVer: '1',
  rawSha256: null,
  rawFormat: null,
  deviceId: null,
  createdAt: '2026-11-18T09:22:30+00:00',
  updatedAt: '2026-11-18T09:22:30+00:00',
  ...overrides,
});

const recorded = (): MovementSession[] => [
  session(),
  session({
    id: 'act_r',
    kind: 'run',
    source: 'tap',
    routeLabel: 'Morning run',
    startedAt: '2026-11-20T09:00:00+00:00',
    endedAt: '2026-11-20T09:39:00+00:00',
    durationS: 2400,
    movingS: 2340,
    distanceM: 1390,
    avgPaceSecKm: 480,
    steps: null,
    cadenceSpm: null,
    confidence: null,
  }),
  session({
    id: 'act_old',
    routeLabel: 'Previous loop',
    startedAt: '2026-11-08T23:30:00+00:00',
    endedAt: '2026-11-09T00:00:00+00:00',
    tzOffsetMin: 60,
    durationS: 1800,
    movingS: 1800,
    distanceM: 1700,
  }),
];

const candidate = (): MovementSession =>
  session({
    id: 'act_c',
    status: 'candidate',
    routeLabel: 'Maybe a walk',
    startedAt: '2026-11-22T18:00:00+00:00',
    endedAt: '2026-11-22T18:15:00+00:00',
    confidence: 0.4,
  });

const dismissed = (): MovementSession =>
  session({
    id: 'act_d',
    status: 'dismissed',
    routeLabel: 'Old loop',
    startedAt: '2026-11-20T07:00:00+00:00',
    endedAt: '2026-11-20T07:10:00+00:00',
  });

const summary = (overrides: Partial<MovementSummary> = {}): MovementSummary => ({
  fromDate: '2026-11-17',
  toDate: '2026-11-23',
  sessions: 2,
  activeDays: 2,
  movingS: 5400,
  distanceM: 5120,
  longest: null,
  candidateCount: 1,
  ...overrides,
});

const trend = (): MovementTrend => ({
  weeks: [
    { startDate: '2026-11-16', sessions: 2, movingS: 3600, distanceM: 0, activeDays: 2 },
    { startDate: '2026-11-09', sessions: 1, movingS: 1800, distanceM: 0, activeDays: 1 },
  ],
});

const place: MovementPlace = {
  id: 'plc_1',
  name: 'Riverside Park',
  lat: 0,
  lon: 0,
  radiusM: 150,
  kind: 'park',
};

const api = {
  listSessions: vi.fn(),
  summary: vi.fn(),
  trend: vi.fn(),
  places: vi.fn(),
  updateSession: vi.fn(),
};

let restored = false;
const scrollIntoView = vi.fn();

function rowsFor(params: ListSessionsParams = {}): MovementSession[] {
  if (params.status === 'candidate') return [candidate()];
  if (params.status === 'dismissed') return restored ? [] : [dismissed()];
  return recorded();
}

beforeEach(() => {
  restored = false;
  navigation.push.mockReset();
  scrollIntoView.mockReset();
  Object.defineProperty(HTMLElement.prototype, 'scrollIntoView', {
    configurable: true,
    value: scrollIntoView,
  });
  Object.values(api).forEach((mock) => mock.mockReset());

  api.listSessions.mockImplementation(async (params: ListSessionsParams = {}) => rowsFor(params));
  api.summary.mockResolvedValue(summary());
  api.trend.mockResolvedValue(trend());
  api.places.mockResolvedValue([place]);
  api.updateSession.mockImplementation(async () => {
    restored = true;
    return session({ status: 'recorded' });
  });

  vi.mocked(MovementApi).mockImplementation(function () {
    return api as unknown as MovementApi;
  });
  vi.mocked(useCore).mockReturnValue({ client: {} } as unknown as ReturnType<typeof useCore>);
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe('HistoryView', () => {
  it('loads recorded sessions once and filters walks and runs from the loaded rows', async () => {
    render(<HistoryView />);

    expect(await screen.findByRole('link', { name: /riverside loop/i })).toBeInTheDocument();
    expect(api.listSessions).toHaveBeenCalledTimes(1);
    expect(api.listSessions).toHaveBeenCalledWith({ status: 'recorded', limit: 100 });
    expect(screen.getByRole('tab', { name: 'All 3' })).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByRole('tab', { name: 'Walks 2' })).toBeInTheDocument();
    expect(screen.getByRole('tab', { name: 'Runs 1' })).toBeInTheDocument();
    expect(screen.getByRole('tab', { name: 'Unsure' })).toBeInTheDocument();
    expect(screen.getByRole('tab', { name: 'Dismissed' })).toBeInTheDocument();

    fireEvent.click(screen.getByRole('tab', { name: 'Walks 2' }));
    expect(screen.getByRole('link', { name: /riverside loop/i })).toBeInTheDocument();
    expect(screen.getByRole('link', { name: /previous loop/i })).toBeInTheDocument();
    expect(screen.queryByRole('link', { name: /morning run/i })).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('tab', { name: 'Runs 1' }));
    expect(screen.getByRole('link', { name: /morning run/i })).toBeInTheDocument();
    expect(screen.queryByRole('link', { name: /riverside loop/i })).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('tab', { name: 'All 3' }));
    expect(screen.getByRole('link', { name: /riverside loop/i })).toBeInTheDocument();
    expect(screen.getByRole('link', { name: /morning run/i })).toBeInTheDocument();
    expect(screen.getByRole('link', { name: /previous loop/i })).toBeInTheDocument();
    expect(api.listSessions).toHaveBeenCalledTimes(1);
  });

  it('loads Unsure and Dismissed on demand and keeps their counts after loading', async () => {
    render(<HistoryView />);
    await screen.findByRole('link', { name: /riverside loop/i });

    fireEvent.click(screen.getByRole('tab', { name: 'Unsure' }));
    expect(await screen.findByRole('link', { name: /maybe a walk/i })).toBeInTheDocument();
    expect(api.listSessions).toHaveBeenCalledWith({ status: 'candidate', limit: 100 });
    expect(screen.getByRole('tab', { name: 'Unsure 1' })).toHaveAttribute('aria-selected', 'true');

    fireEvent.click(screen.getByRole('tab', { name: 'Dismissed' }));
    expect(await screen.findByText(/dismissed sessions/i)).toBeInTheDocument();
    expect(api.listSessions).toHaveBeenCalledWith({ status: 'dismissed', limit: 100 });
    expect(screen.getByRole('tab', { name: 'Dismissed 1' })).toHaveAttribute('aria-selected', 'true');

    fireEvent.click(screen.getByRole('tab', { name: 'All 3' }));
    fireEvent.click(screen.getByRole('tab', { name: 'Unsure 1' }));
    expect(await screen.findByRole('link', { name: /maybe a walk/i })).toBeInTheDocument();
    fireEvent.click(screen.getByRole('tab', { name: 'Dismissed 1' }));
    expect(await screen.findByText(/dismissed sessions/i)).toBeInTheDocument();

    expect(api.listSessions).toHaveBeenCalledTimes(3);
  });

  it('supports keyboard movement between filter tabs without refetching recorded rows', async () => {
    render(<HistoryView />);
    const all = await screen.findByRole('tab', { name: 'All 3' });
    all.focus();

    fireEvent.keyDown(all, { key: 'ArrowRight' });
    const walks = screen.getByRole('tab', { name: 'Walks 2' });
    expect(walks).toHaveFocus();
    expect(walks).toHaveAttribute('aria-selected', 'true');
    expect(screen.queryByRole('link', { name: /morning run/i })).not.toBeInTheDocument();

    fireEvent.keyDown(walks, { key: 'ArrowRight' });
    const runs = screen.getByRole('tab', { name: 'Runs 1' });
    expect(runs).toHaveFocus();
    expect(runs).toHaveAttribute('aria-selected', 'true');

    fireEvent.keyDown(runs, { key: 'Home' });
    expect(all).toHaveFocus();
    expect(all).toHaveAttribute('aria-selected', 'true');
    expect(api.listSessions).toHaveBeenCalledTimes(1);
  });

  it('filters by local week dates, toggles a selected week, and resets with All weeks', async () => {
    render(<HistoryView />);
    await screen.findByRole('link', { name: /riverside loop/i });

    const currentWeek = screen.getByRole('button', { name: /week of 16 nov 2026/i });
    expect(currentWeek).toHaveAttribute('title', expect.stringContaining('3.4 km'));
    expect(currentWeek).toHaveAttribute('title', expect.stringContaining('60 min'));
    expect(currentWeek).toHaveAttribute('aria-label', expect.stringContaining('3.4 km'));
    expect(currentWeek).toHaveAttribute('aria-label', expect.stringContaining('60 min'));

    fireEvent.click(currentWeek);
    expect(currentWeek).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByRole('link', { name: /riverside loop/i })).toBeInTheDocument();
    expect(screen.getByRole('link', { name: /morning run/i })).toBeInTheDocument();
    expect(screen.queryByRole('link', { name: /previous loop/i })).not.toBeInTheDocument();

    fireEvent.click(currentWeek);
    expect(currentWeek).toHaveAttribute('aria-pressed', 'false');
    expect(screen.getByRole('link', { name: /previous loop/i })).toBeInTheDocument();

    const previousWeek = screen.getByRole('button', { name: /week of 9 nov 2026/i });
    fireEvent.click(previousWeek);
    expect(previousWeek).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByRole('link', { name: /previous loop/i })).toBeInTheDocument();
    expect(screen.queryByRole('link', { name: /riverside loop/i })).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'All weeks' }));
    expect(previousWeek).toHaveAttribute('aria-pressed', 'false');
    expect(screen.getByRole('link', { name: /riverside loop/i })).toBeInTheDocument();
    expect(screen.getByRole('link', { name: /previous loop/i })).toBeInTheDocument();
    expect(api.listSessions).toHaveBeenCalledTimes(1);
  });

  it('focuses the matching section from each summary tile and selects the summary week', async () => {
    render(<HistoryView />);
    const movingTime = await screen.findByRole('button', { name: /moving time.*90 min/i });

    fireEvent.click(movingTime);
    expect(screen.getByRole('region', { name: /last 12 weeks/i })).toHaveFocus();
    expect(screen.getByRole('button', { name: /week of 16 nov 2026/i })).toHaveAttribute(
      'aria-pressed',
      'true',
    );
    expect(screen.queryByRole('link', { name: /previous loop/i })).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /active days.*2 days/i }));
    expect(screen.getByRole('list', { name: /weekly moving time/i })).toHaveFocus();

    fireEvent.click(screen.getByRole('button', { name: /distance.*5.1 km/i }));
    expect(screen.getByRole('region', { name: /movement sessions/i })).toHaveFocus();
    expect(scrollIntoView).toHaveBeenCalledTimes(3);
  });

  it('expands the full stat grid without navigating to the session', async () => {
    render(<HistoryView />);
    const link = await screen.findByRole('link', { name: /riverside loop/i });
    expect(link).toHaveAttribute('href', '/movement/session?id=act_1');
    const card = link.closest('article');
    expect(card).not.toBeNull();
    const expand = within(card!).getByRole('button', { name: /show details for riverside loop/i });
    const statsId = expand.getAttribute('aria-controls');
    expect(statsId).toBeTruthy();
    expect(expand).toHaveAttribute('aria-expanded', 'false');
    expect(document.getElementById(statsId!)).not.toBeVisible();

    fireEvent.click(expand);
    expect(expand).toHaveAttribute('aria-expanded', 'true');
    expect(document.getElementById(statsId!)).toBeVisible();
    const stats = within(document.getElementById(statsId!)!);
    for (const label of [
      'Moving time',
      'Elapsed',
      'Pace',
      'Ascent',
      'Steps',
      'Cadence',
      'Source',
      'Confidence',
      'Local time',
    ]) {
      expect(stats.getByText(label)).toBeInTheDocument();
    }
    expect(stats.getByText('21:00')).toBeInTheDocument();
    expect(stats.getByText('10:27 /km')).toBeInTheDocument();
    expect(stats.getByText('95%')).toBeInTheDocument();
    expect(stats.getByText('09:00')).toBeInTheDocument();
    expect(navigation.push).not.toHaveBeenCalled();

    fireEvent.click(expand);
    expect(expand).toHaveAttribute('aria-expanded', 'false');
    expect(document.getElementById(statsId!)).not.toBeVisible();
    expect(navigation.push).not.toHaveBeenCalled();
  });

  it('keeps Dismissed sessions in a collapsed details section and restores them', async () => {
    render(<HistoryView />);
    await screen.findByRole('link', { name: /riverside loop/i });
    fireEvent.click(screen.getByRole('tab', { name: 'Dismissed' }));

    const summaryLabel = await screen.findByText(/dismissed sessions/i);
    const details = summaryLabel.closest('details');
    expect(details).not.toBeNull();
    expect(details).not.toHaveAttribute('open');

    fireEvent.click(details!.querySelector('summary')!);
    expect(details).toHaveAttribute('open');
    const restore = screen.getByRole('button', { name: /restore session act_d/i });
    fireEvent.click(restore);

    await waitFor(() => {
      expect(api.updateSession).toHaveBeenCalledWith('act_d', { status: 'recorded' });
      expect(screen.getByRole('tab', { name: 'Dismissed 0' })).toBeInTheDocument();
    });
    expect(screen.queryByRole('link', { name: /old loop/i })).not.toBeInTheDocument();
  });

  it('refreshes the source cache when a restore finishes after the filter changes', async () => {
    let resolveUpdate!: (value: MovementSession) => void;
    api.updateSession.mockImplementation(
      () =>
        new Promise<MovementSession>((resolve) => {
          resolveUpdate = resolve;
        }),
    );
    render(<HistoryView />);
    await screen.findByRole('link', { name: /riverside loop/i });
    fireEvent.click(screen.getByRole('tab', { name: 'Dismissed' }));
    const restore = await screen.findByRole('button', { name: /restore session act_d/i });

    fireEvent.click(restore);
    fireEvent.click(screen.getByRole('tab', { name: 'All 3' }));
    await act(async () => {
      restored = true;
      resolveUpdate(session({ id: 'act_d', status: 'recorded' }));
    });

    await waitFor(() => {
      expect(screen.getByRole('tab', { name: 'Dismissed 0' })).toBeInTheDocument();
    });
  });

  it('shows a recoverable list error instead of an empty state', async () => {
    api.listSessions.mockRejectedValue(new Error('core unreachable'));
    render(<HistoryView />);

    const alert = await screen.findByRole('alert');
    expect(within(alert).getByText(/core unreachable/i)).toBeInTheDocument();
    expect(screen.queryByRole('link', { name: /talk to po in chat/i })).not.toBeInTheDocument();

    api.listSessions.mockResolvedValue(recorded());
    fireEvent.click(within(alert).getByRole('button', { name: /try again/i }));
    expect(await screen.findByRole('link', { name: /riverside loop/i })).toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('offers a next action for an empty archive without rendering a zero summary', async () => {
    api.listSessions.mockResolvedValue([]);
    api.summary.mockResolvedValue(
      summary({ sessions: 0, activeDays: 0, movingS: 0, distanceM: 0, candidateCount: 0 }),
    );
    api.trend.mockResolvedValue({ weeks: [] });
    api.places.mockResolvedValue([]);
    render(<HistoryView />);

    expect(await screen.findByRole('link', { name: /talk to po in chat/i })).toHaveAttribute(
      'href',
      '/chat',
    );
    expect(screen.queryByRole('button', { name: /moving time/i })).not.toBeInTheDocument();
  });

  it('ignores a stale recorded response after switching to an on-demand view', async () => {
    let resolveRecorded!: (rows: MovementSession[]) => void;
    api.listSessions.mockImplementation((params: ListSessionsParams = {}) => {
      if (params.status === 'dismissed') return Promise.resolve([dismissed()]);
      if (params.status === 'candidate') return Promise.resolve([candidate()]);
      return new Promise<MovementSession[]>((resolve) => {
        resolveRecorded = resolve;
      });
    });
    render(<HistoryView />);
    await screen.findByRole('button', { name: /moving time.*90 min/i });

    fireEvent.click(screen.getByRole('tab', { name: 'Dismissed' }));
    expect(await screen.findByRole('tab', { name: 'Dismissed 1' })).toBeInTheDocument();

    await act(async () => {
      resolveRecorded(recorded());
    });
    expect(screen.getByRole('tab', { name: 'Dismissed 1' })).toHaveAttribute('aria-selected', 'true');
    expect(screen.queryByRole('link', { name: /riverside loop/i })).not.toBeInTheDocument();
  });

  it('keeps the weekly summary and trend available when places fail', async () => {
    api.places.mockRejectedValue(new Error('places unreachable'));
    render(<HistoryView />);

    expect(await screen.findByRole('button', { name: /moving time.*90 min/i })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /week of 16 nov 2026/i })).toBeInTheDocument();
    const alert = screen.getByRole('alert');
    expect(within(alert).getByText(/places unreachable/i)).toBeInTheDocument();
    expect(api.summary).toHaveBeenCalledWith({ period: 'week' });
    expect(api.trend).toHaveBeenCalledWith({ weeks: 12 });
  });
});
