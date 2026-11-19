import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { VitalsTab } from './VitalsTab';
import type { MonitorStatus, TaskSummary, TelemetryData } from '@/lib/core/types';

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
    onOpenTask: vi.fn(),
    ...overrides,
  };
  render(<VitalsTab {...props} />);
  return props;
}

function task(overrides: Partial<TaskSummary> & Pick<TaskSummary, 'id' | 'status'>): TaskSummary {
  return {
    title: `Task ${overrides.id}`,
    ...overrides,
  };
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
        onOpenTask={vi.fn()}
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
        onOpenTask={vi.fn()}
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
        onOpenTask={vi.fn()}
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
        onOpenTask={vi.fn()}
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
    expect(screen.queryByText(/No tasks running/i)).toBeNull();
  });
});

const mixedTasks: TaskSummary[] = [
  task({ id: 't_needs', status: 'paused_approval', goal: 'Approve the deploy' }),
  task({ id: 't_running', status: 'running', goal: 'Check system health', progress: 40 }),
  task({ id: 't_queued', status: 'queued', goal: 'Write the ops report' }),
  task({ id: 't_done', status: 'completed', goal: 'Summarize yesterday' }),
  task({ id: 't_failed', status: 'failed', goal: 'Fetch broken endpoint', error: 'timeout' }),
  task({ id: 't_cancelled', status: 'cancelled', goal: 'Cancelled task' }),
];

describe('VitalsTab task history segments', () => {
  it('filters the one task list into Needs you, Running, and Done', () => {
    renderTab({ tasks: mixedTasks });

    // Running is the default segment and includes queued work.
    expect(screen.getByTestId('task-row-t_running')).toBeInTheDocument();
    expect(screen.getByTestId('task-row-t_queued')).toBeInTheDocument();
    expect(screen.queryByTestId('task-row-t_needs')).toBeNull();
    expect(screen.queryByTestId('task-row-t_done')).toBeNull();

    expect(screen.getByTestId('task-segment-count-needs')).toHaveTextContent('1');
    expect(screen.getByTestId('task-segment-count-running')).toHaveTextContent('2');
    expect(screen.getByTestId('task-segment-count-done')).toHaveTextContent('3');

    fireEvent.click(screen.getByTestId('task-segment-needs'));
    expect(screen.getByTestId('task-row-t_needs')).toBeInTheDocument();
    expect(screen.queryByTestId('task-row-t_running')).toBeNull();

    fireEvent.click(screen.getByTestId('task-segment-done'));
    expect(screen.getByTestId('task-row-t_done')).toBeInTheDocument();
    expect(screen.getByTestId('task-row-t_failed')).toBeInTheDocument();
    expect(screen.getByTestId('task-row-t_cancelled')).toBeInTheDocument();
    expect(screen.queryByTestId('task-row-t_queued')).toBeNull();

    expect(screen.getByTestId('task-segment-needs')).toHaveAttribute('aria-pressed', 'false');
    expect(screen.getByTestId('task-segment-done')).toHaveAttribute('aria-pressed', 'true');
  });

  it('uses truthful status labels and never pulses a finished or failed row', () => {
    renderTab({ tasks: mixedTasks });

    expect(screen.getByTestId('task-status-t_running')).toHaveTextContent('Running');
    expect(screen.getByTestId('task-status-t_queued')).toHaveTextContent('Queued');
    expect(screen.getByTestId('task-status-dot-t_running')).toHaveClass('animate-pulse');

    fireEvent.click(screen.getByTestId('task-segment-done'));
    expect(screen.getByTestId('task-status-t_done')).toHaveTextContent('Completed');
    expect(screen.getByTestId('task-status-t_failed')).toHaveTextContent('Failed');
    expect(screen.getByTestId('task-status-t_cancelled')).toHaveTextContent('Cancelled');
    for (const id of ['t_done', 't_failed', 't_cancelled']) {
      expect(screen.getByTestId(`task-status-dot-${id}`)).not.toHaveClass('animate-pulse');
    }
    expect(screen.queryByText(/^Live$/)).toBeNull();

    fireEvent.click(screen.getByTestId('task-segment-needs'));
    expect(screen.getByTestId('task-status-t_needs')).toHaveTextContent('Needs approval');
  });

  it('shows the goal, profile, age, and artifact count on a row', () => {
    const started = new Date(Date.now() - 5 * 60 * 1000).toISOString();
    renderTab({
      tasks: [
        task({
          id: 't_rich',
          status: 'running',
          goal: 'Check system health',
          title: 'Ops health report',
          profile: 'ops',
          artifact_count: 2,
          started_at: started,
        }),
      ],
    });

    expect(screen.getByText('Check system health')).toBeInTheDocument();
    expect(screen.getByText('Ops health report')).toBeInTheDocument();
    expect(screen.getByTestId('task-profile-t_rich')).toHaveTextContent('ops');
    expect(screen.getByTestId('task-age-t_rich')).toHaveTextContent('5m ago');
    expect(screen.getByTestId('task-artifacts-t_rich')).toHaveTextContent('2 artifacts');
  });

  it('opens the detail sheet when a row is tapped', () => {
    const props = renderTab({
      tasks: [task({ id: 't_open', status: 'completed', goal: 'Read the result' })],
    });
    fireEvent.click(screen.getByTestId('task-segment-done'));
    fireEvent.click(screen.getByTestId('task-row-t_open'));

    expect(props.onOpenTask).toHaveBeenCalledWith(
      expect.objectContaining({ id: 't_open', goal: 'Read the result' })
    );
  });

  it('renders honest empty copy per segment', () => {
    renderTab({ tasks: [] });
    expect(screen.getByTestId('tasks-empty')).toHaveTextContent('No tasks running');

    fireEvent.click(screen.getByTestId('task-segment-needs'));
    expect(screen.getByTestId('tasks-empty')).toHaveTextContent('Nothing needs you');

    fireEvent.click(screen.getByTestId('task-segment-done'));
    expect(screen.getByTestId('tasks-empty')).toHaveTextContent('No finished tasks yet');
  });
});
