import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { MovementApi } from '@/modules/movement/lib/api';
import type { LiveFix, LiveTrack } from '@/modules/movement/lib/useLiveTrack';
import { useLiveTrack } from '@/modules/movement/lib/useLiveTrack';
import type { PlannedRoute } from '@/modules/movement/lib/types';
import {
  loadMovementBridge,
  type MovementBridge,
  type MovementState,
} from '@/modules/movement/native/movement';
import type { PlannerMapCanvasProps } from './PlannerMapCanvas';
import { RouteGuide } from './RouteGuide';

vi.mock('./PlannerMapCanvas', () => ({
  PlannerMapCanvas: (props: PlannerMapCanvasProps) => (
    <div
      data-testid="guide-map"
      data-traveled={JSON.stringify(props.traveled)}
      data-live={props.live ? `${props.live.lon},${props.live.lat}` : ''}
      data-follow={String(props.follow)}
    />
  ),
}));
vi.mock('@/modules/movement/lib/useLiveTrack', () => ({ useLiveTrack: vi.fn() }));
vi.mock('@/modules/movement/native/movement', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/modules/movement/native/movement')>();
  return { ...actual, loadMovementBridge: vi.fn() };
});

const T0 = 1_793_000_000_000;
const T = 111_194.9;
const eastLon = (metres: number) => metres / T;
const northLat = (metres: number) => metres / T;

const route: PlannedRoute = {
  id: 'route_1',
  userId: 'u1',
  name: 'Park loop',
  profile: 'foot',
  waypoints: [{ lat: 0, lon: 0 }, { lat: 0, lon: eastLon(1000) }],
  geometry: {
    type: 'LineString',
    coordinates: [[0, 0], [eastLon(1000), 0]],
  },
  steps: [
    { index: 0, distanceM: 500, durationS: 370, name: '', type: 'depart', modifier: null, location: [0, 0] },
    { index: 1, distanceM: 500, durationS: 370, name: 'Park Lane', type: 'turn', modifier: 'left', location: [eastLon(500), 0] },
    { index: 2, distanceM: 0, durationS: 0, name: '', type: 'arrive', modifier: null, location: [eastLon(1000), 0] },
  ],
  distanceM: 1000,
  durationS: 740,
  createdAt: '2026-11-29T09:00:00+00:00',
  updatedAt: '2026-11-29T09:00:00+00:00',
};

function fix(lon: number, lat: number, overrides: Partial<LiveFix> = {}): LiveFix {
  return {
    tMs: T0,
    lat,
    lon,
    eleM: null,
    speedMps: 1.35,
    headingDeg: 90,
    accuracyM: 5,
    source: 'browser',
    ...overrides,
  };
}

function trackAt(lon: number, lat: number, overrides: Partial<LiveTrack> = {}): LiveTrack {
  const last = fix(lon, lat);
  return {
    points: [last],
    last,
    headingDeg: 90,
    distanceM: 0,
    elapsedS: 0,
    paceSecKm: null,
    stale: false,
    source: 'browser',
    error: null,
    ingest: vi.fn(),
    ...overrides,
  };
}

function movementState(overrides: Partial<MovementState> = {}): MovementState {
  return {
    armed: false,
    recording: false,
    sessionId: null,
    startedAt: null,
    points: 0,
    error: null,
    ...overrides,
  };
}

function makeBridge(overrides: Partial<MovementBridge> = {}): MovementBridge {
  return {
    configure: vi.fn(async () => movementState()),
    arm: vi.fn(async () => movementState({ armed: true })),
    disarm: vi.fn(async () => movementState()),
    syncArmed: vi.fn(async () => {}),
    start: vi.fn(async () => movementState({ recording: true, sessionId: 'act_1', startedAt: T0 })),
    stop: vi.fn(async () => movementState({ sessionId: 'act_1' })),
    pause: vi.fn(async () => movementState({ sessionId: 'act_1' })),
    resume: vi.fn(async () => movementState({ recording: true, sessionId: 'act_1', startedAt: T0 })),
    getState: vi.fn(async () => movementState()),
    requestPermissions: vi.fn(async () => ({
      activityRecognition: true,
      notifications: true,
      fineLocation: true,
      coarseLocation: true,
      backgroundLocation: true,
      batteryOptimizationsIgnored: true,
    })),
    requestForegroundPermissions: vi.fn(async () => ({
      activityRecognition: true,
      notifications: true,
      fineLocation: true,
      coarseLocation: true,
      backgroundLocation: true,
      batteryOptimizationsIgnored: true,
    })),
    openSystemSettings: vi.fn(async () => ({
      activityRecognition: true,
      notifications: true,
      fineLocation: true,
      coarseLocation: true,
      backgroundLocation: true,
      batteryOptimizationsIgnored: true,
    })),
    onState: vi.fn(async () => ({ unregister: vi.fn() })),
    onPosition: vi.fn(async () => ({ unregister: vi.fn() })),
    ...overrides,
  };
}

