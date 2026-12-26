import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { Map as MapLibreMap } from 'maplibre-gl';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { CoreError } from '@/lib/core/client';
import type {
  MovementPlace,
  MovementRoute,
  MovementSample,
  MovementSessionDetail,
  MovementSessionPatch,
  MovementSplit,
} from '@/modules/movement/lib/types';
import { MovementApi } from '@/modules/movement/lib/api';
import { useCore } from '@/components/providers/CoreProvider';
import { MovementMap } from './MovementMap';
import { nearestSampleIndex, sampleSummary } from './MovementMapCanvas';
import { SessionChart } from './SessionChart';
import { SessionDetail } from './SessionDetail';
import { colourForSpeed, speedGradientStops } from './MovementMapCanvas';

vi.mock('@/modules/movement/lib/api', () => ({ MovementApi: vi.fn() }));
vi.mock('@/components/providers/CoreProvider', () => ({ useCore: vi.fn() }));

// MapLibre GL v6 is ESM-only and needs WebGL2; jsdom can do neither. The map
// wrapper is a separate client-only chunk, but a style still loads it, so the
// module itself is mocked. No MapLibre internals are asserted beyond the style
// object handed to the constructor.
const { mapInstances, setWorkerUrl } = vi.hoisted(() => ({
  mapInstances: [] as Array<Record<string, any>>,
  setWorkerUrl: vi.fn(),
}));

vi.mock('maplibre-gl', () => {
  const Map = vi.fn(function (this: unknown, options: unknown) {
    const instance = {
      options,
      on: vi.fn(),
      addSource: vi.fn(),
      addLayer: vi.fn(),
      getSource: vi.fn(),
      fitBounds: vi.fn(),
      easeTo: vi.fn(),
      getBounds: vi.fn(),
      setTerrain: vi.fn(),
      getPitch: vi.fn(() => 0),
      setPaintProperty: vi.fn(),
      setLayoutProperty: vi.fn(),
      remove: vi.fn(),
    };
    mapInstances.push(instance);
    return instance;
  });
  const AttributionControl = vi.fn();
  const addProtocol = vi.fn();
  return {
    default: { Map, AttributionControl, addProtocol, setWorkerUrl },
    Map,
    AttributionControl,
    addProtocol,
    setWorkerUrl,
  };
});
vi.mock('pmtiles', () => ({ Protocol: vi.fn(() => ({ tile: vi.fn() })) }));

// uPlot draws to canvas; keep the constructor and expose the opts so the test
// can drive the cursor hook the same way a pointer move would.
const { uplotInstances } = vi.hoisted(() => ({
  uplotInstances: [] as Array<{
    opts: Record<string, any>;
    data: unknown;
    over: HTMLDivElement;
    setCursor: ReturnType<typeof vi.fn>;
    valToPos: (val: number, scaleKey: string) => number;
  }>,
}));
vi.mock('uplot', () => ({
  default: class MockUPlot {
    opts: Record<string, any>;
    data: unknown;
    over: HTMLDivElement;
    setCursor: ReturnType<typeof vi.fn>;
    valToPos: (val: number, scaleKey: string) => number;
    constructor(opts: Record<string, any>, data: unknown) {
      this.opts = opts;
      this.data = data;
      this.over = document.createElement('div');
      this.over.getBoundingClientRect = () => ({
        left: 0,
        top: 0,
        width: 320,
        height: 200,
        right: 320,
        bottom: 200,
        x: 0,
        y: 0,
        toJSON: () => ({}),
      });
      // Mirror uPlot's nearest-point cursor so a touch test can observe the
      // same readout a finger would produce on the device. Real uPlot skips
      // the setCursor hook when fireHook is false (the second argument), so
      // an imperative sync from the parent must not echo back into onCursor.
      this.setCursor = vi.fn(({ left }: { left: number }, fireHook?: boolean) => {
        if (fireHook === false) return;
        const xs = (data as number[][])[0] ?? [];
        const index = xs.length
          ? Math.min(xs.length - 1, Math.max(0, Math.round((left / 320) * (xs.length - 1))))
          : -1;
        opts.hooks?.setCursor?.[0]?.({ cursor: { idx: index } });
      });
      this.valToPos = (val: number) => {
        const xs = (data as number[][])[0] ?? [];
        if (xs.length <= 1) return 0;
        let bestIndex = 0;
        let bestDiff = Number.POSITIVE_INFINITY;
        xs.forEach((x, index) => {
          const diff = Math.abs(x - val);
          if (diff < bestDiff) {
            bestDiff = diff;
            bestIndex = index;
          }
        });
        return (bestIndex / (xs.length - 1)) * 320;
      };
      uplotInstances.push(this);
    }
    setSize() {}
    destroy() {}
  },
}));

// The real canvas needs WebGL2. In capture mode a stub records the props the
// detail page forwards and exposes a button that selects a sample, so map-only
// interactions can be exercised without a GL context. Outside capture mode the
// real canvas is used, preserving the existing MapLibre style tests.
const canvasSpy = vi.hoisted(() => ({
  capture: false,
  props: null as Record<string, any> | null,
}));

vi.mock('./MovementMapCanvas', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./MovementMapCanvas')>();
  const React = await import('react');
  return {
    ...actual,
    default: (props: Record<string, any>) => {
      if (!canvasSpy.capture) return React.createElement(actual.default, props as never);
      canvasSpy.props = props;
      return React.createElement(
        'div',
        {
          'data-testid': 'mock-map-canvas',
          'data-chevrons': String(props.chevrons),
          'data-highlight': props.highlightRange
            ? `${props.highlightRange.fromM}-${props.highlightRange.toM}`
            : 'none',
        },
        React.createElement(
          'button',
          { type: 'button', onClick: () => props.onSampleSelect?.(1) },
          'simulate sample select',
        ),
      );
    },
  };
});

/** Minimal style response so `MovementMap` renders the canvas stub. */
function mapStyleResponse(): Response {
  return {
    ok: true,
    status: 200,
    headers: {
      get: (name: string) =>
        name === 'content-type' ? 'application/json' : null,
    },
    text: async () =>
      JSON.stringify({
        version: 8,
        glyphs: '/map/glyphs/{fontstack}/{range}.pbf',
        sprite: '/map/sprites/light',
        sources: {},
        layers: [],
      }),
  } as unknown as Response;
}

const lap = (overrides: Partial<MovementSplit> = {}): MovementSplit => ({
  idx: 0,
  startMs: 0,
  endMs: 660_000,
  distanceM: 1000,
  durationS: 660,
  avgHr: null,
  ascentM: 2,
  ...overrides,
});

const detail = (
  overrides: Partial<MovementSessionDetail> = {},
): MovementSessionDetail => ({
  id: 'act_1',
  userId: 'u1',
  kind: 'run',
  source: 'tap',
  status: 'recorded',
  startedAt: '2026-11-23T09:00:00+00:00',
  endedAt: '2026-11-23T09:22:00+00:00',
  tzOffsetMin: 0,
  durationS: 1320,
  movingS: 1260,
  distanceM: 5000,
  ascentM: 5,
  descentM: 4,
  avgSpeedMps: 3.97,
  avgPaceSecKm: 330,
  steps: 5200,
  cadenceSpm: 165,
  avgHr: null,
  maxHr: null,
  pointCount: 1320,
  confidence: 0.98,
  placeId: null,
  routeLabel: '',
  note: '',
  pipelineVer: '1',
  rawSha256: null,
  rawFormat: null,
  deviceId: null,
  createdAt: '2026-11-23T09:22:30+00:00',
  updatedAt: '2026-11-23T09:22:30+00:00',
  laps: [lap(), lap({ idx: 1, distanceM: 1010, durationS: 700, ascentM: 3 })],
  events: [],
  place: null,
  ...overrides,
});

const route = (): MovementRoute => ({
  type: 'FeatureCollection',
  features: [
    {
      type: 'Feature',
      geometry: {
        type: 'LineString',
        coordinates: [
          [0, 0],
          [0.01, 0.008],
          [0.02, 0.016],
        ],
      },
      properties: { activityId: 'act_1' },
    },
    {
      type: 'Feature',
      geometry: { type: 'Point', coordinates: [0, 0] },
      properties: { activityId: 'act_1', role: 'start' },
    },
    {
      type: 'Feature',
      geometry: { type: 'Point', coordinates: [0.02, 0.016] },
      properties: { activityId: 'act_1', role: 'end' },
    },
  ],
});

const samples = (): MovementSample[] => [
  { tMs: 1_792_756_800_000, lat: 0, lon: 0, eleM: 10, distanceM: null, speedMps: 3.9 },
  { tMs: 1_792_756_860_000, lat: 0.008, lon: 0.01, eleM: 13, distanceM: null, speedMps: 4.1 },
  { tMs: 1_792_756_920_000, lat: 0.016, lon: 0.02, eleM: 18, distanceM: null, speedMps: 4.3 },
];

/** Camera-follow helpers: a WebGL2-capable host, a loadable style, and
 *  drivers for the mock map's `load`/`dragstart` handlers and rAF frames. */
function enableWebGL2ForFollowTests() {
  vi.stubGlobal('WebGL2RenderingContext', class WebGL2RenderingContext {});
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue({} as never);
}

function stubMapStyleFetch() {
  const body = JSON.stringify({
    version: 8,
    glyphs: '/map/glyphs/{fontstack}/{range}.pbf',
    sprite: '/map/sprites/light',
    sources: {
      movement: {
        type: 'vector',
        url: 'pmtiles:///map/region-20261123.pmtiles',
      },
    },
    layers: [{ id: 'background', type: 'background' }],
  });
  vi.stubGlobal(
    'fetch',
    vi.fn().mockResolvedValue({
      ok: true,
      status: 200,
      headers: {
        get: (name: string) =>
          name.toLowerCase() === 'content-type' ? 'application/json' : null,
      },
      text: async () => body,
    } as unknown as Response),
  );
}

function mapEventHandler(
  instance: Record<string, any>,
  event: string,
): (() => void) | undefined {
  const calls = (instance.on as ReturnType<typeof vi.fn>).mock
    .calls as Array<[string, unknown]>;
  const call = calls.find(([name]) => name === event);
  return call?.[1] as (() => void) | undefined;
}

async function flushAnimationFrame() {
  await act(async () => {
    await new Promise<void>((resolve) => requestAnimationFrame(() => resolve()));
  });
}

/**
 * Controllable rAF clock for replay tests: frames only run when the test
 * hands out a timestamp, so playback advances by exactly dt × rate.
 */
function installFrameClock() {
  let nextId = 1;
  const pending = new Map<number, FrameRequestCallback>();
  const cancelled: number[] = [];
  vi.stubGlobal('requestAnimationFrame', (callback: FrameRequestCallback) => {
    const id = nextId;
    nextId += 1;
    pending.set(id, callback);
    return id;
  });
  vi.stubGlobal('cancelAnimationFrame', (id: number) => {
    cancelled.push(id);
    pending.delete(id);
  });
  return {
    cancelled,
    pendingIds: () => [...pending.keys()],
    pendingCount: () => pending.size,
    runFrame: (timestamp: number) => {
      const callbacks = [...pending.values()];
      pending.clear();
      callbacks.forEach((callback) => callback(timestamp));
    },
  };
}

const place = (overrides: Partial<MovementPlace> = {}): MovementPlace => ({
  id: 'plc_1',
  name: 'Riverside Park',
  lat: 0,
  lon: 0,
  radiusM: 150,
  kind: 'park',
  ...overrides,
});

const api = {
  getSession: vi.fn(),
  routeGeoJson: vi.fn(),
  samples: vi.fn(),
  places: vi.fn(),
  createPlace: vi.fn(),
  updateSession: vi.fn(),
  deleteSession: vi.fn(),
};

