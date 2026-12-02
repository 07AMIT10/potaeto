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
} from '@/lib/movement/types';
import { MovementApi } from '@/lib/movement/api';
import { useCore } from '@/components/providers/CoreProvider';
import { MovementMap } from './MovementMap';
import { nearestSampleIndex, sampleSummary } from './MovementMapCanvas';
import { SessionChart } from './SessionChart';
import { SessionDetail } from './SessionDetail';

vi.mock('@/lib/movement/api', () => ({ MovementApi: vi.fn() }));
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
  }>,
}));
vi.mock('uplot', () => ({
  default: class MockUPlot {
    opts: Record<string, any>;
    data: unknown;
    over: HTMLDivElement;
    setCursor: ReturnType<typeof vi.fn>;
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
      // same readout a finger would produce on the device.
      this.setCursor = vi.fn(({ left }: { left: number }) => {
        const xs = (data as number[][])[0] ?? [];
        const index = xs.length
          ? Math.min(xs.length - 1, Math.max(0, Math.round((left / 320) * (xs.length - 1))))
          : -1;
        opts.hooks?.setCursor?.[0]?.({ cursor: { idx: index } });
      });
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
  { tMs: 1_792_756_800_000, lat: 0, lon: 0, eleM: 10, speedMps: 3.9 },
  { tMs: 1_792_756_860_000, lat: 0.008, lon: 0.01, eleM: 13, speedMps: 4.1 },
  { tMs: 1_792_756_920_000, lat: 0.016, lon: 0.02, eleM: 18, speedMps: 4.3 },
];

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
    const line = screen.getByTestId('route-line');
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
      expect(api.createPlace).toHaveBeenCalledWith({ name: 'Lake', lat: 0, lon: 0 });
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

    expect(screen.getByTestId('chart-cursor')).toHaveTextContent('At 1:00');
    expect(screen.getByTestId('map-cursor')).toBeInTheDocument();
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
    expect(screen.getByTestId('route-line')).toBeInTheDocument();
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
});
