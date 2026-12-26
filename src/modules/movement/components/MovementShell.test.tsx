import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useCore } from '@/components/providers/CoreProvider';
import { MovementApi } from '@/modules/movement/lib/api';
import { MovementShell } from './MovementShell';

vi.mock('@/components/providers/CoreProvider', () => ({ useCore: vi.fn() }));
vi.mock('@/modules/movement/lib/api', () => ({ MovementApi: vi.fn() }));

// The views own their own data fetching; stubs make tab mounting observable.
vi.mock('./NowView', () => ({
  NowView: () => <div data-testid="now-view">Now panel</div>,
}));
vi.mock('./HistoryView', () => ({
  HistoryView: () => <div data-testid="history-view">History panel</div>,
}));
vi.mock('./PlanView', () => ({
  PlanView: ({ onRoutesChange }: { onRoutesChange?: (count: number) => void }) => (
    <div data-testid="plan-view">
      Plan panel
      <button type="button" onClick={() => onRoutesChange?.(2)}>
        report two routes
      </button>
    </div>
  ),
}));

const native = vi.hoisted(() => ({
  state: {
    armed: false,
    recording: false,
    sessionId: null,
    startedAt: null,
    points: 0,
    error: null,
  } as Record<string, unknown>,
  listeners: [] as Array<(state: unknown) => void>,
  unregister: vi.fn(),
  loadError: null as Error | null,
}));

vi.mock('@/modules/movement/native/movement', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/modules/movement/native/movement')>();
  return {
    ...actual,
    loadMovementBridge: vi.fn(async () => {
      if (native.loadError) throw native.loadError;
      return {
        getState: vi.fn(async () => native.state),
        onState: vi.fn(async (callback: (state: unknown) => void) => {
          native.listeners.push(callback);
          return { unregister: native.unregister };
        }),
      };
    }),
  };
});

const api = { listRoutes: vi.fn() };
let replace: ReturnType<typeof vi.spyOn>;

function setHash(hash: string): void {
  window.history.replaceState(null, '', `/${hash}`);
  replace?.mockClear();
}

beforeEach(() => {
  native.state = {
    armed: false,
    recording: false,
    sessionId: null,
    startedAt: null,
    points: 0,
    error: null,
  };
  native.listeners.length = 0;
  native.loadError = null;
  native.unregister.mockReset();
  api.listRoutes.mockReset().mockResolvedValue([]);

  vi.mocked(MovementApi).mockImplementation(function () {
    return api as unknown as MovementApi;
  });
  vi.mocked(useCore).mockReturnValue({
    client: {},
  } as unknown as ReturnType<typeof useCore>);

  replace = vi.spyOn(window.history, 'replaceState');
  setHash('');
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  setHash('');
  replace.mockRestore();
});

function tab(name: RegExp | string): HTMLElement {
  return screen.getByRole('tab', { name });
}