beforeEach(() => {
  uplotInstances.length = 0;
  mapInstances.length = 0;
  canvasSpy.capture = false;
  canvasSpy.props = null;
  Object.values(api).forEach((mock) => mock.mockReset());

  api.getSession.mockResolvedValue(detail());
  api.routeGeoJson.mockResolvedValue(route());
  api.samples.mockResolvedValue({ samples: samples(), stride: 1 });
  api.places.mockResolvedValue([place()]);
  api.createPlace.mockResolvedValue(place({ id: 'plc_new', name: 'Lake' }));
  api.updateSession.mockImplementation(
    async (_id: string, patch: MovementSessionPatch) => {
      const next = detail();
      if (patch.note !== undefined) next.note = patch.note;
      if (patch.routeLabel !== undefined) next.routeLabel = patch.routeLabel;
      if (patch.status !== undefined) next.status = patch.status;
      if (patch.placeId !== undefined) next.placeId = patch.placeId || null;
      return next;
    },
  );
  api.deleteSession.mockResolvedValue(undefined);

  vi.mocked(MovementApi).mockImplementation(function () {
    return api as unknown as MovementApi;
  });
  vi.mocked(useCore).mockReturnValue({
    client: {},
  } as unknown as ReturnType<typeof useCore>);
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
  localStorage.clear();
});

