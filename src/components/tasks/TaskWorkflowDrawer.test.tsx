import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { TaskWorkflowDrawer } from './TaskWorkflowDrawer';
import type { CoreClient } from '@/lib/core/client';
import type {
  MonitorStatus,
  TaskSummary,
  TelemetryData,
  WorkflowExecutionResponse,
} from '@/lib/core/types';

const mockMonitorStatus: MonitorStatus = {
  status: 'healthy',
  cpu_pct: 1.8,
  memory_rss_mb: 112.5,
  temperature_c: 44.2,
  load_1m: 0.15,
  active_tasks: [],
  scheduled_timers: [
    {
      id: 'timer_1',
      name: 'Temperature Watchdog',
      schedule: '*/15 * * * *',
      next_run: '2026-11-14 22:00:00',
      enabled: true,
    },
  ],
  pending_approvals: [
    {
      id: 'appr_1',
      action_hash: 'hash_abc',
      tool_name: 'shell_run',
      arguments: { cmd: 'systemctl restart potaeto-core' },
      status: 'pending',
      expires_at: 1731612000,
      created_at: 1731611700,
    },
  ],
  uptime_seconds: 4800,
};

const mockTelemetry: TelemetryData = {
  connected: true,
  temperature: 24.5,
  humidity: 50.2,
  pressure: 1013.25,
  light: 340,
  accelerometer: [0.01, -0.02, 9.8],
  ok: true,
};

const mockTasks: TaskSummary[] = [
  {
    id: 'task_1',
    title: 'Cognitive Memory Consolidation',
    status: 'running',
    progress: 60,
    started_at: '2026-11-14T09:58:00Z',
    finished_at: null,
    error: null,
  },
];

const mockWorkflowResponse: WorkflowExecutionResponse = {
  workflow: 'morning-briefing',
  status: 'completed',
  summary: 'Good morning! System vitals nominal. 5 memories, 1 approval pending.',
  timestamp: '2026-11-14T10:00:00Z',
  data: {
    briefing: 'Good morning! System vitals nominal.',
  },
};

const { mocks, client } = vi.hoisted(() => {
  const mocked = {
    getMonitorStatus: vi.fn(),
    getTelemetry: vi.fn(),
    executeWorkflow: vi.fn(),
    resolveApproval: vi.fn(),
    listTasks: vi.fn(),
    listWorkflows: vi.fn(),
    listDagWorkflows: vi.fn(),
    createDagWorkflow: vi.fn(),
    executeDagWorkflow: vi.fn(),
    getSwarmStatus: vi.fn(),
    subscribeTask: vi.fn(),
    listJobs: vi.fn(),
    createJob: vi.fn(),
    updateJob: vi.fn(),
    deleteJob: vi.fn(),
    runJob: vi.fn(),
    getJobRuns: vi.fn(),
    previewSchedule: vi.fn(),
  };
  return { mocks: mocked, client: mocked as unknown as CoreClient };
});

vi.mock('@/components/providers/CoreProvider', () => ({
  useCore: () => ({
    client,
    online: true,
  }),
  coreBaseUrl: () => '',
}));