describe('MovementShell tabs', () => {
  it('defaults to History and mounts only that view', () => {
    render(<MovementShell />);

    expect(screen.getAllByRole('tab').map((entry) => entry.textContent)).toEqual([
      'Now',
      'Plan',
      'History',
    ]);
    expect(tab('History')).toHaveAttribute('aria-selected', 'true');
    expect(tab('Now')).toHaveAttribute('aria-selected', 'false');
    expect(tab('Now')).toHaveAttribute('aria-controls', 'movement-panel-now');
    expect(screen.getByRole('tabpanel')).toHaveAttribute(
      'aria-labelledby',
      'movement-tab-history',
    );
    expect(screen.getByTestId('history-view')).toBeInTheDocument();
    expect(screen.queryByTestId('now-view')).not.toBeInTheDocument();
    expect(screen.queryByTestId('plan-view')).not.toBeInTheDocument();
    expect(replace).not.toHaveBeenCalledWith(null, '', '#history');
  });

  it('switches views on click and writes a hash without a navigation', async () => {
    render(<MovementShell />);

    fireEvent.click(tab(/plan/i));
    expect(await screen.findByTestId('plan-view')).toBeInTheDocument();
    expect(screen.queryByTestId('history-view')).not.toBeInTheDocument();
    expect(replace).toHaveBeenLastCalledWith(null, '', '#plan');

    fireEvent.click(tab(/now/i));
    expect(await screen.findByTestId('now-view')).toBeInTheDocument();
    expect(screen.queryByTestId('plan-view')).not.toBeInTheDocument();
    expect(replace).toHaveBeenLastCalledWith(null, '', '#now');
  });

  it('supports ArrowLeft/ArrowRight/Home/End with a roving tabindex', async () => {
    render(<MovementShell />);
    expect(tab('History')).toHaveAttribute('tabindex', '0');
    expect(tab('Now')).toHaveAttribute('tabindex', '-1');

    fireEvent.keyDown(tab('History'), { key: 'ArrowRight' });
    expect(tab('Now')).toHaveAttribute('aria-selected', 'true');
    expect(tab('Now')).toHaveAttribute('tabindex', '0');
    expect(replace).toHaveBeenLastCalledWith(null, '', '#now');

    fireEvent.keyDown(tab('Now'), { key: 'End' });
    expect(tab('History')).toHaveAttribute('aria-selected', 'true');
    expect(replace).toHaveBeenLastCalledWith(null, '', '#history');

    fireEvent.keyDown(tab('History'), { key: 'ArrowLeft' });
    expect(tab(/^Plan/)).toHaveAttribute('aria-selected', 'true');
    expect(await screen.findByTestId('plan-view')).toBeInTheDocument();

    fireEvent.keyDown(tab(/^Plan/), { key: 'Home' });
    expect(tab('Now')).toHaveAttribute('aria-selected', 'true');
    expect(replace).toHaveBeenLastCalledWith(null, '', '#now');
  });

  it('opens a valid hash in a deep link and falls back on an invalid one', async () => {
    setHash('#now');
    render(<MovementShell />);
    expect(await screen.findByTestId('now-view')).toBeInTheDocument();
    expect(tab('Now')).toHaveAttribute('aria-selected', 'true');

    cleanup();

    setHash('#plan');
    render(<MovementShell />);
    expect(await screen.findByTestId('plan-view')).toBeInTheDocument();

    cleanup();

    setHash('#nonsense');
    render(<MovementShell />);
    expect(await screen.findByTestId('history-view')).toBeInTheDocument();
    expect(tab('History')).toHaveAttribute('aria-selected', 'true');
  });

  it('follows hashchange events after mount', async () => {
    render(<MovementShell />);
    setHash('#plan');
    fireEvent(window, new HashChangeEvent('hashchange'));

    expect(await screen.findByTestId('plan-view')).toBeInTheDocument();
    expect(tab(/^Plan/)).toHaveAttribute('aria-selected', 'true');
  });
});

describe('MovementShell badges', () => {
  it('shows the saved-route count on Plan and keeps it fresh from the view', async () => {
    api.listRoutes.mockResolvedValue([{}, {}, {}]);
    render(<MovementShell />);

    await waitFor(() => expect(tab(/plan/i)).toHaveTextContent('3'));
    expect(api.listRoutes).toHaveBeenCalledTimes(1);

    fireEvent.click(tab(/plan/i));
    fireEvent.click(await screen.findByRole('button', { name: 'report two routes' }));
    expect(tab(/plan/i)).toHaveTextContent('2');
  });

  it('shows no Plan badge when the route count cannot load', async () => {
    api.listRoutes.mockRejectedValue(new Error('core down'));
    render(<MovementShell />);

    expect(await screen.findByTestId('history-view')).toBeInTheDocument();
    expect(tab(/plan/i)).toHaveTextContent('Plan');
    expect(tab(/plan/i)).not.toHaveTextContent(/\d/);
  });

  it('shows a live dot while recording and clears it when recording stops', async () => {
    render(<MovementShell />);
    await waitFor(() => expect(native.listeners).toHaveLength(1));

    act(() => {
      native.listeners[0]({ ...native.state, recording: true, sessionId: 'act_1' });
    });
    const nowTab = tab(/now/i);
    await waitFor(() => expect(within(nowTab).getByText('recording')).toBeInTheDocument());
    expect(nowTab.querySelector('.bg-amber-400')).not.toBeNull();

    act(() => {
      native.listeners[0]({ ...native.state, recording: false, sessionId: null });
    });
    await waitFor(() =>
      expect(within(tab(/now/i)).queryByText('recording')).not.toBeInTheDocument(),
    );
  });

  it('uses the initial native state when it is already recording', async () => {
    native.state = { ...native.state, recording: true, sessionId: 'act_1' };
    render(<MovementShell />);

    await waitFor(() => expect(tab(/now/i)).toHaveTextContent('recording'));
  });

  it('swallows an unavailable bridge and unregisters its listener on unmount', async () => {
    const view = render(<MovementShell />);
    await waitFor(() => expect(native.listeners).toHaveLength(1));
    view.unmount();
    expect(native.unregister).toHaveBeenCalledTimes(1);

    cleanup();
    native.loadError = new Error('unavailable');
    render(<MovementShell />);
    expect(await screen.findByTestId('history-view')).toBeInTheDocument();
    expect(tab(/now/i)).not.toHaveTextContent('recording');
  });
});