describe('SessionDetail', () => {
  it('renders distance, moving/elapsed time, ascent, prominent run pace, and splits', async () => {
    render(<SessionDetail sessionId="act_1" mapStyleUrl="" />);

    const stats = await screen.findByTestId('session-stats');
    expect(within(stats).getByText('5.0 km')).toBeInTheDocument();
    expect(within(stats).getByText('21:00')).toBeInTheDocument();
    expect(within(stats).getByText('22:00')).toBeInTheDocument();
    expect(within(stats).getByText('5 m')).toBeInTheDocument();
    expect(within(stats).getByTestId('primary-pace')).toHaveTextContent('5:30 /km');

    const splits = screen.getByTestId('splits');
    expect(within(splits).getByText('11:00 /km')).toBeInTheDocument();
    expect(within(splits).getByText('11:33 /km')).toBeInTheDocument();
    expect(within(splits).getAllByText('1.0 km')).toHaveLength(2);
  });

  it('keeps walk pace secondary rather than the hero stat', async () => {
    api.getSession.mockResolvedValue(
      detail({ kind: 'walk', distanceM: 2010, avgPaceSecKm: 627 }),
    );

    render(<SessionDetail sessionId="act_1" mapStyleUrl="" />);

    const stats = await screen.findByTestId('session-stats');
    expect(within(stats).getByText('2.0 km')).toBeInTheDocument();
    expect(within(stats).getByTestId('secondary-pace')).toHaveTextContent('10:27 /km');
    expect(screen.queryByTestId('primary-pace')).not.toBeInTheDocument();
  });

  it('shows a Session not found panel for a stale or deleted id', async () => {
    api.getSession.mockRejectedValue(new CoreError('Session not found', 404));

    render(<SessionDetail sessionId="act_missing" mapStyleUrl="" />);

    expect(
      await screen.findByRole('heading', { name: /session not found/i }),
    ).toBeInTheDocument();
    expect(screen.getByRole('link', { name: /browse movement/i })).toHaveAttribute(
      'href',
      '/movement',
    );
  });

  it('renders the plain-grid fallback and a Basemap unavailable note without a style', async () => {
    render(<SessionDetail sessionId="act_1" mapStyleUrl="" />);

    expect(await screen.findByTestId('route-fallback')).toBeInTheDocument();
    expect(screen.getByText(/basemap unavailable/i)).toBeInTheDocument();
    const line = screen.getByTestId('route-line-0');
    expect(line.getAttribute('points')).toBeTruthy();
  });

  it('degrades to the fallback when the style cannot produce a WebGL2 map', async () => {
    // No mapStyleUrl prop: the default `/map/style.json` loads the client-only
    // map chunk. jsdom has no WebGL2, so the wrapper must show the note.
    render(<SessionDetail sessionId="act_1" />);

    expect(await screen.findByTestId('route-fallback')).toBeInTheDocument();
    expect(await screen.findByText(/basemap unavailable/i)).toBeInTheDocument();
  });

  it('saves a note with PATCH and keeps the session on screen', async () => {
    render(<SessionDetail sessionId="act_1" mapStyleUrl="" />);

    const note = await screen.findByLabelText(/^note$/i);
    fireEvent.change(note, { target: { value: 'Felt strong on the last kilometre.' } });
    fireEvent.click(screen.getByRole('button', { name: /save note/i }));

    await waitFor(() => {
      expect(api.updateSession).toHaveBeenCalledWith('act_1', {
        note: 'Felt strong on the last kilometre.',
      });
    });
    expect(await screen.findByText(/note saved/i)).toBeInTheDocument();
  });

  it('saves a route label with PATCH', async () => {
    render(<SessionDetail sessionId="act_1" mapStyleUrl="" />);

    const label = await screen.findByLabelText(/route label/i);
    fireEvent.change(label, { target: { value: 'Morning loop' } });
    fireEvent.click(screen.getByRole('button', { name: /save label/i }));

    await waitFor(() => {
      expect(api.updateSession).toHaveBeenCalledWith('act_1', {
        routeLabel: 'Morning loop',
      });
    });
  });

  it('dismisses with status=dismissed and confirms before deleting', async () => {
    render(<SessionDetail sessionId="act_1" mapStyleUrl="" />);

    fireEvent.click(await screen.findByRole('button', { name: /dismiss this walk/i }));
    await waitFor(() => {
      expect(api.updateSession).toHaveBeenCalledWith('act_1', { status: 'dismissed' });
    });

    fireEvent.click(screen.getByRole('button', { name: /delete this walk/i }));
    expect(api.deleteSession).not.toHaveBeenCalled();
    const dialog = screen.getByRole('alertdialog');
    expect(dialog).toBeInTheDocument();
    // Focus moves into the dialog when it opens…
    expect(dialog).toHaveFocus();

    fireEvent.click(screen.getByRole('button', { name: /cancel/i }));
    // …and returns to the trigger when it closes.
    expect(screen.getByRole('button', { name: /delete this walk/i })).toHaveFocus();

    fireEvent.click(screen.getByRole('button', { name: /delete this walk/i }));
    fireEvent.click(screen.getByRole('button', { name: /delete permanently/i }));
    await waitFor(() => {
      expect(api.deleteSession).toHaveBeenCalledWith('act_1');
    });
    expect(await screen.findByText(/walk deleted/i)).toBeInTheDocument();
  });

  it('lists existing places and creates a new one from the session start', async () => {
    render(<SessionDetail sessionId="act_1" mapStyleUrl="" />);

    expect(await screen.findByText('Riverside Park')).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText(/new place name/i), {
      target: { value: 'Lake' },
    });
    fireEvent.click(screen.getByRole('button', { name: /create place from start/i }));

    await waitFor(() => {
      expect(api.createPlace).toHaveBeenCalledWith({
        name: 'Lake',
        lat: 0,
        lon: 0,
        radiusM: 150,
        kind: 'place',
      });
    });
    await waitFor(() => {
      expect(api.updateSession).toHaveBeenCalledWith('act_1', { placeId: 'plc_new' });
    });
  });

  it('refreshes the header when the place changes', async () => {
    const lake = place({ id: 'plc_2', name: 'Lake' });
    api.getSession.mockResolvedValue(detail({ placeId: 'plc_1', place: place() }));
    api.places.mockResolvedValue([place(), lake]);

    render(<SessionDetail sessionId="act_1" mapStyleUrl="" />);

    expect(
      await screen.findByRole('heading', { level: 1, name: 'Riverside Park' }),
    ).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText(/^place$/i), {
      target: { value: 'plc_2' },
    });

    await waitFor(() => {
      expect(api.updateSession).toHaveBeenCalledWith('act_1', { placeId: 'plc_2' });
    });
    expect(
      await screen.findByRole('heading', { level: 1, name: 'Lake' }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole('heading', { level: 1, name: 'Riverside Park' }),
    ).not.toBeInTheDocument();
  });

  it('shows an unnamed place in the header after clearing the place', async () => {
    api.getSession.mockResolvedValue(detail({ placeId: 'plc_1', place: place() }));

    render(<SessionDetail sessionId="act_1" mapStyleUrl="" />);

    expect(
      await screen.findByRole('heading', { level: 1, name: 'Riverside Park' }),
    ).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText(/^place$/i), {
      target: { value: '' },
    });

    await waitFor(() => {
      expect(api.updateSession).toHaveBeenCalledWith('act_1', { placeId: '' });
    });
    expect(
      await screen.findByRole('heading', { level: 1, name: 'Unnamed place' }),
    ).toBeInTheDocument();
  });

  it('offers a name-this-place call to action that focuses the picker', async () => {
    render(<SessionDetail sessionId="act_1" mapStyleUrl="" />);

    expect(
      await screen.findByRole('heading', { level: 1, name: 'Unnamed place' }),
    ).toBeInTheDocument();
    expect(screen.queryByText('No place label')).not.toBeInTheDocument();

    const cta = screen.getByRole('button', { name: /name this place/i });
    fireEvent.click(cta);

    expect(screen.getByLabelText(/new place name/i)).toHaveFocus();
    expect(document.getElementById('session-place-picker')).toBeInTheDocument();
  });

  it('hides the name-this-place call to action once a place is set', async () => {
    api.getSession.mockResolvedValue(detail({ placeId: 'plc_1', place: place() }));

    render(<SessionDetail sessionId="act_1" mapStyleUrl="" />);

    expect(
      await screen.findByRole('heading', { level: 1, name: 'Riverside Park' }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: /name this place/i }),
    ).not.toBeInTheDocument();
  });

  it('moves the map cursor when the chart cursor changes', async () => {
    render(<SessionDetail sessionId="act_1" mapStyleUrl="" />);

    await screen.findByTestId('session-chart');
    expect(screen.queryByTestId('map-cursor')).not.toBeInTheDocument();

    const plot = uplotInstances.at(-1);
    expect(plot).toBeTruthy();
    act(() => {
      plot!.opts.hooks.setCursor[0]({ cursor: { idx: 1 } });
    });
    // The detail tree coalesces chart cursor updates into an animation frame.
    await act(async () => {
      await new Promise<void>((resolve) => requestAnimationFrame(() => resolve()));
    });

    expect(screen.getByTestId('map-cursor')).toBeInTheDocument();
    expect(screen.getByTestId('chart-cursor')).toHaveTextContent('1:00');
  });

  it('auto-fits the samples stride for a long session so its tail is kept', async () => {
    const baseMs = 1_792_756_800_000;
    const decimated: MovementSample[] = [
      { tMs: baseMs, lat: 0, lon: 0, eleM: 10, distanceM: null, speedMps: 3.9 },
      { tMs: baseMs + 240_000, lat: 0.008, lon: 0.01, eleM: 13, distanceM: null, speedMps: 4.1 },
      { tMs: baseMs + 480_000, lat: 0.016, lon: 0.02, eleM: 18, distanceM: null, speedMps: 4.3 },
    ];
    api.getSession.mockResolvedValue(detail({ pointCount: 12000 }));
    api.samples.mockResolvedValue({ samples: decimated, stride: 4 });

    render(<SessionDetail sessionId="act_1" mapStyleUrl="" />);

    await screen.findByTestId('session-chart');
    expect(api.samples).toHaveBeenCalledWith('act_1', { stride: 4, maxPoints: 3000 });

    const plot = uplotInstances.at(-1);
    expect(plot).toBeTruthy();
    expect((plot!.data as number[][])[0]).toEqual([0, 240, 480]);

    act(() => {
      plot!.opts.hooks.setCursor[0]({ cursor: { idx: 2 } });
    });
    await act(async () => {
      await new Promise<void>((resolve) => requestAnimationFrame(() => resolve()));
    });

    expect(screen.getByTestId('chart-cursor')).toHaveTextContent('At 8:00');
    expect(screen.getByTestId('map-cursor')).toBeInTheDocument();
  });

  it('renders a pause chip that moves the chart cursor to the paused sample', async () => {
    api.getSession.mockResolvedValue(
      detail({
        events: [{ tMs: samples()[1].tMs, kind: 'pause', payload: {} }],
      }),
    );

    render(<SessionDetail sessionId="act_1" mapStyleUrl="" />);

    const chip = await screen.findByRole('button', { name: /pause.*1:00/i });
    expect(screen.getByTestId('chart-events')).toContainElement(chip);
    expect(chip).toHaveClass('min-h-11');

    fireEvent.click(chip);
    // The detail tree coalesces chart cursor updates into an animation frame.
    await act(async () => {
      await new Promise<void>((resolve) => requestAnimationFrame(() => resolve()));
    });

    expect(screen.getByTestId('chart-cursor')).toHaveTextContent('At 1:00');
  });

  it('shows no event chips for a session with no pause/resume/gap events', async () => {
    render(<SessionDetail sessionId="act_1" mapStyleUrl="" />);

    await screen.findByTestId('session-chart');
    expect(screen.queryByTestId('chart-events')).not.toBeInTheDocument();
  });

  it('enables chevrons and sample selection on the map canvas', async () => {
    canvasSpy.capture = true;
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(mapStyleResponse()));

    render(<SessionDetail sessionId="act_1" mapStyleUrl="/map/style.json" />);

    const canvas = await screen.findByTestId('mock-map-canvas');
    expect(canvas).toHaveAttribute('data-chevrons', 'true');
    expect(canvasSpy.props?.onSampleSelect).toEqual(expect.any(Function));
  });

  it('shows a text equivalent for a sample selected on the route', async () => {
    canvasSpy.capture = true;
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(mapStyleResponse()));

    render(<SessionDetail sessionId="act_1" mapStyleUrl="/map/style.json" />);

    await screen.findByTestId('mock-map-canvas');
    expect(screen.getByTestId('sample-readout')).toHaveTextContent(
      /tap the route/i,
    );

    fireEvent.click(screen.getByRole('button', { name: 'simulate sample select' }));

    const readout = screen.getByTestId('sample-readout');
    expect(readout).toHaveTextContent('At 1:00');
    expect(readout).toHaveTextContent('4:04 /km');
    expect(screen.getByTestId('chart-cursor')).toHaveTextContent('At 1:00');
  });

  it('toggles the plotted metric with an accessible pressed state', async () => {
    render(<SessionDetail sessionId="act_1" mapStyleUrl="" />);
    await screen.findByTestId('session-chart');

    const speed = screen.getByRole('button', { name: 'Speed' });
    const elevation = screen.getByRole('button', { name: 'Elevation' });
    expect(speed).toHaveAttribute('aria-pressed', 'true');
    expect(elevation).toHaveAttribute('aria-pressed', 'false');
    expect(uplotInstances.at(-1)?.opts.series).toHaveLength(2);

    fireEvent.click(elevation);

    expect(speed).toHaveAttribute('aria-pressed', 'false');
    expect(elevation).toHaveAttribute('aria-pressed', 'true');
    const plot = uplotInstances.at(-1);
    expect(plot?.opts.series).toHaveLength(2);
    expect(plot?.opts.series[1].scale).toBe('ele');
    expect(plot?.opts.axes[1].scale).toBe('ele');
    expect((plot?.data as number[][])[1]).toEqual([10, 13, 18]);
  });

  it('plays the marker at 10x, pauses, and resumes from the same sample', async () => {
    render(<SessionDetail sessionId="act_1" mapStyleUrl="" />);
    await screen.findByTestId('session-chart');

    vi.useFakeTimers();
    try {
      fireEvent.click(screen.getByRole('button', { name: 'Play' }));
      expect(screen.getByRole('button', { name: 'Pause' })).toHaveAttribute(
        'aria-pressed',
        'true',
      );

      act(() => {
        vi.advanceTimersByTime(6_000);
      });
      expect(screen.getByTestId('chart-cursor')).toHaveTextContent('At 1:00');
      expect(screen.getByTestId('map-cursor')).toBeInTheDocument();

      fireEvent.click(screen.getByRole('button', { name: 'Pause' }));
      act(() => {
        vi.advanceTimersByTime(20_000);
      });
      expect(screen.getByTestId('chart-cursor')).toHaveTextContent('At 1:00');
      expect(screen.getByRole('button', { name: 'Play' })).toHaveAttribute(
        'aria-pressed',
        'false',
      );

      fireEvent.click(screen.getByRole('button', { name: 'Play' }));
      act(() => {
        vi.advanceTimersByTime(7_000);
      });
      expect(screen.getByTestId('chart-cursor')).toHaveTextContent('At 2:00');
      expect(screen.getByRole('button', { name: 'Play' })).toHaveAttribute(
        'aria-pressed',
        'false',
      );
    } finally {
      vi.useRealTimers();
    }
  });

  it('highlights the selected split on the map and clears it on a second click', async () => {
    canvasSpy.capture = true;
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(mapStyleResponse()));
    const scrollIntoView = vi.fn();
    Object.defineProperty(Element.prototype, 'scrollIntoView', {
      configurable: true,
      value: scrollIntoView,
    });

    try {
      render(<SessionDetail sessionId="act_1" mapStyleUrl="/map/style.json" />);

      const canvas = await screen.findByTestId('mock-map-canvas');
      expect(canvas).toHaveAttribute('data-highlight', 'none');

      fireEvent.click(screen.getByRole('button', { name: 'Split 1' }));
      expect(screen.getByTestId('mock-map-canvas')).toHaveAttribute(
        'data-highlight',
        '0-1000',
      );
      expect(scrollIntoView).toHaveBeenCalledWith(
        expect.objectContaining({ block: 'start' }),
      );

      fireEvent.click(screen.getByRole('button', { name: 'Split 1' }));
      expect(screen.getByTestId('mock-map-canvas')).toHaveAttribute(
        'data-highlight',
        'none',
      );
    } finally {
      Reflect.deleteProperty(Element.prototype, 'scrollIntoView');
    }
  });

  it('advances the replay cursor by time at the selected rate and pauses on demand', async () => {
    const baseMs = 1_792_756_800_000;
    // Irregular gaps (10 s, then 100 s) prove playback advances by tMs,
    // not one index per frame: a short step inside the gap must stay put.
    api.samples.mockResolvedValue({
      samples: [
        { tMs: baseMs, lat: 0, lon: 0, eleM: 10, distanceM: null, speedMps: 3.9 },
        { tMs: baseMs + 10_000, lat: 0.002, lon: 0.003, eleM: 11, distanceM: null, speedMps: 4.0 },
        { tMs: baseMs + 110_000, lat: 0.008, lon: 0.01, eleM: 13, distanceM: null, speedMps: 4.1 },
        { tMs: baseMs + 120_000, lat: 0.016, lon: 0.02, eleM: 18, distanceM: null, speedMps: 4.3 },
      ],
      stride: 1,
    });
    const clock = installFrameClock();
    render(<SessionDetail sessionId="act_1" mapStyleUrl="" />);

    await screen.findByTestId('session-chart');
    const play = screen.getByRole('button', { name: /^play$/i });
    expect(screen.getByTestId('replay-controls')).toBeInTheDocument();
    const scrub = screen.getByLabelText(/replay position/i);
    expect(scrub).toHaveAttribute('max', '3');

    fireEvent.change(screen.getByLabelText(/replay rate/i), {
      target: { value: '10' },
    });
    fireEvent.click(play);
    expect(screen.getByRole('button', { name: /^pause$/i })).toBeInTheDocument();

    act(() => clock.runFrame(0));
    // dt 1 000 ms × rate 10 = 10 s of session time -> the 0:10 sample.
    act(() => clock.runFrame(1_000));
    expect(screen.getByTestId('chart-cursor')).toHaveTextContent('At 0:10');
    // Another 10 s of session time is still far from the 110 s sample, so
    // a time-based replay stays on 0:10 where an index step would move on.
    act(() => clock.runFrame(2_000));
    expect(screen.getByTestId('chart-cursor')).toHaveTextContent('At 0:10');
    // Crossing into the far sample by time lands on 1:50.
    act(() => clock.runFrame(11_000));
    expect(screen.getByTestId('chart-cursor')).toHaveTextContent('At 1:50');

    fireEvent.click(screen.getByRole('button', { name: /^pause$/i }));
    expect(screen.getByRole('button', { name: /^play$/i })).toBeInTheDocument();
    expect(clock.pendingCount()).toBe(0);
    act(() => clock.runFrame(50_000));
    expect(screen.getByTestId('chart-cursor')).toHaveTextContent('At 1:50');
  });

  it('changes replay speed with the rate select', async () => {
    const clock = installFrameClock();
    render(<SessionDetail sessionId="act_1" mapStyleUrl="" />);

    await screen.findByTestId('session-chart');
    fireEvent.change(screen.getByLabelText(/replay rate/i), {
      target: { value: '1' },
    });
    fireEvent.click(screen.getByRole('button', { name: /^play$/i }));

    act(() => clock.runFrame(0));
    // 1 s of wall time × rate 1 = 1 s of session time: still sample 0.
    act(() => clock.runFrame(1_000));
    expect(screen.getByTestId('chart-cursor')).toHaveTextContent('At 0:00');

    // The same wall time at rate 10 crosses the 60 s gap to sample 1.
    fireEvent.change(screen.getByLabelText(/replay rate/i), {
      target: { value: '10' },
    });
    act(() => clock.runFrame(2_000));
    expect(screen.getByTestId('chart-cursor')).toHaveTextContent('At 0:00');
    act(() => clock.runFrame(7_000));
    expect(screen.getByTestId('chart-cursor')).toHaveTextContent('At 1:00');
  });

  it('stops replay when it reaches the last sample', async () => {
    const clock = installFrameClock();
    render(<SessionDetail sessionId="act_1" mapStyleUrl="" />);

    await screen.findByTestId('session-chart');
    fireEvent.click(screen.getByRole('button', { name: /^play$/i }));

    act(() => clock.runFrame(0));
    act(() => clock.runFrame(200_000));

    expect(screen.getByTestId('chart-cursor')).toHaveTextContent('At 2:00');
    expect(screen.getByRole('button', { name: /^play$/i })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /^pause$/i })).not.toBeInTheDocument();
    expect(clock.pendingCount()).toBe(0);

    act(() => clock.runFrame(400_000));
    expect(screen.getByTestId('chart-cursor')).toHaveTextContent('At 2:00');
  });

  it('rebases replay when the chart cursor moves externally during playback', async () => {
    const clock = installFrameClock();
    render(<SessionDetail sessionId="act_1" mapStyleUrl="" />);

    await screen.findByTestId('session-chart');
    fireEvent.click(screen.getByRole('button', { name: /^play$/i }));
    act(() => clock.runFrame(0));

    // A chart pointer move (the same path event chips use) arrives while
    // replay is running; handleCursor is rAF-coalesced like playback.
    const plot = uplotInstances.at(-1);
    expect(plot).toBeTruthy();
    act(() => {
      plot!.opts.hooks.setCursor[0]({ cursor: { idx: 1 } });
    });
    act(() => clock.runFrame(1_000));
    expect(screen.getByTestId('chart-cursor')).toHaveTextContent('At 1:00');

    // Playback continues from the moved-to sample instead of snapping
    // back towards the start on the next frame.
    act(() => clock.runFrame(2_000));
    expect(screen.getByTestId('chart-cursor')).toHaveTextContent('At 1:00');
    expect(screen.getByRole('button', { name: /^pause$/i })).toBeInTheDocument();
  });

  it('cancels the pending replay frame on unmount', async () => {
    const clock = installFrameClock();
    const { unmount } = render(<SessionDetail sessionId="act_1" mapStyleUrl="" />);

    await screen.findByTestId('session-chart');
    fireEvent.click(screen.getByRole('button', { name: /^play$/i }));
    act(() => clock.runFrame(0));

    const pendingBeforeUnmount = clock.pendingIds();
    expect(pendingBeforeUnmount).toHaveLength(1);

    unmount();

    expect(clock.cancelled).toContain(pendingBeforeUnmount[0]);
    expect(clock.pendingCount()).toBe(0);
    // No queued callback remains to update state after unmount.
    act(() => clock.runFrame(100_000));
    expect(clock.pendingCount()).toBe(0);
  });

  it('pauses replay when the document becomes hidden', async () => {
    const clock = installFrameClock();
    render(<SessionDetail sessionId="act_1" mapStyleUrl="" />);

    await screen.findByTestId('session-chart');
    fireEvent.click(screen.getByRole('button', { name: /^play$/i }));
    act(() => clock.runFrame(0));
    expect(screen.getByRole('button', { name: /^pause$/i })).toBeInTheDocument();

    Object.defineProperty(document, 'hidden', {
      configurable: true,
      get: () => true,
    });
    try {
      fireEvent(document, new Event('visibilitychange'));
    } finally {
      Object.defineProperty(document, 'hidden', {
        configurable: true,
        get: () => false,
      });
    }

    expect(screen.getByRole('button', { name: /^play$/i })).toBeInTheDocument();
    expect(clock.pendingCount()).toBe(0);
  });

  it('scrubs the cursor, moves the map marker, and syncs the chart with fireHook=false', async () => {
    render(<SessionDetail sessionId="act_1" mapStyleUrl="" />);

    await screen.findByTestId('session-chart');
    const plot = uplotInstances.at(-1);
    expect(plot).toBeTruthy();
    plot!.setCursor.mockClear();

    const scrub = screen.getByLabelText(/replay position/i);
    expect(scrub).toHaveAttribute('min', '0');
    expect(scrub).toHaveAttribute('max', '2');
    fireEvent.change(scrub, { target: { value: '2' } });

    expect(screen.getByTestId('chart-cursor')).toHaveTextContent('At 2:00');
    expect(screen.getByTestId('map-cursor')).toBeInTheDocument();
    expect(scrub).toHaveValue('2');
    // The parent-driven sync must pass fireHook=false so the chart hook
    // does not echo the same index back into onCursor (an update loop).
    expect(plot!.setCursor).toHaveBeenCalledWith(
      expect.objectContaining({ left: 320 }),
      false,
    );
    expect(plot!.setCursor.mock.calls.at(-1)?.[1]).toBe(false);
  });

  it('renders the Follow toggle off by default in the replay row and flips it on click', async () => {
    render(<SessionDetail sessionId="act_1" mapStyleUrl="" />);

    await screen.findByTestId('session-chart');
    const toggle = screen.getByRole('button', { name: /^follow$/i });
    expect(screen.getByTestId('replay-controls')).toContainElement(toggle);
    expect(toggle).toHaveAttribute('aria-pressed', 'false');

    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute('aria-pressed', 'true');

    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute('aria-pressed', 'false');
  });

});

