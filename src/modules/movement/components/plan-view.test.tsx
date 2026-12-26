import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useCore } from '@/components/providers/CoreProvider';
import { CoreError } from '@/lib/core/client';
import { MovementApi } from '@/modules/movement/lib/api';
import type {
  PlannedRoute,
  RoutePlanResult,
} from '@/modules/movement/lib/types';
import { PlanView } from './PlanView';
import type { PlannerMapCanvasProps } from './plan/PlannerMapCanvas';
import type { RouteGuideProps } from './plan/RouteGuide';

vi.mock('@/modules/movement/lib/api', () => ({ MovementApi: vi.fn() }));
vi.mock('@/components/providers/CoreProvider', () => ({ useCore: vi.fn() }));
vi.mock('./plan/PlannerMapCanvas', () => ({
  PlannerMapCanvas: (props: PlannerMapCanvasProps) => (
    <div
      data-testid="plan-map"
      data-style-url={props.styleUrl}
      data-center={JSON.stringify(props.initialCenter ?? null)}
    >
      <button type="button" onClick={() => props.onMapClick(0, 0)}>Add start</button>
      <button type="button" onClick={() => props.onMapClick(0, 0.001)}>Add destination</button>
    </div>
  ),
}));
vi.mock('./plan/RouteGuide', () => ({
  RouteGuide: (props: RouteGuideProps) => (
    <section aria-label="Guidance">
      <h1>{props.route.name}</h1>
      <span data-testid="guide-saved">{String(props.saved)}</span>
      <button type="button" onClick={props.onExit}>Exit guidance</button>
    </section>
  ),
}));

const geometry: RoutePlanResult['geometry'] = {
  type: 'LineString',
  coordinates: [[0, 0], [0.001, 0]],
};
const route: PlannedRoute = {
  id: 'route_1',
  userId: 'u1',
  name: 'Park loop',
  profile: 'foot',
  waypoints: [{ lat: 0, lon: 0 }, { lat: 0, lon: 0.001 }],
  geometry,
  steps: [],
  distanceM: 125.4,
  durationS: 93,
  createdAt: '2026-11-29T09:00:00+00:00',
  updatedAt: '2026-11-29T09:00:00+00:00',
};
const planResult: RoutePlanResult = {
  geometry,
  distanceM: 125.4,
  durationS: 93,
  steps: [],
  waypoints: [[0, 0], [0.001, 0]],
  provider: 'osrm',
};

const api = {
  listRoutes: vi.fn(),
  getRoute: vi.fn(),
  planRoute: vi.fn(),
  createRoute: vi.fn(),
  renameRoute: vi.fn(),
  deleteRoute: vi.fn(),
  samples: vi.fn(),
  listSessions: vi.fn(),
  routeGeoJson: vi.fn(),
};

beforeEach(() => {
  Object.values(api).forEach((mock) => mock.mockReset());
  api.listRoutes.mockResolvedValue([route]);
  api.getRoute.mockResolvedValue(route);
  api.planRoute.mockResolvedValue(planResult);
  api.createRoute.mockResolvedValue({ ...route, id: 'route_2', name: 'New loop' });
  api.renameRoute.mockImplementation(async (_id: string, name: string) => ({
    ...route, name,
  }));
  api.deleteRoute.mockResolvedValue(undefined);
  api.samples.mockResolvedValue({ samples: [], stride: 1 });
  api.listSessions.mockResolvedValue([]);
  api.routeGeoJson.mockResolvedValue({ type: 'FeatureCollection', features: [] });
  vi.mocked(MovementApi).mockImplementation(function () {
    return api as unknown as MovementApi;
  });
  vi.mocked(useCore).mockReturnValue({
    client: {},
    serverUrl: 'http://192.0.2.10:8010',
  } as unknown as ReturnType<typeof useCore>);
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.clearAllMocks();
});