beforeEach(() => {
  mocks.getMonitorStatus.mockReset();
  mocks.getTelemetry.mockReset();
  mocks.executeWorkflow.mockReset();
  mocks.resolveApproval.mockReset();
  mocks.listTasks.mockReset();
  mocks.listWorkflows.mockReset();
  mocks.listDagWorkflows.mockReset();
  mocks.createDagWorkflow.mockReset();
  mocks.executeDagWorkflow.mockReset();
  mocks.getSwarmStatus.mockReset();
  mocks.subscribeTask.mockReset();
  mocks.listJobs.mockReset();
  mocks.createJob.mockReset();
  mocks.updateJob.mockReset();
  mocks.deleteJob.mockReset();
  mocks.runJob.mockReset();
  mocks.getJobRuns.mockReset();
  mocks.previewSchedule.mockReset();

  mocks.getMonitorStatus.mockResolvedValue(mockMonitorStatus);
  mocks.getTelemetry.mockResolvedValue(mockTelemetry);
  mocks.executeWorkflow.mockResolvedValue(mockWorkflowResponse);
  mocks.resolveApproval.mockResolvedValue({ id: 'appr_1', status: 'approved' });
  mocks.listTasks.mockResolvedValue(mockTasks);
  mocks.listWorkflows.mockResolvedValue([]);
  mocks.listDagWorkflows.mockResolvedValue([]);
  mocks.getSwarmStatus.mockResolvedValue({
    max_concurrency: 2,
    active_slots: 0,
    subagents: [],
  });
  mocks.subscribeTask.mockReturnValue(() => undefined);
  mocks.listJobs.mockResolvedValue([]);
  mocks.getJobRuns.mockResolvedValue([]);
  mocks.previewSchedule.mockResolvedValue([]);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe('TaskWorkflowDrawer (Modern Web Guidance Navigation Drawer)', () => {
  it('renders top-layer dialog with accessible aria-label="Potaeto Executive Center"', async () => {
    const handleClose = vi.fn();
    render(<TaskWorkflowDrawer isOpen={true} onClose={handleClose} pollIntervalMs={60000} />);

    const dialog = screen.getByRole('dialog', { name: /potaeto executive center/i });
    expect(dialog).toBeInTheDocument();
    expect(dialog).toHaveAttribute('aria-label', 'Potaeto Executive Center');

    const closeBtn = screen.getByRole('button', { name: /close executive center/i });
    expect(closeBtn).toBeInTheDocument();
  });

  it('does not render when isOpen is false', () => {
    const handleClose = vi.fn();
    render(<TaskWorkflowDrawer isOpen={false} onClose={handleClose} />);

    expect(screen.queryByRole('dialog', { name: /potaeto executive center/i })).not.toBeInTheDocument();
  });

  it('displays live server CPU, memory RSS, temperature, active tasks, timers, and approvals on Tab 1', async () => {
    render(<TaskWorkflowDrawer isOpen={true} onClose={vi.fn()} pollIntervalMs={60000} />);

    // Vitals
    await waitFor(() => {
      expect(screen.getByTestId('cpu-stat')).toHaveTextContent('1.8%');
      expect(screen.getByTestId('memory-stat')).toHaveTextContent('112.5 MB');
      expect(screen.getByTestId('temp-stat')).toHaveTextContent('44.2°C');
    });

    // Active Task
    expect(screen.getByText('Cognitive Memory Consolidation')).toBeInTheDocument();
    expect(screen.getByText('60%')).toBeInTheDocument();

    // Scheduled Timer
    expect(screen.getByText('Temperature Watchdog')).toBeInTheDocument();
    expect(screen.getByText(/Schedule: \*\//)).toBeInTheDocument();

    // Pending Approval
    expect(screen.getByText(/shell_run/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /approve/i })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /reject/i })).toBeInTheDocument();

    // Telemetry
    expect(screen.getByText(/Arduino BLE Telemetry/i)).toBeInTheDocument();
    expect(screen.getByText('24.5°C')).toBeInTheDocument();
    expect(screen.getByText('50.2%')).toBeInTheDocument();
  });

  it('allows approving or rejecting pending tool approval from inside the drawer', async () => {
    render(<TaskWorkflowDrawer isOpen={true} onClose={vi.fn()} pollIntervalMs={60000} />);

    await waitFor(() => {
      expect(screen.getByRole('button', { name: /approve/i })).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole('button', { name: /approve/i }));

    await waitFor(() => {
      expect(mocks.resolveApproval).toHaveBeenCalledWith('appr_1', 'approved');
    });
  });

  it('switches to Workflow Launcher Tab and renders all 5 triggers', async () => {
    mocks.listWorkflows.mockResolvedValue([
      { id: 'morning-briefing', name: 'Morning Briefing', icon: '🌅', description: 'Brief', endpoint: '/v1/workflows/morning-briefing' },
      { id: 'memory-consolidation', name: 'Memory Consolidation', icon: '🧠', description: 'Memory', endpoint: '/v1/workflows/memory-consolidation' },
      { id: 'research-drill', name: 'Research Drill', icon: '🔬', description: 'Research', endpoint: '/v1/workflows/research-drill' },
      { id: 'hardware-sweep', name: 'Hardware Sweep', icon: '🔌', description: 'Hardware', endpoint: '/v1/workflows/hardware-sweep' },
      { id: 'backup-snapshot', name: 'Backup Snapshot', icon: '📦', description: 'Backup', endpoint: '/v1/workflows/backup-snapshot' },
    ]);
    render(<TaskWorkflowDrawer isOpen={true} onClose={vi.fn()} pollIntervalMs={60000} />);

    const workflowsTab = screen.getByTestId('tab-workflows');
    fireEvent.click(workflowsTab);

    expect(screen.getByTestId('workflows-tab-content')).toBeInTheDocument();

    expect(await screen.findByText('Morning Briefing')).toBeInTheDocument();
    expect(screen.getByText('Memory Consolidation')).toBeInTheDocument();
    expect(screen.getByText('Research Drill')).toBeInTheDocument();
    expect(screen.getByText('Hardware Sweep')).toBeInTheDocument();
    expect(screen.getByText('Backup Snapshot')).toBeInTheDocument();

    expect(screen.getByTestId('workflow-btn-morning-briefing')).toBeInTheDocument();
    expect(screen.getByTestId('workflow-btn-memory-consolidation')).toBeInTheDocument();
    expect(screen.getByTestId('workflow-btn-research-drill')).toBeInTheDocument();
    expect(screen.getByTestId('workflow-btn-hardware-sweep')).toBeInTheDocument();
    expect(screen.getByTestId('workflow-btn-backup-snapshot')).toBeInTheDocument();
  });

  it('executes a workflow and shows real-time execution feedback and summary', async () => {
    mocks.listWorkflows.mockResolvedValue([
      { id: 'morning-briefing', name: 'Morning Briefing', icon: '🌅', description: 'Brief', endpoint: '/v1/workflows/morning-briefing' },
    ]);
    render(<TaskWorkflowDrawer isOpen={true} onClose={vi.fn()} pollIntervalMs={60000} />);

    // Switch to workflows
    fireEvent.click(screen.getByTestId('tab-workflows'));

    const runBtn = await screen.findByTestId('workflow-btn-morning-briefing');
    fireEvent.click(runBtn);

    expect(mocks.executeWorkflow).toHaveBeenCalledWith(
      'morning-briefing',
      {},
      expect.any(AbortSignal)
    );

    await waitFor(() => {
      expect(screen.getByTestId('workflow-result-morning-briefing')).toBeInTheDocument();
      expect(screen.getAllByText(/Good morning! System vitals nominal/i).length).toBeGreaterThan(0);
    });
  });

  it('renders the backend workflow catalog and shows result data', async () => {
    client.listWorkflows = vi.fn().mockResolvedValue([
      { id: 'brief', name: 'Brief', icon: '🌅', description: 'Real workflow', endpoint: '' },
    ]);
    client.executeWorkflow = vi.fn().mockResolvedValue({
      workflow: 'brief',
      status: 'completed',
      summary: 'done',
      timestamp: 'now',
      data: { findings: ['one'] },
    });
    render(<TaskWorkflowDrawer isOpen onClose={vi.fn()} client={client} />);
    fireEvent.click(screen.getByTestId('tab-workflows'));
    expect(await screen.findByText('Brief')).toBeInTheDocument();
    fireEvent.click(screen.getByText('Execute'));
    expect(await screen.findByText(/findings/)).toBeInTheDocument();
  });

  it('shows a workflow catalog error instead of a hardcoded list', async () => {
    client.listWorkflows = vi.fn().mockRejectedValue(new Error('catalog offline'));
    render(<TaskWorkflowDrawer isOpen onClose={vi.fn()} client={client} />);
    fireEvent.click(screen.getByTestId('tab-workflows'));
    expect(await screen.findByTestId('workflows-error')).toHaveTextContent(/catalog offline/i);
  });

  it('cancels a long-running workflow and surfaces the abort', async () => {
    client.listWorkflows = vi.fn().mockResolvedValue([
      { id: 'slow', name: 'Slow Workflow', icon: '🐢', description: 'Takes a while', endpoint: '' },
    ]);
    client.executeWorkflow = vi.fn().mockImplementation(
      (_id: string, _payload: unknown, signal?: AbortSignal) =>
        new Promise((_resolve, reject) => {
          signal?.addEventListener('abort', () =>
            reject(new DOMException('The operation was aborted.', 'AbortError'))
          );
        })
    );
    render(<TaskWorkflowDrawer isOpen onClose={vi.fn()} client={client} />);
    fireEvent.click(screen.getByTestId('tab-workflows'));

    fireEvent.click(await screen.findByTestId('workflow-btn-slow'));
    fireEvent.click(await screen.findByTestId('workflow-cancel-slow'));

    expect(await screen.findByTestId('workflow-cancelled-slow')).toHaveTextContent(/cancel/i);
  });

  it('calls onClose when close button is clicked or Escape is pressed', async () => {
    const handleClose = vi.fn();
    render(<TaskWorkflowDrawer isOpen={true} onClose={handleClose} pollIntervalMs={60000} />);

    const closeBtn = screen.getByTestId('drawer-close-btn');
    fireEvent.click(closeBtn);
    expect(handleClose).toHaveBeenCalledTimes(1);

    const dialog = screen.getByRole('dialog', { name: /potaeto executive center/i });
    fireEvent.keyDown(dialog, { key: 'Escape' });
    expect(handleClose).toHaveBeenCalledTimes(2);

    fireEvent(dialog, new Event('cancel'));
    expect(handleClose).toHaveBeenCalledTimes(3);
  });

  it('calls onClose on backdrop click (outside sheet)', () => {
    const handleClose = vi.fn();
    render(<TaskWorkflowDrawer isOpen={true} onClose={handleClose} pollIntervalMs={60000} />);

    const dialog = screen.getByRole('dialog', { name: /potaeto executive center/i });
    // Click on dialog backdrop (not on the sheet)
    fireEvent.click(dialog);
    expect(handleClose).toHaveBeenCalledTimes(1);
  });

  it('renders a single scrollable sheet without the swipe carousel', () => {
    const { container } = render(
      <TaskWorkflowDrawer isOpen onClose={vi.fn()} client={client} />
    );
    expect(container.querySelector('.Drawer-scroller')).toBeNull();
    const sheet = screen.getByTestId('drawer-sheet');
    expect(sheet).toHaveClass('overflow-y-auto');
    expect(screen.getByTestId('drawer-close-btn')).toBeInTheDocument();
  });

  it('keeps all four tabs reachable on a phone-width tab list', () => {
    render(<TaskWorkflowDrawer isOpen onClose={vi.fn()} client={client} />);
    expect(screen.getByTestId('tab-list')).toHaveClass('grid-cols-2');
    for (const id of ['tab-vitals', 'tab-workflows', 'tab-dag', 'tab-swarms']) {
      expect(screen.getByTestId(id)).toBeInTheDocument();
    }
  });

  it('keeps the fifth crons tab reachable on a phone-width tab list', () => {
    render(<TaskWorkflowDrawer isOpen onClose={vi.fn()} client={client} />);
    expect(screen.getByTestId('tab-list')).toHaveClass('grid-cols-2');
    const cronsTab = screen.getByTestId('tab-crons');
    expect(cronsTab).toBeInTheDocument();
    // The fifth tab spans both phone columns so it cannot be clipped.
    expect(cronsTab).toHaveClass('col-span-2');
    expect(cronsTab).toHaveClass('sm:col-span-1');
  });

  it('lists real jobs and toggles one from the Crons tab', async () => {
    client.listJobs = vi.fn().mockResolvedValue([
      {
        id: 'j1',
        name: 'Nightly digest',
        schedule: '0 8 * * *',
        timezone: 'UTC',
        workflow: { steps: [] },
        enabled: true,
        lastRun: null,
        nextRun: '2026-11-19 08:00:00',
        attemptCount: 0,
        createdAt: '2026-11-18 00:00:00',
        lastRunStatus: null,
        lastRunError: null,
      },
    ]);
    client.updateJob = vi.fn().mockResolvedValue({
      id: 'j1',
      name: 'Nightly digest',
      schedule: '0 8 * * *',
      timezone: 'UTC',
      workflow: { steps: [] },
      enabled: false,
      lastRun: null,
      nextRun: null,
      attemptCount: 0,
      createdAt: '2026-11-18 00:00:00',
    });

    render(<TaskWorkflowDrawer isOpen onClose={vi.fn()} client={client} />);
    fireEvent.click(screen.getByTestId('tab-crons'));

    expect(await screen.findByText('Nightly digest')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('switch', { name: /enabled/i }));
    await waitFor(() =>
      expect(client.updateJob).toHaveBeenCalledWith('j1', { enabled: false })
    );
  });

  it('shows a jobs error instead of a fake empty list', async () => {
    client.listJobs = vi.fn().mockRejectedValue(new Error('jobs offline'));
    render(<TaskWorkflowDrawer isOpen onClose={vi.fn()} client={client} />);
    fireEvent.click(screen.getByTestId('tab-crons'));
    expect(await screen.findByTestId('crons-error')).toHaveTextContent(/jobs offline/i);
  });

  it('switches to Visual DAG tab and renders interactive DAG canvas', async () => {
    render(<TaskWorkflowDrawer isOpen={true} onClose={() => {}} pollIntervalMs={60000} />);

    const dagTab = screen.getByTestId('tab-dag');
    fireEvent.click(dagTab);

    expect(screen.getByTestId('dag-tab-content')).toBeInTheDocument();
    expect(screen.getByTestId('workflow-canvas')).toBeInTheDocument();
    // No definitions on the core: an explicit empty state, not demo nodes.
    expect(await screen.findByTestId('dag-empty')).toHaveTextContent(/no dag workflows/i);
    expect(screen.queryByText(/Kahn Cycle Check/i)).toBeNull();
  });

  it('loads a real DAG, validates it, and executes it', async () => {
    client.listDagWorkflows = vi.fn().mockResolvedValue([
      {
        id: 'wf1',
        name: 'Real DAG',
        description: '',
        enabled: true,
        dag: {
          nodes: [
            { id: 'a', type: 'trigger', label: 'Start', position: { x: 20, y: 20 } },
            { id: 'b', type: 'action', label: 'Finish', position: { x: 240, y: 20 } },
          ],
          edges: [{ id: 'e1', source: 'a', target: 'b' }],
        },
      },
    ]);
    client.executeDagWorkflow = vi
      .fn()
      .mockResolvedValue({ id: 'task1', title: 'Execute: Real DAG', status: 'queued' });
    render(<TaskWorkflowDrawer isOpen onClose={vi.fn()} client={client} />);
    fireEvent.click(screen.getByTestId('tab-dag'));
    expect(await screen.findByText('Real DAG')).toBeInTheDocument();
    expect(await screen.findByText(/2 nodes/)).toBeInTheDocument();
    fireEvent.click(screen.getByTestId('run-dag-btn'));
    expect(client.executeDagWorkflow).toHaveBeenCalledWith('wf1');
  });

  it('updates the DAG status from the live task stream', async () => {
    let emit: (event: unknown) => void = () => undefined;
    client.listDagWorkflows = vi.fn().mockResolvedValue([
      {
        id: 'wf1',
        name: 'Real DAG',
        description: '',
        enabled: true,
        dag: {
          nodes: [{ id: 'a', type: 'trigger', label: 'Start', position: { x: 20, y: 20 } }],
          edges: [],
        },
      },
    ]);
    client.executeDagWorkflow = vi
      .fn()
      .mockResolvedValue({ id: 'task1', title: 'Execute: Real DAG', status: 'queued' });
    client.subscribeTask = vi.fn().mockImplementation((_id: string, cb: (event: unknown) => void) => {
      emit = cb;
      return () => undefined;
    });

    render(<TaskWorkflowDrawer isOpen onClose={vi.fn()} client={client} />);
    fireEvent.click(screen.getByTestId('tab-dag'));
    fireEvent.click(await screen.findByTestId('run-dag-btn'));

    await waitFor(() => expect(client.subscribeTask).toHaveBeenCalledWith('task1', expect.any(Function)));

    act(() => emit({ type: 'step_progress', step_key: 'Start', data: {} }));
    expect(await screen.findByTestId('dag-task-status')).toHaveTextContent('running');

    act(() => emit({ type: 'task_completed', data: {} }));
    await waitFor(() => {
      expect(screen.getByTestId('dag-task-status')).toHaveTextContent('completed');
      expect(screen.getByTestId('run-dag-btn')).toHaveTextContent(/Run DAG Pipeline/i);
    });
  });

  it('creates a starter DAG when the core has no definitions', async () => {
    client.listDagWorkflows = vi.fn().mockResolvedValue([]);
    client.createDagWorkflow = vi.fn().mockResolvedValue({
      id: 'wf_starter',
      name: 'Starter DAG',
      description: '',
      enabled: true,
      dag: {
        nodes: [
          { id: 'start', type: 'trigger', label: 'Start', position: { x: 40, y: 80 } },
          { id: 'finish', type: 'action', label: 'Finish', position: { x: 300, y: 80 } },
        ],
        edges: [{ id: 'e1', source: 'start', target: 'finish' }],
      },
    });
    render(<TaskWorkflowDrawer isOpen onClose={vi.fn()} client={client} />);
    fireEvent.click(screen.getByTestId('tab-dag'));
    fireEvent.click(await screen.findByTestId('create-starter-dag-btn'));
    expect(client.createDagWorkflow).toHaveBeenCalledWith(
      expect.objectContaining({ name: 'Starter DAG' })
    );
  });

  it('renders real tasks and shows a task error', async () => {
    client.listTasks = vi.fn().mockResolvedValue([
      { id: 't1', title: 'Real background task', status: 'running', progress: 42 },
    ]);
    render(<TaskWorkflowDrawer isOpen onClose={vi.fn()} client={client} />);
    expect(await screen.findByText('Real background task')).toBeInTheDocument();
  });

  it('expands a task row to show its real details', async () => {
    client.listTasks = vi.fn().mockResolvedValue([
      {
        id: 't1',
        title: 'Real background task',
        status: 'running',
        progress: 42,
        started_at: '2026-11-14T09:58:00Z',
        error: null,
      },
    ]);
    render(<TaskWorkflowDrawer isOpen onClose={vi.fn()} client={client} />);

    const row = await screen.findByRole('button', { name: /Real background task/i });
    expect(row).toHaveAttribute('aria-expanded', 'false');
    fireEvent.click(row);
    expect(row).toHaveAttribute('aria-expanded', 'true');
    expect(screen.getByTestId('task-details-t1')).toHaveTextContent('t1');
    expect(screen.getByTestId('task-details-t1')).toHaveTextContent('42%');
  });

  it('shows an error banner when the task list fails', async () => {
    client.listTasks = vi.fn().mockRejectedValue(new Error('tasks offline'));
    render(<TaskWorkflowDrawer isOpen onClose={vi.fn()} client={client} />);
    expect(await screen.findByTestId('tasks-error')).toHaveTextContent(/tasks offline/i);
  });

  it('renders real swarm status and an error state', async () => {
    client.getSwarmStatus = vi
      .fn()
      .mockResolvedValueOnce({
        max_concurrency: 2,
        active_slots: 1,
        subagents: [{ role: 'sub_research', status: 'running', task_id: 't9' }],
      })
      .mockRejectedValueOnce(new Error('swarm offline'));
    render(<TaskWorkflowDrawer isOpen onClose={vi.fn()} client={client} />);
    fireEvent.click(screen.getByTestId('tab-swarms'));
    expect(await screen.findByText(/1 \/ 2/)).toBeInTheDocument();
    expect(screen.getByText('sub_research')).toBeInTheDocument();
    fireEvent.click(screen.getByTestId('swarm-refresh-btn'));
    expect(await screen.findByText(/swarm offline/)).toBeInTheDocument();
  });

  it('switches to Active Swarms & Tasks tab and renders subagent roster & lease health', async () => {
    render(<TaskWorkflowDrawer isOpen={true} onClose={() => {}} pollIntervalMs={60000} />);

    const swarmsTab = screen.getByTestId('tab-swarms');
    fireEvent.click(swarmsTab);

    expect(screen.getByTestId('swarms-tab-content')).toBeInTheDocument();
    expect(screen.getByText(/Profiles/i)).toBeInTheDocument();
    expect(screen.getByText(/sub_research/i)).toBeInTheDocument();
    expect(screen.getByText(/sub_coder/i)).toBeInTheDocument();
    expect(screen.getByText(/Disconnect-Resilient SQLite Engine/i)).toBeInTheDocument();
  });
});