describe('SessionChart', () => {
  it('reports the decimated sample index through its cursor callback', () => {
    const onCursor = vi.fn();
    render(
      <SessionChart samples={samples()} cursorIndex={null} onCursor={onCursor} />,
    );

    const plot = uplotInstances.at(-1);
    expect(plot).toBeTruthy();
    expect(plot?.opts.series[1].scale).toBe('speed');
    expect((plot?.data as number[][])[1]).toEqual([14.04, 14.76, 15.48]);
    act(() => {
      plot!.opts.hooks.setCursor[0]({ cursor: { idx: 2 } });
    });

    expect(onCursor).toHaveBeenCalledWith(2);
  });

  it('shows distance, speed, pace and elevation in the cursor readout', () => {
    const cursorSamples: MovementSample[] = [
      { tMs: 1_792_756_800_000, lat: 0, lon: 0, eleM: 800, distanceM: 0, speedMps: 2.5 },
      { tMs: 1_792_756_860_000, lat: 0.008, lon: 0.01, eleM: 812, distanceM: 1250, speedMps: 2.5 },
    ];
    render(
      <SessionChart samples={cursorSamples} cursorIndex={1} onCursor={vi.fn()} />,
    );

    const readout = screen.getByTestId('chart-cursor');
    expect(readout).toHaveTextContent('At 1:00');
    // `format.distance` renders 1250 m as kilometres to one decimal place.
    expect(readout).toHaveTextContent('1.3 km');
    expect(readout).toHaveTextContent('9 km/h');
    expect(readout).toHaveTextContent('6:40 /km');
    expect(readout).toHaveTextContent('812 m');
    expect(readout).toHaveTextContent('At 1:00 · 1.3 km · 9 km/h · 6:40 /km · 812 m');
  });

  it('shows an em dash for missing distance in the cursor readout', () => {
    const cursorSamples: MovementSample[] = [
      { tMs: 1_792_756_800_000, lat: 0, lon: 0, eleM: 800, distanceM: null, speedMps: 2.5 },
      { tMs: 1_792_756_860_000, lat: 0.008, lon: 0.01, eleM: 812, distanceM: null, speedMps: 2.5 },
    ];
    render(
      <SessionChart samples={cursorSamples} cursorIndex={1} onCursor={vi.fn()} />,
    );

    const readout = screen.getByTestId('chart-cursor');
    // Old-core samples carry no distance; the segment dashes, never a
    // fabricated zero or a frontend-side recomputation.
    expect(readout).toHaveTextContent('At 1:00 · — · 9 km/h · 6:40 /km · 812 m');
    expect(readout.textContent).not.toContain('0 m');
  });

  it('shows em dashes instead of zeros in the cursor readout when speed and elevation are missing', () => {
    const cursorSamples: MovementSample[] = [
      { tMs: 1_792_756_800_000, lat: 0, lon: 0, eleM: null, distanceM: null, speedMps: null },
      { tMs: 1_792_756_860_000, lat: 0.008, lon: 0.01, eleM: null, distanceM: null, speedMps: null },
    ];
    render(
      <SessionChart samples={cursorSamples} cursorIndex={1} onCursor={vi.fn()} />,
    );

    const readout = screen.getByTestId('chart-cursor');
    expect(readout).toHaveTextContent('At 1:00 · — · — · — · —');
    expect(readout.textContent).not.toContain('0 km/h');
    expect(readout.textContent).not.toContain('0:00 /km');
    expect(readout.textContent).not.toContain('0 m');
  });

  it('dashes the pace for a near-zero speed while still showing the speed', () => {
    const cursorSamples: MovementSample[] = [
      { tMs: 1_792_756_800_000, lat: 0, lon: 0, eleM: 10, distanceM: null, speedMps: 0.05 },
      { tMs: 1_792_756_860_000, lat: 0.008, lon: 0.01, eleM: 11, distanceM: null, speedMps: 0.05 },
    ];
    render(
      <SessionChart samples={cursorSamples} cursorIndex={1} onCursor={vi.fn()} />,
    );

    const readout = screen.getByTestId('chart-cursor');
    // 0.05 m/s still reads as a (rounded) speed, but its pace would be
    // 333:20 /km, so the pace field must dash instead.
    expect(readout).toHaveTextContent('At 1:00 · — · 0 km/h · — · 11 m');
    expect(readout.textContent).not.toContain('333:20');
  });

  it('dashes non-finite speed and elevation in the cursor readout', () => {
    const cursorSamples: MovementSample[] = [
      { tMs: 1_792_756_800_000, lat: 0, lon: 0, eleM: Infinity, distanceM: null, speedMps: NaN },
      {
        tMs: 1_792_756_860_000,
        lat: 0.008,
        lon: 0.01,
        eleM: Infinity,
        distanceM: Infinity,
        speedMps: NaN,
      },
    ];
    render(
      <SessionChart samples={cursorSamples} cursorIndex={1} onCursor={vi.fn()} />,
    );

    const readout = screen.getByTestId('chart-cursor');
    expect(readout).toHaveTextContent('At 1:00 · — · — · — · —');
    expect(readout.textContent).not.toContain('NaN');
    expect(readout.textContent).not.toContain('Infinity');
  });

  it('plots only the requested metric with its own axis', () => {
    const onCursor = vi.fn();
    render(
      <SessionChart
        samples={samples()}
        cursorIndex={null}
        onCursor={onCursor}
        metric="elevation"
      />,
    );

    expect(screen.getByRole('region', { name: 'Elevation' })).toBeInTheDocument();
    const plot = uplotInstances.at(-1);
    expect(plot?.opts.scales.ele).toEqual({ auto: true });
    expect(plot?.opts.scales.speed).toBeUndefined();
    expect(plot?.opts.axes[1].scale).toBe('ele');
    expect((plot?.data as number[][])[1]).toEqual([10, 13, 18]);

    act(() => {
      plot!.opts.hooks.setCursor[0]({ cursor: { idx: 2 } });
    });
    expect(onCursor).toHaveBeenCalledWith(2);
  });

  it('tracks a touch swipe without drag-zoom and reports the nearest sample', () => {
    const onCursor = vi.fn();
    render(
      <SessionChart samples={samples()} cursorIndex={null} onCursor={onCursor} />,
    );

    const plot = uplotInstances.at(-1);
    expect(plot).toBeTruthy();
    expect(plot!.opts.cursor.drag).toEqual({ x: false, y: false });
    expect(plot!.opts.cursor.points.show).toBe(true);

    fireEvent.touchStart(plot!.over, {
      touches: [{ clientX: 160, clientY: 100 }],
    });

    expect(plot!.setCursor).toHaveBeenCalledWith(
      expect.objectContaining({ left: 160 }),
    );
    expect(onCursor).toHaveBeenCalledWith(1);
  });

  it('moves the detail readout from a touch swipe over the chart', async () => {
    render(<SessionDetail sessionId="act_1" mapStyleUrl="" />);

    await screen.findByTestId('session-chart');
    const plot = uplotInstances.at(-1);
    expect(plot).toBeTruthy();

    fireEvent.touchStart(plot!.over, {
      touches: [{ clientX: 160, clientY: 100 }],
    });
    await act(async () => {
      await new Promise<void>((resolve) => requestAnimationFrame(() => resolve()));
    });

    expect(screen.getByTestId('chart-cursor')).toHaveTextContent(
      'At 1:00 · — · 15 km/h · 4:04 /km · 13 m',
    );
    expect(screen.getByTestId('map-cursor')).toBeInTheDocument();
  });

  it('calls onCursor with the nearest sample when an event chip is clicked', () => {
    const onCursor = vi.fn();
    const fixtureSamples = samples();
    render(
      <SessionChart
        samples={fixtureSamples}
        events={[
          { tMs: fixtureSamples[1].tMs + 10_000, kind: 'gps_gap', payload: {} },
        ]}
        cursorIndex={null}
        onCursor={onCursor}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /GPS gap.*1:10/i }));

    // 1:10 is nearer the 1:00 sample than the 2:00 sample.
    expect(onCursor).toHaveBeenCalledWith(1);
  });

  it('only chips pause, resume and gps_gap events', () => {
    const fixtureSamples = samples();
    render(
      <SessionChart
        samples={fixtureSamples}
        events={[
          { tMs: fixtureSamples[0].tMs, kind: 'start', payload: {} },
          { tMs: fixtureSamples[1].tMs, kind: 'pause', payload: {} },
          { tMs: fixtureSamples[1].tMs + 30_000, kind: 'resume', payload: {} },
          { tMs: fixtureSamples[2].tMs, kind: 'gps_gap', payload: {} },
          { tMs: fixtureSamples[2].tMs, kind: 'stop', payload: {} },
        ]}
        cursorIndex={null}
        onCursor={vi.fn()}
      />,
    );

    expect(screen.getByRole('button', { name: /Pause · 1:00/i })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Resume · 1:30/i })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /GPS gap · 2:00/i })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /start/i })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /stop/i })).not.toBeInTheDocument();
  });

  it('renders no chips row when events are omitted', () => {
    render(
      <SessionChart samples={samples()} cursorIndex={null} onCursor={vi.fn()} />,
    );

    expect(screen.queryByTestId('chart-events')).not.toBeInTheDocument();
  });

  it('syncs an external cursorIndex to uPlot with fireHook=false and does not echo onCursor', () => {
    const onCursor = vi.fn();
    const fixtureSamples = samples();
    const { rerender } = render(
      <SessionChart samples={fixtureSamples} cursorIndex={null} onCursor={onCursor} />,
    );

    const plot = uplotInstances.at(-1);
    expect(plot).toBeTruthy();
    plot!.setCursor.mockClear();
    onCursor.mockClear();

    rerender(
      <SessionChart samples={fixtureSamples} cursorIndex={1} onCursor={onCursor} />,
    );

    expect(plot!.valToPos(60, 'x')).toBe(160);
    expect(plot!.setCursor).toHaveBeenCalledWith(
      expect.objectContaining({ left: 160 }),
      false,
    );
    expect(plot!.setCursor.mock.calls.at(-1)?.[1]).toBe(false);
    expect(onCursor).not.toHaveBeenCalled();
  });
});

