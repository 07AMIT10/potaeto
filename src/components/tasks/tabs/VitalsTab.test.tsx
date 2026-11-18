import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { VitalsTab } from './VitalsTab';
import type { MonitorStatus, TelemetryData } from '@/lib/core/types';

const telemetry: TelemetryData = {
  connected: true,
  temperature: 22.5,
  humidity: 45,
  pressure: 1013,
  light: 100,
  accelerometer: [0, 0, 9.8],
};

function monitor(overrides: Partial<MonitorStatus> = {}): MonitorStatus {
  return {
    status: 'healthy',
    cpu_pct: 12.5,
    memory_rss_mb: 256,
    temperature_c: 44.2,
    load_1m: 0.2,
    active_tasks: [],
    scheduled_timers: [],
    pending_approvals: [],
    ...overrides,
  };
}

function renderTab(overrides: Partial<React.ComponentProps<typeof VitalsTab>> = {}) {
  const props: React.ComponentProps<typeof VitalsTab> = {
    monitorStatus: monitor(),
    tasks: [],
    tasksLoading: false,
    tasksError: null,
    telemetry,
    loading: false,
    error: null,
    approvalsResolving: {},
    onRefresh: vi.fn(),
    onResolveApproval: vi.fn(),
    ...overrides,
  };
  render(<VitalsTab {...props} />);
  return props;
}

afterEach(cleanup);

describe('VitalsTab truthfulness', () => {
  it('derives the core temperature status from the reading', () => {
    const { rerender } = render(
      <VitalsTab
        monitorStatus={monitor({ temperature_c: null })}
        tasks={[]}
        tasksLoading={false}
        tasksError={null}
        telemetry={telemetry}
        loading={false}
        error={null}
        approvalsResolving={{}}
        onRefresh={vi.fn()}
        onResolveApproval={vi.fn()}
      />
    );
    expect(screen.getByTestId('temp-stat')).toHaveTextContent('—');
    expect(screen.getByTestId('temp-status')).toHaveTextContent('Unavailable');

    rerender(
      <VitalsTab
        monitorStatus={monitor({ temperature_c: 90 })}
        tasks={[]}
        tasksLoading={false}
        tasksError={null}
        telemetry={telemetry}
        loading={false}
        error={null}
        approvalsResolving={{}}
        onRefresh={vi.fn()}
        onResolveApproval={vi.fn()}
      />
    );
    expect(screen.getByTestId('temp-status')).toHaveTextContent('Critical');
    expect(screen.getByTestId('temp-status')).not.toHaveTextContent('Normal');

    rerender(
      <VitalsTab
        monitorStatus={monitor({ temperature_c: 78 })}
        tasks={[]}
        tasksLoading={false}
        tasksError={null}
        telemetry={telemetry}
        loading={false}
        error={null}
        approvalsResolving={{}}
        onRefresh={vi.fn()}
        onResolveApproval={vi.fn()}
      />
    );
    expect(screen.getByTestId('temp-status')).toHaveTextContent('Warm');

    rerender(
      <VitalsTab
        monitorStatus={monitor({ temperature_c: 44.2 })}
        tasks={[]}
        tasksLoading={false}
        tasksError={null}
        telemetry={telemetry}
        loading={false}
        error={null}
        approvalsResolving={{}}
        onRefresh={vi.fn()}
        onResolveApproval={vi.fn()}
      />
    );
    expect(screen.getByTestId('temp-status')).toHaveTextContent('Normal');
  });

  it('renders scheduled timers as Active or Disabled from their enabled flag', () => {
    renderTab({
      monitorStatus: monitor({
        scheduled_timers: [
          { id: 'timer_on', name: 'Morning digest', schedule: '0 8 * * *', enabled: true },
          { id: 'timer_off', name: 'Paused sweep', schedule: '0 9 * * *', enabled: false },
        ],
      }),
    });

    expect(screen.getByTestId('timer-state-timer_on')).toHaveTextContent('Active');
    expect(screen.getByTestId('timer-state-timer_off')).toHaveTextContent('Disabled');
  });

  it('suppresses the empty task copy when the task list failed', () => {
    renderTab({ tasks: [], tasksError: 'tasks offline' });

    expect(screen.getByTestId('tasks-error')).toHaveTextContent(/tasks offline/i);
    expect(screen.queryByText(/No active background tasks/i)).toBeNull();
  });
});