const api = { samples: vi.fn() };

function renderGuide(overrides: Partial<Parameters<typeof RouteGuide>[0]> = {}) {
  const props: Parameters<typeof RouteGuide>[0] = {
    api: api as unknown as MovementApi,
    route,
    mapStyleUrl: '',
    onExit: vi.fn(),
    ...overrides,
  };
  return { ...render(<RouteGuide {...props} />), props };
}

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(T0);
  vi.mocked(useLiveTrack).mockReset().mockReturnValue(trackAt(eastLon(250), 0));
  vi.mocked(loadMovementBridge).mockReset().mockRejectedValue(new Error('unavailable'));
  api.samples.mockReset().mockResolvedValue({ samples: [], stride: 1 });
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.clearAllMocks();
});

describe('RouteGuide', () => {
  it('shows traveled route, live position, next instruction, remaining distance, and elapsed time', async () => {
    const { props } = renderGuide();
    await act(async () => {});

    expect(screen.getByRole('heading', { name: 'Park loop' })).toBeInTheDocument();
    expect(screen.getByText('In 250 m, turn left onto Park Lane')).toBeInTheDocument();
    expect(screen.getByText('750 m')).toBeInTheDocument();
    expect(screen.getByText('0:00')).toBeInTheDocument();
    const map = screen.getByTestId('guide-map');
    const traveled = JSON.parse(map.getAttribute('data-traveled') ?? '[]') as number[][];
    expect(traveled).toHaveLength(2);
    expect(traveled[0]).toEqual([0, 0]);
    expect(traveled[1][0]).toBeCloseTo(eastLon(250), 12);
    expect(traveled[1][1]).toBe(0);
    expect(map).toHaveAttribute('data-live', `${eastLon(250)},0`);
    expect(map).toHaveAttribute('data-follow', 'true');
    expect(useLiveTrack).toHaveBeenLastCalledWith({
      sessionId: null,
      recording: false,
      paused: false,
      startedAt: null,
      mode: 'browser',
    });

    await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
    expect(screen.getByText('0:05')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Exit guidance' }));
    expect(props.onExit).toHaveBeenCalledTimes(1);
  });

  it('warns only after more than ten seconds beyond 40 m and clears below 25 m', async () => {
    const { rerender, props } = renderGuide();
    vi.mocked(useLiveTrack).mockReturnValue(trackAt(eastLon(250), northLat(60)));
    rerender(<RouteGuide {...props} />);
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();

    await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(screen.getByRole('alert')).toHaveTextContent("You're 60 m off the route");

    vi.mocked(useLiveTrack).mockReturnValue(trackAt(eastLon(250), northLat(30)));
    rerender(<RouteGuide {...props} />);
    expect(screen.getByRole('alert')).toBeInTheDocument();

    vi.mocked(useLiveTrack).mockReturnValue(trackAt(eastLon(250), northLat(20)));
    rerender(<RouteGuide {...props} />);
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('announces arrival within 25 m of the destination with total time', async () => {
    vi.mocked(useLiveTrack).mockReturnValue(
      trackAt(eastLon(1000), northLat(10)),
    );
    renderGuide();
    await act(async () => { await vi.advanceTimersByTimeAsync(5000); });

    expect(screen.getByTestId('guide-arrival')).toHaveTextContent("You're here");
    expect(screen.getByTestId('guide-arrival')).toHaveTextContent('Total time 0:05');
    expect(screen.getByText('0 m')).toBeInTheDocument();
    expect(screen.getByRole('progressbar')).toHaveAttribute('aria-valuenow', '100');
  });

  it('falls back to Continue on the path when the route has no steps', () => {
    renderGuide({ route: { ...route, steps: [] } });
    expect(screen.getByText('Continue on the path')).toBeInTheDocument();
  });

  it('hides recording controls when the movement bridge is unavailable', async () => {
    renderGuide();
    await act(async () => {});
    expect(screen.queryByRole('button', { name: 'Record' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Finish' })).not.toBeInTheDocument();
  });

  it('records and finishes through the optional native bridge', async () => {
    const bridge = makeBridge();
    renderGuide({ loadBridge: async () => bridge });
    await act(async () => {});
    fireEvent.click(screen.getByRole('button', { name: 'Record' }));
    await act(async () => {});

    expect(bridge.start).toHaveBeenCalledTimes(1);
    expect(screen.getByRole('button', { name: 'Finish' })).toBeInTheDocument();
    expect(useLiveTrack).toHaveBeenLastCalledWith(expect.objectContaining({
      sessionId: 'act_1', recording: true, mode: 'auto',
    }));
    expect(api.samples).toHaveBeenCalledWith('act_1', { maxPoints: 5000 });

    fireEvent.click(screen.getByRole('button', { name: 'Finish' }));
    await act(async () => {});
    expect(bridge.stop).toHaveBeenCalledTimes(1);
    expect(screen.getByText('Recording finished.')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Record' })).toBeInTheDocument();
  });
});