describe('MovementMapCanvas helpers', () => {
  it('finds the nearest sample in metre space and summarizes it', () => {
    expect(nearestSampleIndex(samples(), 0.0101, 0.008)).toBe(1);
    const summary = sampleSummary(samples(), 1);
    expect(summary?.elapsedS).toBe(60);
    expect(summary?.paceSecKm).toBeCloseTo(1000 / 4.1, 5);
    expect(summary?.distanceM).toBeGreaterThan(1300);
    expect(summary?.elevationM).toBe(13);
  });
});

describe('MovementMap', () => {
  const CORE = 'http://192.0.2.10:8010';

  const coreStyle = () => ({
    version: 8,
    glyphs: '/map/glyphs/{fontstack}/{range}.pbf',
    sprite: '/map/sprites/light',
    sources: {
      movement: {
        type: 'vector',
        url: 'pmtiles:///map/region-20261123.pmtiles',
      },
    },
    layers: [{ id: 'background', type: 'background' }],
  });

  function styleResponse(
    body: string,
    init: { status?: number; contentType?: string } = {},
  ) {
    const status = init.status ?? 200;
    const contentType = init.contentType ?? 'application/json';
    return {
      ok: status >= 200 && status < 300,
      status,
      headers: {
        get: (name: string) => (name === 'content-type' ? contentType : null),
      },
      text: async () => body,
    } as unknown as Response;
  }

  function enableWebGL2() {
    vi.stubGlobal('WebGL2RenderingContext', class WebGL2RenderingContext {});
    vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(
      {} as never,
    );
  }

  async function renderLoadedMapWithBounds(contains: () => boolean) {
    enableWebGL2ForFollowTests();
    stubMapStyleFetch();
    const onFollowChange = vi.fn();
    const element = (cursorIndex: number | null) => (
      <MovementMap
        route={route()}
        styleUrl="/map/style.json"
        coreBaseUrl={CORE}
        samples={samples()}
        cursorIndex={cursorIndex}
        follow
        onFollowChange={onFollowChange}
      />
    );
    const { rerender } = render(element(null));
    await waitFor(() => expect(mapInstances.length).toBeGreaterThan(0));
    const instance = mapInstances.at(-1)!;
    instance.getSource.mockReturnValue({ setData: vi.fn() });
    instance.getBounds.mockReturnValue({ contains });
    const loadHandler = mapEventHandler(instance, 'load');
    expect(loadHandler).toBeTruthy();
    act(() => loadHandler!());
    return {
      instance,
      onFollowChange,
      rerenderTo: (cursorIndex: number | null) => rerender(element(cursorIndex)),
    };
  }

  async function renderLoadedRouteMap(initialSamples: MovementSample[]) {
    enableWebGL2ForFollowTests();
    stubMapStyleFetch();
    const elementFor = (routeSamples: MovementSample[]) => (
      <MovementMap
        route={route()}
        styleUrl="/map/style.json"
        coreBaseUrl={CORE}
        samples={routeSamples}
        cursorIndex={null}
      />
    );
    const rendered = render(elementFor(initialSamples));
    await waitFor(() => expect(mapInstances.length).toBeGreaterThan(0));
    const instance = mapInstances.at(-1)!;
    const routeSource = { setData: vi.fn() };
    instance.getSource.mockImplementation((id: string) =>
      id === 'movement-route' ? routeSource : { setData: vi.fn() },
    );
    instance.getBounds.mockReturnValue({ contains: () => true });
    const loadHandler = mapEventHandler(instance, 'load');
    expect(loadHandler).toBeTruthy();
    act(() => loadHandler!());
    return {
      instance,
      routeSource,
      rerenderWithSamples: (nextSamples: MovementSample[]) =>
        rendered.rerender(elementFor(nextSamples)),
    };
  }

  function terrainStyleBody(withDem: boolean) {
    return JSON.stringify({
      version: 8,
      glyphs: '/map/glyphs/{fontstack}/{range}.pbf',
      sprite: '/map/sprites/light',
      sources: {
        movement: {
          type: 'vector',
          url: 'pmtiles:///map/region-20261123.pmtiles',
        },
        ...(withDem
          ? {
              dem: {
                type: 'raster-dem',
                encoding: 'terrarium',
                tileSize: 512,
                maxzoom: 12,
                tiles: ['pmtiles:///map/terrain.pmtiles/{z}/{x}/{y}'],
              },
            }
          : {}),
      },
      layers: [{ id: 'background', type: 'background' }],
    });
  }

  async function renderLoadedTerrainMap(options: {
    withDem: boolean;
    demPresentOnMap?: boolean;
    terrainEnabled?: boolean;
    pitch?: number;
  }) {
    enableWebGL2ForFollowTests();
    vi.stubGlobal(
      'fetch',
      vi
        .fn()
        .mockResolvedValue(styleResponse(terrainStyleBody(options.withDem))),
    );
    render(
      <MovementMap
        route={route()}
        styleUrl="/map/style.json"
        coreBaseUrl={CORE}
        samples={samples()}
        cursorIndex={null}
        terrainEnabled={options.terrainEnabled}
      />,
    );
    await waitFor(() => expect(mapInstances.length).toBeGreaterThan(0));
    const instance = mapInstances.at(-1)!;
    instance.getSource.mockImplementation((id: string) =>
      id === 'dem'
        ? options.demPresentOnMap === false
          ? undefined
          : { id }
        : { setData: vi.fn() },
    );
    instance.getPitch.mockReturnValue(options.pitch ?? 0);
    const loadHandler = mapEventHandler(instance, 'load');
    expect(loadHandler).toBeTruthy();
    act(() => loadHandler!());
    return instance;
  }

  it('never leaves a blank card when the route is missing', () => {
    render(
      <MovementMap
        route={null}
        styleUrl=""
        samples={[]}
        cursorIndex={null}
      />,
    );

    expect(screen.getByTestId('route-fallback')).toBeInTheDocument();
    expect(screen.getByText(/route unavailable/i)).toBeInTheDocument();
  });

  it('fetches the style from the core origin and passes absolute assets to MapLibre', async () => {
    enableWebGL2();
    const fetchMock = vi
      .fn()
      .mockResolvedValue(styleResponse(JSON.stringify(coreStyle())));
    vi.stubGlobal('fetch', fetchMock);

    render(
      <MovementMap
        route={route()}
        styleUrl="/map/style.json"
        coreBaseUrl={CORE}
        samples={samples()}
        cursorIndex={null}
      />,
    );

    await waitFor(() => expect(MapLibreMap).toHaveBeenCalled());
    expect(setWorkerUrl).toHaveBeenCalledWith('/maplibre/maplibre-gl-worker.js');
    expect(fetchMock.mock.calls[0][0]).toBe(`${CORE}/map/style.json`);

    const mapMock = MapLibreMap as unknown as ReturnType<typeof vi.fn>;
    const options = mapMock.mock.calls.at(-1)?.[0] as {
      style: {
        glyphs: string;
        sprite: string;
        sources: Record<string, { url: string }>;
      };
    };
    expect(options.style.sources.movement.url).toBe(
      `pmtiles://${CORE}/map/region-20261123.pmtiles`,
    );
    expect(options.style.glyphs).toBe(
      `${CORE}/map/glyphs/{fontstack}/{range}.pbf`,
    );
    expect(options.style.sprite).toBe(`${CORE}/map/sprites/light`);
    expect(screen.queryByTestId('route-fallback')).not.toBeInTheDocument();
  });

  it.each([
    ['a 404', styleResponse('<html>missing</html>', { status: 404, contentType: 'text/html' })],
    ['an HTML SPA fallback', styleResponse('<html>app</html>', { contentType: 'text/html' })],
    ['invalid JSON', styleResponse('not json')],
  ])('keeps the plain-grid fallback when the style is %s', async (_label, response) => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(response));

    render(
      <MovementMap
        route={route()}
        styleUrl="/map/style.json"
        coreBaseUrl={CORE}
        samples={samples()}
        cursorIndex={null}
      />,
    );

    expect(await screen.findByTestId('route-fallback')).toBeInTheDocument();
    expect(screen.getByText(/basemap unavailable/i)).toBeInTheDocument();
    expect(screen.getByTestId('route-line-0')).toBeInTheDocument();
  });

  it('uses whatever core origin it is given, with no host baked in', async () => {
    const other = 'http://198.51.100.7:9000';
    const fetchMock = vi
      .fn()
      .mockResolvedValue(styleResponse(JSON.stringify(coreStyle())));
    vi.stubGlobal('fetch', fetchMock);

    render(
      <MovementMap
        route={route()}
        styleUrl="/map/style.json"
        coreBaseUrl={other}
        samples={samples()}
        cursorIndex={null}
      />,
    );

    await waitFor(() => expect(fetchMock).toHaveBeenCalled());
    expect(fetchMock.mock.calls[0][0]).toBe(`${other}/map/style.json`);
  });

  it('resolves through the persisted core URL when no base is passed', async () => {
    localStorage.setItem('potaeto_core_url', `${CORE}/`);
    const fetchMock = vi
      .fn()
      .mockResolvedValue(styleResponse(JSON.stringify(coreStyle())));
    vi.stubGlobal('fetch', fetchMock);

    render(
      <MovementMap
        route={route()}
        styleUrl="/map/style.json"
        samples={samples()}
        cursorIndex={null}
      />,
    );

    await waitFor(() => expect(fetchMock).toHaveBeenCalled());
    expect(fetchMock.mock.calls[0][0]).toBe(`${CORE}/map/style.json`);
  });

  it('eases to the cursor sample when follow is on and it is outside the map bounds', async () => {
    const { instance, rerenderTo } = await renderLoadedMapWithBounds(() => false);

    rerenderTo(1);
    await flushAnimationFrame();

    expect(instance.easeTo).toHaveBeenCalledWith({
      center: [0.01, 0.008],
      duration: 250,
    });
  });

  it('does not ease when follow is on and the cursor sample is inside the map bounds', async () => {
    const { instance, rerenderTo } = await renderLoadedMapWithBounds(() => true);

    rerenderTo(1);
    await flushAnimationFrame();

    expect(instance.getBounds).toHaveBeenCalled();
    expect(instance.easeTo).not.toHaveBeenCalled();
  });

  it('calls onFollowChange with false when the map dragstarts', async () => {
    const { instance, onFollowChange } = await renderLoadedMapWithBounds(() => false);

    const dragstartHandler = mapEventHandler(instance, 'dragstart');
    expect(dragstartHandler).toBeTruthy();
    act(() => dragstartHandler!());

    expect(onFollowChange).toHaveBeenCalledWith(false);
  });

  it('calls onMapClick with the clicked lat/lon when the map is clicked', async () => {
    enableWebGL2ForFollowTests();
    stubMapStyleFetch();
    const onMapClick = vi.fn();
    render(
      <MovementMap
        route={route()}
        styleUrl="/map/style.json"
        coreBaseUrl={CORE}
        samples={samples()}
        cursorIndex={null}
        onMapClick={onMapClick}
      />,
    );

    await waitFor(() => expect(mapInstances.length).toBeGreaterThan(0));
    const instance = mapInstances.at(-1)!;
    instance.getSource.mockReturnValue({ setData: vi.fn() });
    const loadHandler = mapEventHandler(instance, 'load');
    expect(loadHandler).toBeTruthy();
    act(() => loadHandler!());

    const clickHandler = mapEventHandler(instance, 'click') as
      | ((event: unknown) => void)
      | undefined;
    expect(clickHandler).toBeTruthy();
    // Real MapLibre LngLat carries `lng`; the brief's mock shape uses `lon`.
    act(() => clickHandler!({ lngLat: { lat: 0.005, lng: 0.006 } }));
    act(() => clickHandler!({ lngLat: { lat: 0.007, lon: 0.008 } }));

    expect(onMapClick).toHaveBeenCalledWith(0.005, 0.006);
    expect(onMapClick).toHaveBeenCalledWith(0.007, 0.008);
  });

  it('does not register a map click handler when onMapClick is omitted', async () => {
    const { instance } = await renderLoadedRouteMap([]);

    // The canvas still registers its layer-scoped sample click; the plain
    // map click (used for place creation) must not exist without a consumer.
    const plainClickCalls = (
      instance.on as ReturnType<typeof vi.fn>
    ).mock.calls.filter(
      (call: unknown[]) => call[0] === 'click' && typeof call[1] === 'function',
    );
    expect(plainClickCalls).toHaveLength(0);
  });

  it('adds the route source with lineMetrics and a speed line-gradient built from samples', async () => {
    const routeSamples: MovementSample[] = [
      { tMs: 1_792_756_800_000, lat: 0, lon: 0, eleM: 10, distanceM: null, speedMps: 0 },
      { tMs: 1_792_756_860_000, lat: 0.004, lon: 0.005, eleM: 11, distanceM: null, speedMps: 1.4 },
      { tMs: 1_792_756_920_000, lat: 0.008, lon: 0.02, eleM: 12, distanceM: null, speedMps: 5 },
    ];
    const { instance } = await renderLoadedRouteMap(routeSamples);

    const sourceCall = (instance.addSource as ReturnType<typeof vi.fn>).mock.calls.find(
      (call: any[]) => call[0] === 'movement-route',
    );
    expect(sourceCall).toBeTruthy();
    const sourceSpec = sourceCall![1] as Record<string, any>;
    expect(sourceSpec.type).toBe('geojson');
    expect(sourceSpec.lineMetrics).toBe(true);

    const lineFeature = sourceSpec.data.features.find(
      (feature: Record<string, any>) => feature.geometry.type === 'LineString',
    );
    expect(lineFeature.geometry.coordinates).toEqual(
      routeSamples.map((sample) => [sample.lon, sample.lat]),
    );
    const pointRoles = sourceSpec.data.features
      .filter((feature: Record<string, any>) => feature.geometry.type === 'Point')
      .map((feature: Record<string, any>) => feature.properties?.role);
    expect(pointRoles).toEqual(['start', 'end']);

    const layerCall = (instance.addLayer as ReturnType<typeof vi.fn>).mock.calls.find(
      (call: any[]) => call[0]?.id === 'movement-route-line',
    );
    expect(layerCall).toBeTruthy();
    const paint = layerCall![0].paint as Record<string, any>;
    const gradient = paint['line-gradient'] as unknown[];
    expect(gradient.slice(0, 3)).toEqual(['interpolate', ['linear'], ['line-progress']]);
    expect(gradient[3]).toBe(0);
    expect(gradient[4]).toBe('#64748b');
    expect(gradient).toContain('#2f8f83');
    expect(gradient.at(-2)).toBe(1);
    expect(gradient.at(-1)).toBe('#dc2626');
    expect(paint['line-color']).toBeUndefined();
  });

  it('paints the route with the plain orange line-color when every sample speed is null', async () => {
    const routeSamples: MovementSample[] = [
      { tMs: 1_792_756_800_000, lat: 0, lon: 0, eleM: 10, distanceM: null, speedMps: null },
      { tMs: 1_792_756_860_000, lat: 0.004, lon: 0.005, eleM: 11, distanceM: null, speedMps: null },
      { tMs: 1_792_756_920_000, lat: 0.008, lon: 0.02, eleM: 12, distanceM: null, speedMps: null },
    ];
    const { instance } = await renderLoadedRouteMap(routeSamples);

    const sourceCall = (instance.addSource as ReturnType<typeof vi.fn>).mock.calls.find(
      (call: any[]) => call[0] === 'movement-route',
    );
    expect(sourceCall![1]).toMatchObject({ type: 'geojson', lineMetrics: true });

    const layerCall = (instance.addLayer as ReturnType<typeof vi.fn>).mock.calls.find(
      (call: any[]) => call[0]?.id === 'movement-route-line',
    );
    const paint = layerCall![0].paint as Record<string, any>;
    expect(paint['line-color']).toBe('#ed751a');
    expect(paint['line-gradient']).toBeUndefined();
  });

  it('rebuilds the route line and its gradient when samples arrive after mount', async () => {
    const lateSamples: MovementSample[] = [
      { tMs: 1_792_756_800_000, lat: 0, lon: 0, eleM: 10, distanceM: null, speedMps: 0 },
      { tMs: 1_792_756_860_000, lat: 0.004, lon: 0.005, eleM: 11, distanceM: null, speedMps: 2.5 },
      { tMs: 1_792_756_920_000, lat: 0.008, lon: 0.02, eleM: 12, distanceM: null, speedMps: 5 },
    ];
    const { instance, routeSource, rerenderWithSamples } =
      await renderLoadedRouteMap([]);

    rerenderWithSamples(lateSamples);

    expect(routeSource.setData).toHaveBeenCalled();
    const rebuilt = routeSource.setData.mock.calls.at(-1)![0] as Record<string, any>;
    const lineFeature = rebuilt.features.find(
      (feature: Record<string, any>) => feature.geometry.type === 'LineString',
    );
    expect(lineFeature.geometry.coordinates).toEqual(
      lateSamples.map((sample) => [sample.lon, sample.lat]),
    );
    expect(instance.setPaintProperty).toHaveBeenCalledWith(
      'movement-route-line',
      'line-gradient',
      expect.arrayContaining(['interpolate', ['linear'], ['line-progress']]),
    );

    // A later all-null sample set must drop the gradient again rather than
    // leaving stale stops painted over the rebuilt line.
    rerenderWithSamples(
      lateSamples.map((sample) => ({ ...sample, distanceM: null, speedMps: null })),
    );
    expect(instance.setPaintProperty).toHaveBeenCalledWith(
      'movement-route-line',
      'line-gradient',
      undefined,
    );
    expect(instance.setPaintProperty).toHaveBeenCalledWith(
      'movement-route-line',
      'line-color',
      '#ed751a',
    );
  });

  it('still sets line-color when unsetting the gradient throws', async () => {
    const lateSamples: MovementSample[] = [
      { tMs: 1_792_756_800_000, lat: 0, lon: 0, eleM: 10, distanceM: null, speedMps: 0 },
      { tMs: 1_792_756_860_000, lat: 0.004, lon: 0.005, eleM: 11, distanceM: null, speedMps: 2.5 },
      { tMs: 1_792_756_920_000, lat: 0.008, lon: 0.02, eleM: 12, distanceM: null, speedMps: 5 },
    ];
    const { instance, rerenderWithSamples } = await renderLoadedRouteMap([]);

    rerenderWithSamples(lateSamples);

    // Throw selectively on only the gradient-unset call (undefined value);
    // every other paint call records normally.
    instance.setPaintProperty.mockClear();
    instance.setPaintProperty.mockImplementation(
      (_layerId: string, property: string, value: unknown) => {
        if (property === 'line-gradient' && value === undefined) {
          throw new Error('gradient unset failed');
        }
      },
    );

    rerenderWithSamples(lateSamples.map((sample) => ({ ...sample, distanceM: null, speedMps: null })));

    expect(instance.setPaintProperty).toHaveBeenCalledWith(
      'movement-route-line',
      'line-gradient',
      undefined,
    );
    expect(instance.setPaintProperty).toHaveBeenCalledWith(
      'movement-route-line',
      'line-color',
      '#ed751a',
    );
  });

  it('renders no 3D terrain toggle when the loaded style has no dem source', async () => {
    const instance = await renderLoadedTerrainMap({
      withDem: false,
      demPresentOnMap: false,
    });

    expect(screen.queryByTestId('terrain-toggle')).not.toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: /^3d terrain$/i }),
    ).not.toBeInTheDocument();
    expect(instance.setTerrain).not.toHaveBeenCalled();
  });

  it('toggles terrain with the dem source at exaggeration 1.4 and pitches the map', async () => {
    const instance = await renderLoadedTerrainMap({ withDem: true });

    const toggle = await screen.findByTestId('terrain-toggle');
    expect(toggle).toHaveTextContent('3D');
    expect(
      screen.getByRole('button', { name: /^3d terrain$/i }),
    ).toBeInTheDocument();
    expect(toggle).toHaveAttribute('aria-pressed', 'false');
    expect(instance.setTerrain).not.toHaveBeenCalled();

    fireEvent.click(toggle);

    await waitFor(() => {
      expect(instance.setTerrain).toHaveBeenCalledWith({
        source: 'dem',
        exaggeration: 1.4,
      });
    });
    expect(toggle).toHaveAttribute('aria-pressed', 'true');
    // Pitch starts at 0 (< 30), so enabling terrain pitches up to 60.
    expect(instance.easeTo).toHaveBeenCalledWith({ pitch: 60 });

    fireEvent.click(toggle);

    await waitFor(() => {
      expect(instance.setTerrain).toHaveBeenCalledWith(null);
    });
    expect(toggle).toHaveAttribute('aria-pressed', 'false');
    expect(instance.easeTo).toHaveBeenCalledWith({ pitch: 0 });
  });

  it('does not pitch up when enabling terrain above a 30 degree pitch', async () => {
    const instance = await renderLoadedTerrainMap({
      withDem: true,
      pitch: 45,
    });

    const toggle = await screen.findByTestId('terrain-toggle');
    fireEvent.click(toggle);

    await waitFor(() => {
      expect(instance.setTerrain).toHaveBeenCalledWith({
        source: 'dem',
        exaggeration: 1.4,
      });
    });
    expect(instance.easeTo).not.toHaveBeenCalledWith({ pitch: 60 });
    expect(instance.easeTo).not.toHaveBeenCalled();
  });

  it('applies initially-enabled terrain on map load without a toggle click', async () => {
    const instance = await renderLoadedTerrainMap({
      withDem: true,
      terrainEnabled: true,
    });

    const toggle = await screen.findByTestId('terrain-toggle');
    expect(toggle).toHaveAttribute('aria-pressed', 'true');
    expect(instance.setTerrain).toHaveBeenCalledWith({
      source: 'dem',
      exaggeration: 1.4,
    });
    expect(instance.easeTo).toHaveBeenCalledWith({ pitch: 60 });
  });

  it('is a silent no-op when terrain is enabled but the dem source is missing on the map', async () => {
    // Enabled via the prop before load: the load-time application must not
    // throw, must not call setTerrain, and must not flip to the fallback.
    let instance: Record<string, any>;
    await expect(
      (async () => {
        instance = await renderLoadedTerrainMap({
          withDem: true,
          demPresentOnMap: false,
          terrainEnabled: true,
        });
      })(),
    ).resolves.not.toThrow();

    const toggle = await screen.findByTestId('terrain-toggle');
    expect(toggle).toHaveAttribute('aria-pressed', 'true');
    expect(instance!.setTerrain).not.toHaveBeenCalled();
    expect(screen.queryByTestId('route-fallback')).not.toBeInTheDocument();

    // Toggling off and back on while the source is missing also stays a
    // silent no-op rather than throwing or falling back.
    fireEvent.click(toggle);
    fireEvent.click(toggle);
    expect(instance!.setTerrain).not.toHaveBeenCalled();
    expect(screen.queryByTestId('route-fallback')).not.toBeInTheDocument();
  });

  it('keeps the basemap and resets terrain when a DEM source error fires', async () => {
    const instance = await renderLoadedTerrainMap({
      withDem: true,
      terrainEnabled: true,
    });
    const toggle = await screen.findByTestId('terrain-toggle');
    expect(toggle).toHaveAttribute('aria-pressed', 'true');

    const errorHandler = mapEventHandler(instance, 'error') as
      | ((event: unknown) => void)
      | undefined;
    expect(errorHandler).toBeTruthy();

    // Dem-target shape first.
    instance.setTerrain.mockClear();
    instance.easeTo.mockClear();
    act(() =>
      errorHandler!({
        target: { id: 'dem' },
        error: new Error('DEM tile failed'),
      }),
    );

    expect(screen.queryByTestId('route-fallback')).not.toBeInTheDocument();
    expect(toggle).toHaveAttribute('aria-pressed', 'false');
    expect(instance.setTerrain).toHaveBeenCalledWith(null);
    expect(instance.easeTo).toHaveBeenCalledWith({ pitch: 0 });

    // Bundled MapLibre v6 reaches the map listener with the map as target
    // and the source id on `sourceId` (bubbled parent data), so that shape
    // must discriminate as DEM too.
    instance.setTerrain.mockClear();
    instance.easeTo.mockClear();
    act(() =>
      errorHandler!({
        sourceId: 'dem',
        target: instance,
        error: new Error('DEM tile failed again'),
      }),
    );

    expect(screen.queryByTestId('route-fallback')).not.toBeInTheDocument();
    expect(toggle).toHaveAttribute('aria-pressed', 'false');
    expect(instance.setTerrain).toHaveBeenCalledWith(null);
    expect(instance.easeTo).toHaveBeenCalledWith({ pitch: 0 });
  });

  it('still falls back to the plain grid for a non-DEM map error', async () => {
    const instance = await renderLoadedTerrainMap({ withDem: true });

    const errorHandler = mapEventHandler(instance, 'error') as
      | ((event: unknown) => void)
      | undefined;
    expect(errorHandler).toBeTruthy();
    act(() =>
      errorHandler!({
        sourceId: 'movement',
        target: { id: 'movement' },
        error: new Error('vector tile failed'),
      }),
    );

    expect(await screen.findByTestId('route-fallback')).toBeInTheDocument();
    expect(screen.getByText(/basemap unavailable/i)).toBeInTheDocument();
  });

  const multiFeatureRoute = (): MovementRoute => ({
    type: 'FeatureCollection',
    features: [
      {
        type: 'Feature',
        geometry: { type: 'LineString', coordinates: [[0, 0], [0.01, 0.008]] },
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
      // Degenerate one-point line (the core can emit one for a capped stored
      // route). The overview must skip it in bounds, heatmap points, fallback
      // polylines, and the canvas line source; its far-away coord (9, 9) makes
      // any leak visible in every assertion below.
      {
        type: 'Feature',
        geometry: { type: 'LineString', coordinates: [[9, 9]] },
        properties: { activityId: 'act_bad' },
      },
    ],
  });

  async function renderLoadedBulkMap(options: {
    route: MovementRoute;
    heatmap?: boolean;
    withDem?: boolean;
  }) {
    enableWebGL2ForFollowTests();
    vi.stubGlobal(
      'fetch',
      vi
        .fn()
        .mockResolvedValue(
          styleResponse(
            options.withDem ? terrainStyleBody(true) : JSON.stringify(coreStyle()),
          ),
        ),
    );
    const elementFor = (heatmap?: boolean) => (
      // samples/cursorIndex deliberately omitted: overview callers rely on
      // the optional-with-defaults contract.
      <MovementMap
        route={options.route}
        styleUrl="/map/style.json"
        coreBaseUrl={CORE}
        heatmap={heatmap ?? options.heatmap}
      />
    );
    const rendered = render(elementFor());
    await waitFor(() => expect(mapInstances.length).toBeGreaterThan(0));
    const instance = mapInstances.at(-1)!;
    instance.getSource.mockImplementation((id: string) =>
      id === 'dem' ? { id } : { setData: vi.fn() },
    );
    const loadHandler = mapEventHandler(instance, 'load');
    expect(loadHandler).toBeTruthy();
    act(() => loadHandler!());
    return {
      instance,
      rerenderHeatmap: (heatmap: boolean) => rendered.rerender(elementFor(heatmap)),
    };
  }

  function layerCallFor(instance: Record<string, any>, id: string) {
    return (instance.addLayer as ReturnType<typeof vi.fn>).mock.calls.find(
      (call: any[]) => call[0]?.id === id,
    )?.[0] as Record<string, any> | undefined;
  }

  it('fits bounds across every feature and skips degenerate lines in the canvas source', async () => {
    const { instance } = await renderLoadedBulkMap({ route: multiFeatureRoute() });

    expect(instance.fitBounds).toHaveBeenCalledWith(
      [
        [0, 0],
        [0.06, 0.05],
      ],
      { padding: 28, maxZoom: 16, duration: 0 },
    );

    const sourceCall = (
      instance.addSource as ReturnType<typeof vi.fn>
    ).mock.calls.find((call: any[]) => call[0] === 'movement-route');
    expect(sourceCall).toBeTruthy();
    const lines = (sourceCall![1].data.features as Record<string, any>[]).filter(
      (feature) => feature.geometry.type === 'LineString',
    );
    expect(lines.map((feature) => feature.geometry.coordinates)).toEqual([
      [
        [0, 0],
        [0.01, 0.008],
      ],
      [
        [0.05, 0.04],
        [0.06, 0.05],
      ],
    ]);

    // Heatmap off by default: the line shows, the heatmap layer stays hidden.
    expect(layerCallFor(instance, 'movement-route-line')?.layout?.visibility).toBe(
      'visible',
    );
    expect(layerCallFor(instance, 'movement-heatmap')?.layout?.visibility).toBe('none');
  });

  it('adds a heatmap layer over derived weighted points and hides the line when heatmap is on', async () => {
    const { instance } = await renderLoadedBulkMap({
      route: multiFeatureRoute(),
      heatmap: true,
    });

    const heatSourceCall = (
      instance.addSource as ReturnType<typeof vi.fn>
    ).mock.calls.find((call: any[]) => call[0] === 'movement-heatmap');
    expect(heatSourceCall).toBeTruthy();
    const points = heatSourceCall![1].data.features as Record<string, any>[];
    expect(points.map((feature) => feature.geometry.coordinates)).toEqual([
      [0, 0],
      [0.01, 0.008],
      [0.05, 0.04],
      [0.06, 0.05],
    ]);
    expect(points.every((feature) => feature.geometry.type === 'Point')).toBe(true);
    expect(points.every((feature) => feature.properties?.weight === 1)).toBe(true);

    const heatLayer = layerCallFor(instance, 'movement-heatmap');
    expect(heatLayer?.type).toBe('heatmap');
    expect(heatLayer?.source).toBe('movement-heatmap');
    expect(heatLayer?.layout?.visibility).toBe('visible');
    expect(heatLayer?.paint?.['heatmap-weight']).toEqual(['get', 'weight']);
    expect(layerCallFor(instance, 'movement-route-line')?.layout?.visibility).toBe(
      'none',
    );
  });

  it('flips line and heatmap visibility when the heatmap prop changes after load', async () => {
    const { instance, rerenderHeatmap } = await renderLoadedBulkMap({
      route: multiFeatureRoute(),
    });

    instance.setLayoutProperty.mockClear();
    rerenderHeatmap(true);
    expect(instance.setLayoutProperty).toHaveBeenCalledWith(
      'movement-route-line',
      'visibility',
      'none',
    );
    expect(instance.setLayoutProperty).toHaveBeenCalledWith(
      'movement-heatmap',
      'visibility',
      'visible',
    );

    rerenderHeatmap(false);
    expect(instance.setLayoutProperty).toHaveBeenCalledWith(
      'movement-route-line',
      'visibility',
      'visible',
    );
    expect(instance.setLayoutProperty).toHaveBeenCalledWith(
      'movement-heatmap',
      'visibility',
      'none',
    );
  });

  it('draws one fallback polyline per feature and no connecting segment', () => {
    render(<MovementMap route={multiFeatureRoute()} styleUrl="" />);

    expect(screen.getByTestId('route-fallback')).toBeInTheDocument();
    const lines = screen.getAllByTestId(/route-line-\d+/);
    expect(lines).toHaveLength(2);
    expect(screen.getByTestId('route-line-0')).toBeInTheDocument();
    expect(screen.getByTestId('route-line-1')).toBeInTheDocument();
    // Each polyline holds only its own feature's two projected points: a
    // joined single polyline (or the degenerate feature) would show here.
    for (const line of lines) {
      expect(line.getAttribute('points')?.trim().split(/\s+/)).toHaveLength(2);
    }
  });

  it('shows the terrain toggle on the bulk overview map too', async () => {
    const { instance } = await renderLoadedBulkMap({
      route: multiFeatureRoute(),
      heatmap: true,
      withDem: true,
    });

    const toggle = await screen.findByTestId('terrain-toggle');
    fireEvent.click(toggle);

    await waitFor(() => {
      expect(instance.setTerrain).toHaveBeenCalledWith({
        source: 'dem',
        exaggeration: 1.4,
      });
    });
  });
});

