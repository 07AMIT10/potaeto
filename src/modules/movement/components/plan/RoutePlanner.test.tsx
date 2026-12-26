import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { CoreError } from '@/lib/core/client';
import type { MovementApi } from '@/modules/movement/lib/api';
import type {
  CreateRouteInput,
  PlannedRoute,
  RoutePlanInput,
  RoutePlanResult,
} from '@/modules/movement/lib/types';
import type { PlannerMapCanvasProps } from './PlannerMapCanvas';
import { RoutePlanner } from './RoutePlanner';

vi.mock('./PlannerMapCanvas', () => ({
  PlannerMapCanvas: (props: PlannerMapCanvasProps) => (
    <div data-testid="planner-map">
      <button type="button" onClick={() => props.onMapClick(0, 0)}>Add start</button>
      <button type="button" onClick={() => props.onMapClick(0, 0.001)}>Add destination</button>
      <button type="button" onClick={() => props.onMapClick(0, 0.002)}>Add via</button>
      <button type="button" onClick={() => props.onMarkerMove(0, 0.0005, 0.0005)}>
        Move start
      </button>
      {props.waypoints.map((_waypoint, index) => (
        <button
          key={index}
          type="button"
          onClick={() => props.onMarkerSelect(index)}
        >
          Select waypoint {index + 1}
        </button>
      ))}
      <span data-testid="waypoint-count">{props.waypoints.length}</span>
      <span data-testid="selected-index">{props.selectedIndex ?? 'none'}</span>
    </div>
  ),
}));

const geometry: RoutePlanResult['geometry'] = {
  type: 'LineString',
  coordinates: [[0, 0], [0.001, 0]],
};
const planResult: RoutePlanResult = {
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
    location: [0.001, 0],
  }],
  waypoints: [[0, 0], [0.001, 0]],
  provider: 'osrm',
};

const savedRoute: PlannedRoute = {
  id: 'route_1',
  userId: 'u1',
  name: 'Park loop',
  profile: 'foot',
  waypoints: [{ lat: 0, lon: 0 }, { lat: 0, lon: 0.001 }],
  geometry,
  steps: planResult.steps,
  distanceM: 125.4,
  durationS: 93,
  createdAt: '2026-11-29T09:00:00+00:00',
  updatedAt: '2026-11-29T09:00:00+00:00',
};

const api = {
  planRoute: vi.fn(),
  createRoute: vi.fn(),
  renameRoute: vi.fn(),
  deleteRoute: vi.fn(),
};

function renderPlanner(overrides: Partial<Parameters<typeof RoutePlanner>[0]> = {}) {
  const props: Parameters<typeof RoutePlanner>[0] = {
    api: api as unknown as MovementApi,
    routes: [],
    mapStyleUrl: '',
    onSaved: vi.fn(),
    onRenamed: vi.fn(),
    onDeleted: vi.fn(),
    onGuide: vi.fn(),
    ...overrides,
  };
  return { ...render(<RoutePlanner {...props} />), props };
}

async function advancePlan(ms = 400) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date('2026-11-29T12:00:00Z'));
  Object.values(api).forEach((mock) => mock.mockReset());
  api.planRoute.mockResolvedValue(planResult);
  api.createRoute.mockResolvedValue(savedRoute);
  api.renameRoute.mockImplementation(async (_id: string, name: string) => ({
    ...savedRoute, name,
  }));
  api.deleteRoute.mockResolvedValue(undefined);
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.clearAllMocks();
});

