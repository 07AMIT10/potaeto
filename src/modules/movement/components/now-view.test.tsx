import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { useRouter } from 'next/navigation';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useCore } from '@/components/providers/CoreProvider';
import { MovementApi } from '@/modules/movement/lib/api';
import type { MovementBridge, MovementState } from '@/modules/movement/native/movement';
import { NowView } from './NowView';

vi.mock('@/modules/movement/lib/api', () => ({ MovementApi: vi.fn() }));
vi.mock('@/components/providers/CoreProvider', () => ({ useCore: vi.fn() }));
vi.mock('next/navigation', () => ({ useRouter: vi.fn() }));

const native = vi.hoisted(() => ({
  available: false,
  listeners: [] as Array<(position: unknown) => void>,
  unregister: vi.fn(),
}));

vi.mock('@/modules/movement/native/movement', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/modules/movement/native/movement')>();
  return {
    ...actual,
    loadMovementBridge: vi.fn(async () => {
      throw new Error('unavailable');
    }),
    isMovementNativeAvailable: () => native.available,
    subscribeMovementPosition: (callback: (position: unknown) => void) => {
      native.listeners.push(callback);
      return Promise.resolve({ unregister: native.unregister });
    },
  };
});

// The real canvas needs WebGL2; a stub exposes the one interaction the Now
// view must react to (a user drag) and echoes the follow flag it was given.
vi.mock('./MovementMapCanvas', async () => {
  const React = await import('react');
  return {
    default: (props: { onUserPan?: () => void; live?: { follow?: boolean } }) =>
      React.createElement(
        'div',
        {
          'data-testid': 'mock-map-canvas',
          'data-follow': String(props.live?.follow),
        },
        React.createElement(
          'button',
          { type: 'button', onClick: props.onUserPan },
          'simulate pan',
        ),
      ),
  };
});

const geo = vi.hoisted(() => ({
  watchPosition: vi.fn(),
  clearWatch: vi.fn(),
}));

const T0 = 1_793_000_000_000;