describe('speed gradient helpers', () => {
  const gradientSample = (
    lon: number,
    speedMps: number | null,
    lat = 0,
  ): MovementSample => ({
    tMs: 1_792_756_800_000,
    lat,
    lon,
    eleM: null,
    distanceM: null,
    speedMps,
  });

  it('colourForSpeed returns the fixed global scale anchors and clamps outside it', () => {
    expect(colourForSpeed(0)).toBe('#64748b');
    expect(colourForSpeed(1.4)).toBe('#2f8f83');
    expect(colourForSpeed(2.5)).toBe('#e8a33d');
    expect(colourForSpeed(3.5)).toBe('#ed751a');
    expect(colourForSpeed(5)).toBe('#dc2626');
    expect(colourForSpeed(99)).toBe('#dc2626');
    expect(colourForSpeed(-1)).toBe('#64748b');
    expect(colourForSpeed(null)).toBe('#ed751a');
  });

  it('colourForSpeed interpolates between scale anchors', () => {
    // Halfway between slate #64748b (100,116,139) at 0 m/s and teal
    // #2f8f83 (47,143,131) at 1.4 m/s is (74,130,135).
    expect(colourForSpeed(0.7)).toBe('#4a8287');
  });

  it('speedGradientStops maps mixed speeds to monotonic stops from 0 to 1', () => {
    const samples = [
      gradientSample(0, 0),
      gradientSample(0.01, 1.4),
      gradientSample(0.02, 2.5),
      gradientSample(0.03, 3.5),
      gradientSample(0.04, 6),
    ];

    const stops = speedGradientStops(samples);

    expect(stops.map(([, colour]) => colour)).toEqual([
      '#64748b',
      '#2f8f83',
      '#e8a33d',
      '#ed751a',
      '#dc2626',
    ]);
    const progresses = stops.map(([progress]) => progress);
    expect(progresses[0]).toBe(0);
    expect(progresses.at(-1)).toBe(1);
    expect(progresses[1]).toBeCloseTo(0.25);
    expect(progresses[2]).toBeCloseTo(0.5);
    expect(progresses[3]).toBeCloseTo(0.75);
    for (let index = 1; index < progresses.length; index += 1) {
      expect(progresses[index]).toBeGreaterThanOrEqual(progresses[index - 1]);
      expect(progresses[index]).toBeGreaterThan(0);
      expect(progresses[index]).toBeLessThanOrEqual(1);
    }
  });

  it('speedGradientStops collapses duplicate progress from stationary samples', () => {
    const samples = [
      gradientSample(0, 0),
      gradientSample(0, 2.5),
      gradientSample(0.01, 2.5),
      gradientSample(0.02, 5),
    ];

    const stops = speedGradientStops(samples);
    const progresses = stops.map(([progress]) => progress);

    expect(new Set(progresses).size).toBe(progresses.length);
    expect(progresses[0]).toBe(0);
    expect(progresses.at(-1)).toBe(1);
    expect(stops.map(([, colour]) => colour)).toEqual([
      '#64748b',
      '#e8a33d',
      '#dc2626',
    ]);
  });

  it('speedGradientStops forward-fills null speeds and starts with orange before any speed', () => {
    const samples = [
      gradientSample(0, null),
      gradientSample(0.01, 1.4),
      gradientSample(0.02, null),
      gradientSample(0.03, 3.5),
    ];

    const stops = speedGradientStops(samples);

    expect(stops.map(([, colour]) => colour)).toEqual([
      '#ed751a',
      '#2f8f83',
      '#ed751a',
    ]);
    expect(stops[0][0]).toBe(0);
    expect(stops.at(-1)![0]).toBe(1);
  });

  it('speedGradientStops returns an empty array when every speed is null or there are no samples', () => {
    expect(
      speedGradientStops([
        gradientSample(0, null),
        gradientSample(0.01, null),
        gradientSample(0.02, null),
      ]),
    ).toEqual([]);
    expect(speedGradientStops([])).toEqual([]);
  });
});