describe('PlanView', () => {
  it('shows a loading state until saved routes arrive', async () => {
    let resolve: ((routes: PlannedRoute[]) => void) | undefined;
    api.listRoutes.mockReturnValue(new Promise<PlannedRoute[]>((done) => {
      resolve = done;
    }));
    render(<PlanView mapStyleUrl="" />);

    expect(screen.getByTestId('plan-loading')).toBeInTheDocument();
    expect(screen.getByRole('heading', { level: 1, name: 'Plan' })).toBeInTheDocument();
    await act(async () => resolve?.([route]));
    expect(await screen.findByText('Park loop')).toBeInTheDocument();
    expect(screen.getByTestId('plan-map')).toHaveAttribute('data-style-url', '');
  });

  it('shows saved-route errors and retries the load', async () => {
    api.listRoutes.mockRejectedValueOnce(new CoreError('core down', 503));
    render(<PlanView mapStyleUrl="" />);

    expect(await screen.findByRole('alert')).toHaveTextContent('core down');
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(await screen.findByText('Park loop')).toBeInTheDocument();
    expect(api.listRoutes).toHaveBeenCalledTimes(2);
  });

  it('renders the planner empty state when there are no saved routes', async () => {
    api.listRoutes.mockResolvedValue([]);
    render(<PlanView mapStyleUrl="" />);

    expect(await screen.findByText('No saved routes yet.')).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'Build a route' })).toBeInTheDocument();
  });

  it('opens in-memory guidance and returns to the planner on exit', async () => {
    render(<PlanView mapStyleUrl="" />);
    fireEvent.click(await screen.findByRole('button', { name: /walk this/i }));

    expect(screen.getByRole('heading', { level: 1, name: 'Park loop' })).toBeInTheDocument();
    expect(screen.getByTestId('guide-saved')).toHaveTextContent('true');
    expect(screen.queryByRole('heading', { name: 'Build a route' })).not.toBeInTheDocument();
    expect(api.getRoute).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: 'Exit guidance' }));
    expect(await screen.findByRole('heading', { name: 'Build a route' })).toBeInTheDocument();
    expect(screen.getByText('Park loop')).toBeInTheDocument();
  });

  it('adds a newly saved route to the list', async () => {
    api.listRoutes.mockResolvedValue([]);
    render(<PlanView mapStyleUrl="" />);
    await screen.findByText('No saved routes yet.');
    fireEvent.click(screen.getByRole('button', { name: 'Add start' }));
    fireEvent.click(screen.getByRole('button', { name: 'Add destination' }));

    const save = screen.getByRole('button', { name: 'Save route' });
    await waitFor(() => expect(save).toBeEnabled());
    fireEvent.click(save);
    expect(await screen.findByText('New loop')).toBeInTheDocument();
    expect(api.createRoute).toHaveBeenCalledTimes(1);
  });

  it('reports route-count changes for the shell badge', async () => {
    const onRoutesChange = vi.fn();
    render(<PlanView mapStyleUrl="" onRoutesChange={onRoutesChange} />);

    await screen.findByText('Park loop');
    expect(onRoutesChange).toHaveBeenCalledWith(1);

    fireEvent.click(screen.getByRole('button', { name: 'Add start' }));
    fireEvent.click(screen.getByRole('button', { name: 'Add destination' }));
    const save = screen.getByRole('button', { name: 'Save route' });
    await waitFor(() => expect(save).toBeEnabled());
    fireEvent.click(save);

    expect(await screen.findByText('New loop')).toBeInTheDocument();
    expect(onRoutesChange).toHaveBeenCalledWith(2);
  });

  it('reflects inline rename and confirmed deletion in saved-route state', async () => {
    render(<PlanView mapStyleUrl="" />);
    fireEvent.click(await screen.findByRole('button', { name: 'Rename Park loop' }));
    fireEvent.change(screen.getByLabelText('New name for Park loop'), {
      target: { value: 'Evening loop' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Save name' }));
    expect(await screen.findByText('Evening loop')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Delete Evening loop' }));
    fireEvent.click(screen.getByRole('button', { name: 'Delete route' }));
    expect(await screen.findByText('No saved routes yet.')).toBeInTheDocument();
    expect(api.deleteRoute).toHaveBeenCalledWith('route_1');
  });
});
