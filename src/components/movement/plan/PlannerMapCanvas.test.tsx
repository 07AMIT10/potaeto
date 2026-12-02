import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { PlannerMapCanvas } from './PlannerMapCanvas';

type MockMap = {
  handlers: Record<string, (event?: unknown) => void>;
  sources: Map<string, unknown>;
  project: ReturnType<typeof vi.fn>;
  unproject: ReturnType<typeof vi.fn>;
  fitBounds: ReturnType<typeof vi.fn>;
  easeTo: ReturnType<typeof vi.fn>;
  remove: ReturnType<typeof vi.fn>;
};

const mapMocks = vi.hoisted(() => ({
  maps: [] as MockMap[],
  setWorkerUrl: vi.fn(),
  addProtocol: vi.fn(),
}));

vi.mock('maplibre-gl', () => ({
  Map: vi.fn(function () {
    const sources = new Map<string, unknown>();
    const instance: MockMap = {
      handlers: {},
      sources,
      project: vi.fn(() => ({ x: 40, y: 50 })),
      unproject: vi.fn(() => ({ lng: 21, lat: 11 })),
      fitBounds: vi.fn(),
      easeTo: vi.fn(),
      remove: vi.fn(),
    };
    const mutable = instance as unknown as Record<string, unknown>;
    mutable.on = vi.fn((event: string, callback: (value?: unknown) => void) => {
      instance.handlers[event] = callback;
    });
    mutable.addSource = vi.fn((id: string, data: unknown) => {
      sources.set(id, data);
    });
    mutable.getSource = vi.fn((id: string) => ({
      setData: vi.fn((data: unknown) => sources.set(id, data)),
    }));
    mutable.addLayer = vi.fn();
    mutable.getZoom = vi.fn(() => 12);
    mapMocks.maps.push(instance);
    return instance;
  }),
  setWorkerUrl: mapMocks.setWorkerUrl,
  addProtocol: mapMocks.addProtocol,
}));

vi.mock('pmtiles', () => ({
  Protocol: vi.fn(function () {
    return { tile: vi.fn() };
  }),
}));

const styleResponse = () => new Response(JSON.stringify({
  version: 8,
  sources: { base: { type: 'vector', url: 'pmtiles:///map/region.pmtiles' } },
  layers: [{ id: 'background', type: 'background' }],
}), { status: 200, headers: { 'Content-Type': 'application/json' } });

beforeEach(() => {
  mapMocks.maps.length = 0;
  mapMocks.setWorkerUrl.mockReset();
  mapMocks.addProtocol.mockReset();
  vi.stubGlobal('WebGL2RenderingContext', class WebGL2RenderingContext {});
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue({} as never);
  Object.defineProperty(HTMLElement.prototype, 'setPointerCapture', {
    configurable: true,
    value: vi.fn(),
  });
  Object.defineProperty(HTMLElement.prototype, 'hasPointerCapture', {
    configurable: true,
    value: vi.fn(() => true),
  });
  Object.defineProperty(HTMLElement.prototype, 'releasePointerCapture', {
    configurable: true,
    value: vi.fn(),
  });
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  Reflect.deleteProperty(HTMLElement.prototype, 'setPointerCapture');
  Reflect.deleteProperty(HTMLElement.prototype, 'hasPointerCapture');
  Reflect.deleteProperty(HTMLElement.prototype, 'releasePointerCapture');
});