// Kept after MovementMap: creating a real (mock) map flips the canvas
// module's page-lifetime worker flag, which the style-fetch test above
// asserts on its own first creation.
describe('SessionDetail camera follow', () => {
  it('turns Follow off when the map is dragged', async () => {
    enableWebGL2ForFollowTests();
    stubMapStyleFetch();
    render(<SessionDetail sessionId="act_1" />);

    await screen.findByTestId('session-chart');
    await waitFor(() => expect(mapInstances.length).toBeGreaterThan(0));
    const instance = mapInstances.at(-1)!;
    instance.getSource.mockReturnValue({ setData: vi.fn() });
    const loadHandler = mapEventHandler(instance, 'load');
    expect(loadHandler).toBeTruthy();
    act(() => loadHandler!());

    fireEvent.click(screen.getByRole('button', { name: /^follow$/i }));
    expect(screen.getByRole('button', { name: /^follow$/i })).toHaveAttribute(
      'aria-pressed',
      'true',
    );

    const dragstartHandler = mapEventHandler(instance, 'dragstart');
    expect(dragstartHandler).toBeTruthy();
    act(() => dragstartHandler!());
    expect(screen.getByRole('button', { name: /^follow$/i })).toHaveAttribute(
      'aria-pressed',
      'false',
    );
  });

  it('creates a place from a clicked map point with the form radius and kind', async () => {
    enableWebGL2ForFollowTests();
    stubMapStyleFetch();
    render(<SessionDetail sessionId="act_1" />);

    await screen.findByTestId('session-chart');
    await waitFor(() => expect(mapInstances.length).toBeGreaterThan(0));
    const instance = mapInstances.at(-1)!;
    instance.getSource.mockReturnValue({ setData: vi.fn() });
    instance.getBounds.mockReturnValue({ contains: () => true });

    const loadHandler = mapEventHandler(instance, 'load');
    expect(loadHandler).toBeTruthy();
    act(() => loadHandler!());

    const clickHandler = mapEventHandler(instance, 'click') as
      | ((event: unknown) => void)
      | undefined;
    expect(clickHandler).toBeTruthy();
    act(() => clickHandler!({ lngLat: { lat: 0.005, lng: 0.006 } }));

    fireEvent.change(screen.getByLabelText(/new place name/i), {
      target: { value: 'Lake' },
    });
    fireEvent.change(screen.getByLabelText(/radius/i), {
      target: { value: '250' },
    });
    fireEvent.change(screen.getByLabelText(/kind/i), {
      target: { value: 'park' },
    });
    fireEvent.click(
      screen.getByRole('button', { name: /create place from map point/i }),
    );

    await waitFor(() => {
      expect(api.createPlace).toHaveBeenCalledWith({
        name: 'Lake',
        lat: 0.005,
        lon: 0.006,
        radiusM: 250,
        kind: 'park',
      });
    });
    await waitFor(() => {
      expect(api.updateSession).toHaveBeenCalledWith('act_1', { placeId: 'plc_new' });
    });
    // Assignment succeeded, so the pending clicked point is cleared and the
    // form centres on the session start again.
    await waitFor(() => {
      expect(
        screen.getByRole('button', { name: /create place from start/i }),
      ).toBeInTheDocument();
    });
    expect(
      screen.queryByRole('button', { name: /create place from map point/i }),
    ).not.toBeInTheDocument();
  });

  it('keeps the clicked point and form values when assigning the created place fails, and reuses the created place on retry', async () => {
    enableWebGL2ForFollowTests();
    stubMapStyleFetch();
    api.updateSession.mockRejectedValueOnce(new Error('Assignment failed'));
    render(<SessionDetail sessionId="act_1" />);

    await screen.findByTestId('session-chart');
    await waitFor(() => expect(mapInstances.length).toBeGreaterThan(0));
    const instance = mapInstances.at(-1)!;
    instance.getSource.mockReturnValue({ setData: vi.fn() });
    instance.getBounds.mockReturnValue({ contains: () => true });

    const loadHandler = mapEventHandler(instance, 'load');
    expect(loadHandler).toBeTruthy();
    act(() => loadHandler!());

    const clickHandler = mapEventHandler(instance, 'click') as
      | ((event: unknown) => void)
      | undefined;
    expect(clickHandler).toBeTruthy();
    act(() => clickHandler!({ lngLat: { lat: 0.005, lng: 0.006 } }));

    fireEvent.change(screen.getByLabelText(/new place name/i), {
      target: { value: 'Lake' },
    });
    fireEvent.change(screen.getByLabelText(/radius/i), {
      target: { value: '250' },
    });
    fireEvent.change(screen.getByLabelText(/kind/i), {
      target: { value: 'park' },
    });
    fireEvent.click(
      screen.getByRole('button', { name: /create place from map point/i }),
    );

    await waitFor(() => {
      expect(api.createPlace).toHaveBeenCalledWith({
        name: 'Lake',
        lat: 0.005,
        lon: 0.006,
        radiusM: 250,
        kind: 'park',
      });
    });
    // The assignment failure is surfaced exactly once…
    expect(await screen.findAllByText(/assignment failed/i)).toHaveLength(1);
    expect(screen.getAllByRole('alert')).toHaveLength(1);
    // …and neither the clicked centre nor the entered values are lost.
    expect(screen.getByLabelText(/new place name/i)).toHaveValue('Lake');
    expect(screen.getByLabelText(/radius/i)).toHaveValue(250);
    expect(screen.getByLabelText(/kind/i)).toHaveValue('park');
    expect(
      screen.getByRole('button', { name: /create place from map point/i }),
    ).toBeInTheDocument();

    // Retry assigns the already-created place: no duplicate is created and
    // the centre never falls back to the session start.
    fireEvent.click(
      screen.getByRole('button', { name: /create place from map point/i }),
    );
    await waitFor(() => {
      expect(api.updateSession).toHaveBeenCalledWith('act_1', { placeId: 'plc_new' });
    });
    expect(api.createPlace).toHaveBeenCalledTimes(1);
    expect(api.updateSession).toHaveBeenCalledTimes(2);

    // Success clears the form and the pending clicked point.
    await waitFor(() => {
      expect(screen.getByLabelText(/new place name/i)).toHaveValue('');
    });
    expect(screen.getByLabelText(/radius/i)).toHaveValue(150);
    expect(screen.getByLabelText(/kind/i)).toHaveValue('place');
    expect(
      screen.getByRole('button', { name: /create place from start/i }),
    ).toBeInTheDocument();
  });

  it('keeps a point clicked again while assignment is in flight when the first creation succeeds', async () => {
    enableWebGL2ForFollowTests();
    stubMapStyleFetch();
    let resolveUpdate: (() => void) | undefined;
    api.updateSession.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveUpdate = () => resolve(detail({ placeId: 'plc_new' }));
        }),
    );
    render(<SessionDetail sessionId="act_1" />);

    await screen.findByTestId('session-chart');
    await waitFor(() => expect(mapInstances.length).toBeGreaterThan(0));
    const instance = mapInstances.at(-1)!;
    instance.getSource.mockReturnValue({ setData: vi.fn() });
    instance.getBounds.mockReturnValue({ contains: () => true });

    const loadHandler = mapEventHandler(instance, 'load');
    expect(loadHandler).toBeTruthy();
    act(() => loadHandler!());

    const clickHandler = mapEventHandler(instance, 'click') as
      | ((event: unknown) => void)
      | undefined;
    expect(clickHandler).toBeTruthy();
    act(() => clickHandler!({ lngLat: { lat: 0.005, lng: 0.006 } }));

    fireEvent.change(screen.getByLabelText(/new place name/i), {
      target: { value: 'Lake' },
    });
    fireEvent.click(
      screen.getByRole('button', { name: /create place from map point/i }),
    );
    await waitFor(() => {
      expect(api.updateSession).toHaveBeenCalledWith('act_1', { placeId: 'plc_new' });
    });
    expect(resolveUpdate).toBeTruthy();

    // A newer click replaces the pending point while the create is in flight;
    // that newer point must survive the first creation's cleanup.
    act(() => clickHandler!({ lngLat: { lat: 0.009, lng: 0.01 } }));
    await act(async () => {
      resolveUpdate!();
    });

    expect(
      await screen.findByRole('button', { name: /create place from map point/i }),
    ).toBeInTheDocument();
  });
});