describe('RoutePlanner', () => {
  it('adds, selects, drags, undoes, and clears up to 25 waypoints', () => {
    renderPlanner();
    const name = screen.getByLabelText('Route name');
    expect(name).toHaveValue('Walk · 29 Nov');
    expect(name).toHaveAttribute('maxlength', '80');
    expect(screen.getByRole('button', { name: 'Save route' })).toBeDisabled();
    expect(screen.getByText(/add at least two different points/i)).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Add start' }));
    fireEvent.click(screen.getByRole('button', { name: 'Select waypoint 1' }));
    expect(screen.getByTestId('selected-index')).toHaveTextContent('0');
    expect(screen.getByText(/waypoint 1 selected/i)).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Move start' }));
    expect(screen.getByTestId('waypoint-count')).toHaveTextContent('1');
    fireEvent.click(screen.getByRole('button', { name: 'Undo' }));
    expect(screen.getByTestId('waypoint-count')).toHaveTextContent('0');
    expect(screen.getByRole('button', { name: 'Undo' })).toBeDisabled();

    fireEvent.click(screen.getByRole('button', { name: 'Add start' }));
    for (let index = 0; index < 25; index += 1) {
      fireEvent.click(screen.getByRole('button', { name: 'Add destination' }));
    }
    expect(screen.getByTestId('waypoint-count')).toHaveTextContent('25');
    expect(screen.getByText(/25-point limit/i)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Clear' }));
    expect(screen.getByTestId('waypoint-count')).toHaveTextContent('0');
    expect(screen.getByRole('button', { name: 'Clear' })).toBeDisabled();
  });

  it('debounces planning, collapses duplicate points, and aborts an in-flight plan', async () => {
    let firstSignal: AbortSignal | undefined;
    let resolveSecond: ((value: RoutePlanResult) => void) | undefined;
    api.planRoute
      .mockImplementationOnce((_input: RoutePlanInput, signal?: AbortSignal) => {
        firstSignal = signal;
        return new Promise<RoutePlanResult>((_resolve, reject) => {
          signal?.addEventListener('abort', () => {
            reject(new DOMException('Aborted', 'AbortError'));
          });
        });
      })
      .mockImplementationOnce(() => new Promise<RoutePlanResult>((resolve) => {
        resolveSecond = resolve;
      }));

    renderPlanner();
    fireEvent.click(screen.getByRole('button', { name: 'Add start' }));
    fireEvent.click(screen.getByRole('button', { name: 'Add start' }));
    fireEvent.click(screen.getByRole('button', { name: 'Add destination' }));
    expect(screen.getByText('Planning…')).toBeInTheDocument();
    await advancePlan(399);
    expect(api.planRoute).not.toHaveBeenCalled();
    await advancePlan(1);
    expect(api.planRoute).toHaveBeenCalledTimes(1);
    expect(api.planRoute.mock.calls[0][0]).toEqual({
      profile: 'foot',
      waypoints: [{ lat: 0, lon: 0 }, { lat: 0, lon: 0.001 }],
    });

    fireEvent.click(screen.getByRole('button', { name: 'Move start' }));
    expect(firstSignal?.aborted).toBe(true);
    await advancePlan();
    expect(api.planRoute).toHaveBeenCalledTimes(2);
    await act(async () => resolveSecond?.(planResult));

    expect(screen.getByText('Snapped')).toBeInTheDocument();
    expect(screen.getByText('125 m')).toBeInTheDocument();
    expect(screen.getByText('1:33')).toBeInTheDocument();
    expect(screen.queryByText('Planning…')).not.toBeInTheDocument();
  });

  it('shows an honest direct-line fallback and still saves it when routing fails', async () => {
    api.planRoute.mockRejectedValue(
      new CoreError('routing service unavailable', 502),
    );
    const { props } = renderPlanner();
    fireEvent.click(screen.getByRole('button', { name: 'Add start' }));
    fireEvent.click(screen.getByRole('button', { name: 'Add destination' }));
    await advancePlan();

    expect(screen.getByText('Direct line (router unavailable)')).toBeInTheDocument();
    expect(screen.getByText('111 m')).toBeInTheDocument();
    expect(screen.getByText('1:22')).toBeInTheDocument();
    const save = screen.getByRole('button', { name: 'Save route' });
    expect(save).toBeEnabled();
    await act(async () => { fireEvent.click(save); });

    const input = api.createRoute.mock.calls[0][0] as CreateRouteInput;
    expect(input.name).toBe('Walk · 29 Nov');
    expect(input.geometry.coordinates).toEqual([[0, 0], [0.001, 0]]);
    expect(input.steps).toEqual([]);
    expect(input.distanceM).toBeCloseTo(111.1949, 3);
    expect(props.onSaved).toHaveBeenCalledWith(savedRoute);
    expect(screen.getByText('Route saved.')).toBeInTheDocument();
  });

  it('requires a nonblank name before saving a completed plan', async () => {
    renderPlanner();
    fireEvent.click(screen.getByRole('button', { name: 'Add start' }));
    fireEvent.click(screen.getByRole('button', { name: 'Add destination' }));
    await advancePlan();
    const name = screen.getByLabelText('Route name');
    fireEvent.change(name, { target: { value: '   ' } });
    expect(screen.getByRole('button', { name: 'Save route' })).toBeDisabled();
    fireEvent.change(name, { target: { value: 'Evening loop' } });
    expect(screen.getByRole('button', { name: 'Save route' })).toBeEnabled();
  });

  it('lists saved routes and opens guidance from Walk this', () => {
    const { props } = renderPlanner({ routes: [savedRoute] });
    expect(screen.getByRole('heading', { name: 'Saved routes' })).toBeInTheDocument();
    expect(screen.getByText('Park loop')).toBeInTheDocument();
    expect(screen.getByText(/125 m · 1:33/)).toBeInTheDocument();
    expect(document.querySelector('svg[aria-hidden="true"]')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /walk this/i }));
    expect(props.onGuide).toHaveBeenCalledWith(savedRoute);
  });

  it('renames inline and confirms before deleting a saved route', async () => {
    const { props } = renderPlanner({ routes: [savedRoute] });
    fireEvent.click(screen.getByRole('button', { name: 'Rename Park loop' }));
    const rename = screen.getByLabelText('New name for Park loop');
    fireEvent.change(rename, { target: { value: 'Evening loop' } });
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Save name' }));
    });
    expect(api.renameRoute).toHaveBeenCalledWith('route_1', 'Evening loop');
    expect(props.onRenamed).toHaveBeenCalledWith({
      ...savedRoute, name: 'Evening loop',
    });

    fireEvent.click(screen.getByRole('button', { name: 'Delete Park loop' }));
    expect(screen.getByRole('alertdialog')).toBeInTheDocument();
    expect(api.deleteRoute).not.toHaveBeenCalled();
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Delete route' }));
    });
    expect(api.deleteRoute).toHaveBeenCalledWith('route_1');
    expect(props.onDeleted).toHaveBeenCalledWith('route_1');
    expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument();
  });

  it('shows an empty saved-route state', () => {
    renderPlanner();
    expect(screen.getByText('No saved routes yet.')).toBeInTheDocument();
  });
});