describe('PlannerMapCanvas', () => {
  it('loads the core style, fits the route, adds map clicks, and drags DOM markers', async () => {
    const fetchMock = vi.fn().mockResolvedValue(styleResponse());
    vi.stubGlobal('fetch', fetchMock);
    const onMapClick = vi.fn();
    const onMarkerMove = vi.fn();
    const onMarkerSelect = vi.fn();

    render(
      <PlannerMapCanvas
        styleUrl="/map/style.json"
        coreBaseUrl="http://192.0.2.10:8010"
        waypoints={[{ lat: 10, lon: 20 }, { lat: 10.001, lon: 20.001 }]}
        geometry={[[20, 10], [20.001, 10.001]]}
        selectedIndex={0}
        onMapClick={onMapClick}
        onMarkerMove={onMarkerMove}
        onMarkerSelect={onMarkerSelect}
      />,
    );

    await waitFor(() => expect(mapMocks.maps).toHaveLength(1));
    const map = mapMocks.maps[0];
    act(() => map.handlers.load?.());

    expect(fetchMock.mock.calls[0][0]).toBe(
      'http://192.0.2.10:8010/map/style.json',
    );
    expect(mapMocks.setWorkerUrl).toHaveBeenCalledWith(
      '/maplibre/maplibre-gl-worker.js',
    );
    expect(mapMocks.addProtocol).toHaveBeenCalledWith('pmtiles', expect.anything());
    expect(map.sources.get('planner-route')).toEqual({
      type: 'FeatureCollection',
      features: [{
        type: 'Feature',
        properties: {},
        geometry: { type: 'LineString', coordinates: [[20, 10], [20.001, 10.001]] },
      }],
    });
    expect(map.fitBounds).toHaveBeenCalledWith(
      [[20, 10], [20.001, 10.001]],
      expect.objectContaining({ duration: 0 }),
    );

    act(() => map.handlers.click?.({ lngLat: { lng: 20.002, lat: 10.002 } }));
    expect(onMapClick).toHaveBeenCalledWith(10.002, 20.002);

    const marker = screen.getByRole('button', { name: /start waypoint/i });
    fireEvent.pointerDown(marker, {
      button: 0, pointerId: 1, clientX: 40, clientY: 50,
    });
    expect(onMarkerSelect).toHaveBeenCalledWith(0);
    fireEvent.pointerMove(marker, { pointerId: 1, clientX: 140, clientY: 150 });
    expect(map.unproject).toHaveBeenCalledWith([140, 150]);
    expect(onMarkerMove).toHaveBeenCalledWith(0, 11, 21);
    fireEvent.pointerUp(marker, { pointerId: 1 });

    fireEvent.keyDown(marker, { key: 'ArrowRight' });
    expect(onMarkerMove).toHaveBeenLastCalledWith(0, 11, 21);
  });

  it('keeps tap-to-add available on the plain grid when no style is configured', () => {
    const onMapClick = vi.fn();
    render(
      <PlannerMapCanvas
        styleUrl=""
        waypoints={[]}
        geometry={[]}
        selectedIndex={null}
        onMapClick={onMapClick}
        onMarkerMove={vi.fn()}
        onMarkerSelect={vi.fn()}
      />,
    );

    expect(screen.getByTestId('planner-map-fallback')).toBeInTheDocument();
    expect(screen.getByText('Basemap unavailable')).toBeInTheDocument();
    const grid = screen.getByRole('button', { name: /route grid/i });
    vi.spyOn(grid, 'getBoundingClientRect').mockReturnValue({
      left: 0, top: 0, right: 300, bottom: 200, width: 300, height: 200,
      x: 0, y: 0, toJSON: () => ({}),
    });
    fireEvent.click(grid, { clientX: 150, clientY: 100 });

    expect(onMapClick).toHaveBeenCalledTimes(1);
    expect(onMapClick.mock.calls[0][0]).toBeCloseTo(0, 8);
    expect(onMapClick.mock.calls[0][1]).toBeCloseTo(0, 8);
  });

  it('falls back when a configured style cannot create a WebGL2 map', async () => {
    Reflect.deleteProperty(globalThis, 'WebGL2RenderingContext');
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(styleResponse()));
    const onMapClick = vi.fn();
    render(
      <PlannerMapCanvas
        styleUrl="/map/style.json"
        waypoints={[{ lat: 10, lon: 20 }, { lat: 10.001, lon: 20.001 }]}
        geometry={[[20, 10], [20.001, 10.001]]}
        selectedIndex={null}
        onMapClick={onMapClick}
        onMarkerMove={vi.fn()}
        onMarkerSelect={vi.fn()}
      />,
    );

    expect(await screen.findByText('Basemap unavailable')).toBeInTheDocument();
    expect(screen.getByTestId('planner-map-fallback')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /route grid/i }), {
      clientX: 150,
      clientY: 100,
    });
    expect(onMapClick).toHaveBeenCalledTimes(1);
  });
});