const T = 111_194.9;
function north(metres: number): number {
  return metres / T;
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
    start: vi.fn(async () => movementState({ recording: true, sessionId: 'act_1' })),
    stop: vi.fn(async () => movementState()),
    pause: vi.fn(async () => movementState({ sessionId: 'act_1' })),
    resume: vi.fn(async () => movementState({ recording: true, sessionId: 'act_1' })),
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

function styleResponse() {
  return {
    ok: true,
    status: 200,
    headers: { get: () => 'application/json' },
    text: async () => JSON.stringify({ version: 8, sources: {}, layers: [] }),
  } as unknown as Response;
}

function emitPosition(tMs: number, lat: number): void {
  for (const listener of native.listeners) {
    listener({
      sessionId: 'act_1',
      seq: 1,
      tMs,
      lat,
      lon: 0,
      eleM: null,
      speedMps: 3,
      headingDeg: 0,
      accuracyM: 5,
    });
  }
}

const api = { samples: vi.fn() };
const router = { push: vi.fn(), refresh: vi.fn() };

beforeEach(() => {
  native.available = false;
  native.listeners.length = 0;
  native.unregister.mockReset();
  geo.watchPosition.mockReset().mockReturnValue(7);
  geo.clearWatch.mockReset();
  Object.defineProperty(navigator, 'geolocation', { configurable: true, value: geo });

  api.samples.mockReset().mockResolvedValue({ samples: [], stride: 1 });
  router.push.mockReset();
  router.refresh.mockReset();

  vi.mocked(MovementApi).mockImplementation(function () {
    return api as unknown as MovementApi;
  });
  vi.mocked(useCore).mockReturnValue({
    client: {},
    serverUrl: '',
  } as unknown as ReturnType<typeof useCore>);
  vi.mocked(useRouter).mockReturnValue(router as unknown as ReturnType<typeof useRouter>);
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
  Reflect.deleteProperty(navigator, 'geolocation');
});

describe('NowView idle', () => {
  it('shows a compact intro, a one-shot Find me map, and the setup disclosure', async () => {
    const bridge = makeBridge();
    render(<NowView mapStyleUrl="" loadBridge={async () => bridge} />);

    expect(
      screen.getByRole('heading', { level: 1, name: 'Now' }),
    ).toBeInTheDocument();
    expect(screen.getByText(/Ready when you are/)).toBeInTheDocument();
    expect(screen.getAllByText('Recording setup').length).toBeGreaterThan(0);

    fireEvent.click(screen.getByRole('button', { name: 'Find me' }));
    expect(geo.watchPosition).toHaveBeenCalledTimes(1);
    expect(geo.watchPosition.mock.calls[0][2]).toEqual({
      enableHighAccuracy: true,
      maximumAge: 1000,
      timeout: 15000,
    });

    const success = geo.watchPosition.mock.calls[0][0] as (value: unknown) => void;
    act(() => {
      success({
        timestamp: T0,
        coords: { latitude: 51.5, longitude: -0.1, accuracy: 8 },
      });
    });

    expect(geo.clearWatch).toHaveBeenCalledWith(7);
    expect(await screen.findByTestId('live-dot')).toBeInTheDocument();
    expect(api.samples).not.toHaveBeenCalled();
  });

  it('explains a denied Find me request without blocking setup', async () => {
    render(<NowView mapStyleUrl="" loadBridge={async () => makeBridge()} />);
    fireEvent.click(screen.getByRole('button', { name: 'Find me' }));

    const failure = geo.watchPosition.mock.calls[0][1] as () => void;
    act(() => failure());

    expect(
      await screen.findByText(/permission was denied or GPS is unavailable/),
    ).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Find me' })).toBeEnabled();
  });

  it('says recording controls are app-only when the bridge cannot load', async () => {
    render(
      <NowView
        mapStyleUrl=""
        loadBridge={async () => {
          throw new Error('unavailable');
        }}
      />,
    );
    expect(
      await screen.findByText(/only available in the Potaeto Android app/),
    ).toBeInTheDocument();
  });
});

describe('NowView recording', () => {
  it('renders the live map, status, stats, and controls for a recording session', async () => {
    native.available = true;
    const startedAt = Date.now() - 5000;
    const bridge = makeBridge({
      getState: vi.fn(async () =>
        movementState({ recording: true, sessionId: 'act_1', startedAt }),
      ),
    });

    render(<NowView mapStyleUrl="" loadBridge={async () => bridge} />);
    await screen.findByTestId('live-stats');

    expect(screen.getByRole('heading', { name: 'Live' })).toBeInTheDocument();
    expect(screen.getByTestId('live-status')).toHaveTextContent('Waiting for GPS');
    await waitFor(() =>
      expect(screen.getByTestId('live-elapsed')).toHaveTextContent('0:05'),
    );
    expect(screen.getByTestId('live-distance')).toHaveTextContent('—');
    expect(screen.getByRole('button', { name: 'Pause' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Finish' })).toBeInTheDocument();

    const fixTime = Date.now();
    await act(async () => {
      emitPosition(fixTime, 0);
      emitPosition(fixTime + 1000, north(3));
    });

    expect(screen.getByTestId('live-status')).toHaveTextContent('Recording');
    expect(screen.getByTestId('live-track-line')).toBeInTheDocument();
    expect(screen.getByTestId('live-dot')).toBeInTheDocument();
    expect(screen.getByTestId('live-distance')).toHaveTextContent('3 m');
  });

  it('reports a lost signal once fixes are older than ten seconds', async () => {
    vi.useFakeTimers();
    vi.setSystemTime(T0);
    native.available = true;
    const bridge = makeBridge({
      getState: vi.fn(async () =>
        movementState({ recording: true, sessionId: 'act_1', startedAt: T0 }),
      ),
    });

    render(<NowView mapStyleUrl="" loadBridge={async () => bridge} />);
    await act(async () => {});
    act(() => {
      emitPosition(T0, 0);
    });
    expect(screen.getByTestId('live-status')).toHaveTextContent('Recording');

    act(() => {
      vi.advanceTimersByTime(11_000);
    });
    expect(screen.getByTestId('live-status')).toHaveTextContent('Signal lost');
  });

  it('pauses and resumes from the native state, freezing the pill on Paused', async () => {
    const bridge = makeBridge({
      getState: vi.fn(async () =>
        movementState({ recording: true, sessionId: 'act_1', startedAt: T0 }),
      ),
    });
    let emitState: ((next: MovementState) => void) | null = null;
    bridge.onState = vi.fn(async (callback) => {
      emitState = callback;
      return { unregister: vi.fn() };
    });

    render(<NowView mapStyleUrl="" loadBridge={async () => bridge} />);
    await screen.findByRole('button', { name: 'Pause' });

    fireEvent.click(screen.getByRole('button', { name: 'Pause' }));
    await waitFor(() => expect(bridge.pause).toHaveBeenCalledTimes(1));

    act(() => {
      emitState?.(movementState({ sessionId: 'act_1', startedAt: T0 }));
    });
    expect(await screen.findByTestId('live-status')).toHaveTextContent('Paused');
    const resume = screen.getByRole('button', { name: 'Resume' });
    fireEvent.click(resume);
    await waitFor(() => expect(bridge.resume).toHaveBeenCalledTimes(1));
  });

  it('finishes with the id returned by stop and navigates to the session', async () => {
    const bridge = makeBridge({
      getState: vi.fn(async () =>
        movementState({ recording: true, sessionId: 'act_1', startedAt: T0 }),
      ),
      stop: vi.fn(async () => movementState({ sessionId: 'act_stopped' })),
    });

    render(<NowView mapStyleUrl="" loadBridge={async () => bridge} />);
    await screen.findByRole('button', { name: 'Finish' });
    fireEvent.click(screen.getByRole('button', { name: 'Finish' }));

    await waitFor(() =>
      expect(router.push).toHaveBeenCalledWith('/movement/session?id=act_stopped'),
    );
    expect(bridge.stop).toHaveBeenCalledTimes(1);
    expect(router.refresh).toHaveBeenCalled();
  });

  it('keeps the user on Now with a retry when finishing fails', async () => {
    const stop = vi
      .fn()
      .mockRejectedValueOnce(new Error('core down'))
      .mockResolvedValueOnce(movementState({ sessionId: 'act_retry' }));
    const bridge = makeBridge({
      getState: vi.fn(async () =>
        movementState({ recording: true, sessionId: 'act_1', startedAt: T0 }),
      ),
      stop,
    });

    render(<NowView mapStyleUrl="" loadBridge={async () => bridge} />);
    await screen.findByRole('button', { name: 'Finish' });
    fireEvent.click(screen.getByRole('button', { name: 'Finish' }));

    expect(await screen.findByRole('alert')).toHaveTextContent(/core down/);
    expect(router.push).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() =>
      expect(router.push).toHaveBeenCalledWith('/movement/session?id=act_retry'),
    );
  });

  it('backfills samples on mount and when the page becomes visible again', async () => {
    api.samples.mockResolvedValue({
      samples: [
        { tMs: T0, lat: 0, lon: 0, eleM: null, speedMps: null },
        { tMs: T0 + 1000, lat: north(4), lon: 0, eleM: null, speedMps: null },
      ],
      stride: 1,
    });
    const bridge = makeBridge({
      getState: vi.fn(async () =>
        movementState({ recording: true, sessionId: 'act_1', startedAt: T0 }),
      ),
    });

    render(<NowView mapStyleUrl="" loadBridge={async () => bridge} />);
    await waitFor(() =>
      expect(api.samples).toHaveBeenCalledWith('act_1', { maxPoints: 2000 }),
    );
    expect(await screen.findByTestId('live-track-line')).toBeInTheDocument();

    const descriptor = Object.getOwnPropertyDescriptor(Document.prototype, 'visibilityState');
    Object.defineProperty(document, 'visibilityState', {
      configurable: true,
      get: () => 'visible',
    });
    fireEvent(document, new Event('visibilitychange'));
    await waitFor(() => expect(api.samples).toHaveBeenCalledTimes(2));

    if (descriptor) {
      Object.defineProperty(Document.prototype, 'visibilityState', descriptor);
    } else {
      Reflect.deleteProperty(document, 'visibilityState');
    }
  });

  it('shows a re-center chip after a drag and restores follow when tapped', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(styleResponse()));
    const bridge = makeBridge({
      getState: vi.fn(async () =>
        movementState({ recording: true, sessionId: 'act_1', startedAt: T0 }),
      ),
    });

    render(<NowView mapStyleUrl="/map/style.json" loadBridge={async () => bridge} />);
    const canvas = await screen.findByTestId('mock-map-canvas');
    expect(canvas).toHaveAttribute('data-follow', 'true');
    expect(screen.queryByTestId('recenter')).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'simulate pan' }));
    expect(await screen.findByTestId('recenter')).toBeInTheDocument();
    expect(screen.getByTestId('mock-map-canvas')).toHaveAttribute('data-follow', 'false');

    fireEvent.click(screen.getByTestId('recenter'));
    expect(screen.queryByTestId('recenter')).not.toBeInTheDocument();
    expect(screen.getByTestId('mock-map-canvas')).toHaveAttribute('data-follow', 'true');
  });
});
