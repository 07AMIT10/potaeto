'use client';

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { CoreClient } from '@/lib/core/client';
import type {
  ApprovalRequest,
  CreateJobInput,
  DagWorkflowDefinition,
  JobInfo,
  JobRunInfo,
  MonitorStatus,
  SwarmStatus,
  TaskRun,
  TaskSummary,
  TelemetryData,
  UpdateJobPatch,
  WorkflowExecutionResponse,
  WorkflowInfo,
} from '@/lib/core/types';
import { coreBaseUrl, useCore } from '@/components/providers/CoreProvider';
import type { WorkflowEdge, WorkflowNode } from '@/lib/workflow/types';
import { normalizeDag } from '@/lib/workflow/layout';
import { CronsTab } from './tabs/CronsTab';
import { DagTab } from './tabs/DagTab';
import { SwarmsTab } from './tabs/SwarmsTab';
import { TaskDetailSheet } from './TaskDetailSheet';
import { VitalsTab } from './tabs/VitalsTab';
import { WorkflowsTab } from './tabs/WorkflowsTab';
import type { ExecutionState, TabKey } from './tabs/types';

export type { TabKey } from './tabs/types';

export interface TaskWorkflowDrawerProps {
  isOpen: boolean;
  onClose: () => void;
  client?: CoreClient;
  pollIntervalMs?: number;
}

const TABS: Array<{ key: TabKey; label: string }> = [
  { key: 'vitals', label: '⚡ Active Tasks & Vitals' },
  { key: 'workflows', label: '🚀 Workflow Launcher' },
  { key: 'dag', label: '📊 Visual DAG Workflows' },
  { key: 'swarms', label: '🐝 Active Swarms & Tasks' },
  { key: 'crons', label: '⏰ Crons & Timers' },
];

/** Poll interval for the DAG run fallback when the SSE stream drops. */
const DAG_POLL_INTERVAL_MS = 5000;

const TERMINAL_DAG_STATUSES = new Set(['completed', 'failed', 'cancelled', 'canceled', 'error']);

function isTerminalDagStatus(status: string | null | undefined): boolean {
  return typeof status === 'string' && TERMINAL_DAG_STATUSES.has(status.toLowerCase());
}

export function TaskWorkflowDrawer({
  isOpen,
  onClose,
  client: propClient,
  pollIntervalMs = 4000,
}: TaskWorkflowDrawerProps) {
  let fallbackClient: CoreClient | null = null;
  try {
    const core = useCore();
    fallbackClient = core.client;
  } catch {
    fallbackClient = null;
  }
  // A stable client identity keeps polling/stream effects from restarting on
  // every render when the provider is absent (e.g. isolated tests).
  const client = useMemo(
    () => propClient || fallbackClient || new CoreClient({ baseUrl: coreBaseUrl() }),
    [propClient, fallbackClient]
  );

  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const sheetRef = useRef<HTMLElement | null>(null);

  const [activeTab, setActiveTab] = useState<TabKey>('vitals');
  const [monitorStatus, setMonitorStatus] = useState<MonitorStatus | null>(null);
  const [telemetry, setTelemetry] = useState<TelemetryData | null>(null);
  const [vitalsLoading, setVitalsLoading] = useState<boolean>(true);
  const [vitalsError, setVitalsError] = useState<string | null>(null);
  const [tasks, setTasks] = useState<TaskSummary[]>([]);
  const [tasksLoading, setTasksLoading] = useState<boolean>(true);
  const [tasksError, setTasksError] = useState<string | null>(null);
  /** Row that opened the task detail sheet (kept for its instant summary). */
  const [selectedTask, setSelectedTask] = useState<TaskSummary | null>(null);

  const [workflowStates, setWorkflowStates] = useState<Record<string, ExecutionState>>({});
  const [workflows, setWorkflows] = useState<WorkflowInfo[]>([]);
  const [workflowsLoading, setWorkflowsLoading] = useState<boolean>(false);
  const [workflowsError, setWorkflowsError] = useState<string | null>(null);
  const workflowAborts = useRef<Map<string, AbortController>>(new Map());
  const [approvalsResolving, setApprovalsResolving] = useState<Record<string, boolean>>({});

  // Visual DAG State
  const [dagDefinitions, setDagDefinitions] = useState<DagWorkflowDefinition[]>([]);
  const [activeDagId, setActiveDagId] = useState<string | null>(null);
  const [dagNodes, setDagNodes] = useState<WorkflowNode[]>([]);
  const [dagEdges, setDagEdges] = useState<WorkflowEdge[]>([]);
  const [selectedNode, setSelectedNode] = useState<WorkflowNode | null>(null);
  const [dagRunning, setDagRunning] = useState<boolean>(false);
  const [dagLoading, setDagLoading] = useState<boolean>(false);
  const [dagError, setDagError] = useState<string | null>(null);
  const [dagTask, setDagTask] = useState<TaskRun | null>(null);
  const dagUnsubscribeRef = useRef<(() => void) | null>(null);
  /** Task id the current SSE subscription belongs to (used to relink). */
  const dagSubscribedTaskRef = useRef<string | null>(null);
  /** Set as soon as a terminal event arrives so polling stops chasing it. */
  const dagTerminalRef = useRef(false);
  /** Render-free mirror of `dagRunning` for effects that must not restart. */
  const dagRunningRef = useRef(false);
  /** Latest selected definition id, readable from async fetch callbacks. */
  const activeDagIdRef = useRef<string | null>(null);
  /** True while a nested crons dialog owns Escape/focus. */
  const nestedDialogOpenRef = useRef(false);

  // Swarm coordinator status
  const [swarmStatus, setSwarmStatus] = useState<SwarmStatus | null>(null);
  const [swarmLoading, setSwarmLoading] = useState<boolean>(false);
  const [swarmError, setSwarmError] = useState<string | null>(null);

  // Cron job state
  const [jobs, setJobs] = useState<JobInfo[]>([]);
  const [jobRuns, setJobRuns] = useState<Record<string, JobRunInfo[]>>({});
  const [jobsLoading, setJobsLoading] = useState<boolean>(true);
  const [jobsError, setJobsError] = useState<string | null>(null);

  const handleNodeMove = (nodeId: string, newPos: { x: number; y: number }) => {
    setDagNodes((prev) =>
      prev.map((n) => (n.id === nodeId ? { ...n, position: newPos } : n))
    );
  };

  const resetDagRunState = useCallback(() => {
    dagUnsubscribeRef.current?.();
    dagUnsubscribeRef.current = null;
    dagSubscribedTaskRef.current = null;
    dagTerminalRef.current = false;
    setSelectedNode(null);
    setDagTask(null);
    setDagRunning(false);
  }, []);

  const applyDagDefinition = useCallback((definition: DagWorkflowDefinition | null) => {
    // Stored definitions may come straight from `POST /v1/workflows/dag`, which
    // accepts nodes without `position`; normalize at the load boundary so the
    // canvas, drag math, and edge math always have finite coordinates.
    const { nodes, edges } = normalizeDag(definition?.dag);
    setDagNodes(nodes);
    setDagEdges(edges);
  }, []);

  /** Explicit definition switch: reset the previous run and load its canvas. */
  const selectDag = useCallback(
    (id: string) => {
      if (id === activeDagId) return;
      resetDagRunState();
      setActiveDagId(id);
      activeDagIdRef.current = id;
      applyDagDefinition(dagDefinitions.find((item) => item.id === id) ?? null);
    },
    [activeDagId, dagDefinitions, resetDagRunState, applyDagDefinition]
  );

  // 1. Fetch monitor status, telemetry, and the real background task list
  const fetchStatus = useCallback(async () => {
    try {
      const [statusRes, telemetryRes, tasksRes] = await Promise.allSettled([
        client.getMonitorStatus(),
        client.getTelemetry(),
        // One truthful list: the Vitals segments filter it client-side.
        client.listTasks('all', 50),
      ]);

      if (statusRes.status === 'fulfilled') {
        setMonitorStatus(statusRes.value);
        setVitalsError(null);
      } else {
        setVitalsError(statusRes.reason instanceof Error ? statusRes.reason.message : 'Failed to query monitor');
      }

      if (telemetryRes.status === 'fulfilled') {
        setTelemetry(telemetryRes.value);
      }

      if (tasksRes.status === 'fulfilled') {
        setTasks(tasksRes.value);
        setTasksError(null);
      } else {
        setTasksError(
          tasksRes.reason instanceof Error ? tasksRes.reason.message : 'Failed to query tasks'
        );
      }
    } catch (err) {
      setVitalsError(err instanceof Error ? err.message : 'Error polling executive status');
    } finally {
      setVitalsLoading(false);
      setTasksLoading(false);
    }
  }, [client]);

  // Polling loop when open
  useEffect(() => {
    if (!isOpen) return;
    void fetchStatus();
    const interval = setInterval(() => {
      void fetchStatus();
    }, pollIntervalMs);
    return () => clearInterval(interval);
  }, [isOpen, fetchStatus, pollIntervalMs]);

  // A closed drawer must not reopen with a stale task sheet.
  useEffect(() => {
    if (!isOpen) setSelectedTask(null);
  }, [isOpen]);

  // 2. Native dialog show/close lifecycle
  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;

    if (isOpen) {
      if (!dialog.open) {
        if (typeof dialog.showModal === 'function') {
          dialog.showModal();
        } else {
          dialog.setAttribute('open', '');
        }
      }
      // Always start at the header/tabs, never at a stale scroll position.
      sheetRef.current?.scrollTo?.({ top: 0, left: 0 });
    } else {
      if (dialog.open) {
        if (typeof dialog.close === 'function') {
          dialog.close();
        } else {
          dialog.removeAttribute('open');
        }
      }
    }
  }, [isOpen]);

  // 3. Close only on a true backdrop tap. Native <dialog> retargets the
  // backdrop click to the dialog element itself; a descendant (including the
  // DAG canvas, a node, or a scrollbar) must never dismiss the drawer.
  const handleDialogClick = (e: React.MouseEvent<HTMLDialogElement>) => {
    if (e.target === dialogRef.current) {
      onClose();
    }
  };

  // 4. Close on Escape, unless a nested dialog (cron create/edit) is open.
  const handleNestedDialogChange = useCallback((open: boolean) => {
    nestedDialogOpenRef.current = open;
  }, []);

  const handleDialogCancel = (e: React.SyntheticEvent) => {
    e.preventDefault();
    if (nestedDialogOpenRef.current) return;
    onClose();
  };

  const handleKeyDown = (e: React.KeyboardEvent) => {
    if (e.key !== 'Escape') return;
    if (nestedDialogOpenRef.current) {
      // The nested dialog handles its own Escape; never let it bubble out.
      e.preventDefault();
      e.stopPropagation();
      return;
    }
    e.preventDefault();
    onClose();
  };

  // 5. Load the real workflow catalog from the core
  const fetchWorkflows = useCallback(async () => {
    setWorkflowsLoading(true);
    try {
      const catalog = await client.listWorkflows();
      setWorkflows(catalog);
      setWorkflowsError(null);
    } catch (err) {
      setWorkflows([]);
      setWorkflowsError(
        err instanceof Error ? err.message : 'Failed to load the workflow catalog'
      );
    } finally {
      setWorkflowsLoading(false);
    }
  }, [client]);

  useEffect(() => {
    if (!isOpen) return;
    void fetchWorkflows();
  }, [isOpen, fetchWorkflows]);

  // 6. Load stored DAG definitions from the core
  const fetchDags = useCallback(async () => {
    setDagLoading(true);
    try {
      const definitions = await client.listDagWorkflows();
      const currentId = activeDagIdRef.current;
      const nextId =
        currentId && definitions.some((definition) => definition.id === currentId)
          ? currentId
          : definitions[0]?.id ?? null;

      setDagDefinitions(definitions);
      setDagError(null);

      // Only a real selection change resets run state; a same-DAG refetch
      // leaves a live `dagRunning`/`dagTask` and its stream alone.
      if (nextId !== currentId) {
        resetDagRunState();
        setActiveDagId(nextId);
        activeDagIdRef.current = nextId;
        applyDagDefinition(definitions.find((definition) => definition.id === nextId) ?? null);
      }
    } catch (err) {
      // Keep the last known definitions/selection (and any live run) on a
      // failed refresh; surface the error instead of pretending it is empty.
      setDagError(
        err instanceof Error ? err.message : 'Failed to load DAG workflow definitions'
      );
    } finally {
      setDagLoading(false);
    }
  }, [client, resetDagRunState, applyDagDefinition]);

  useEffect(() => {
    if (!isOpen) return;
    void fetchDags();
  }, [isOpen, fetchDags]);

  // 7. Load live swarm status on open and poll while the tab is visible
  const fetchSwarmStatus = useCallback(async () => {
    setSwarmLoading(true);
    try {
      const status = await client.getSwarmStatus();
      setSwarmStatus(status);
      setSwarmError(null);
    } catch (err) {
      setSwarmError(err instanceof Error ? err.message : 'Failed to query swarm status');
    } finally {
      setSwarmLoading(false);
    }
  }, [client]);

  useEffect(() => {
    if (!isOpen) return;
    void fetchSwarmStatus();
  }, [isOpen, fetchSwarmStatus]);

  useEffect(() => {
    if (!isOpen || activeTab !== 'swarms') return;
    const interval = setInterval(() => {
      void fetchSwarmStatus();
    }, 4000);
    return () => clearInterval(interval);
  }, [isOpen, activeTab, fetchSwarmStatus]);

  // 8. Load scheduled cron jobs from the core
  const fetchJobs = useCallback(async () => {
    setJobsLoading(true);
    try {
      const list = await client.listJobs();
      setJobs(list);
      setJobsError(null);
    } catch (err) {
      setJobsError(err instanceof Error ? err.message : 'Failed to load scheduled jobs');
    } finally {
      setJobsLoading(false);
    }
  }, [client]);

  useEffect(() => {
    if (!isOpen) return;
    void fetchJobs();
  }, [isOpen, fetchJobs]);

  const handleCreateJob = async (input: CreateJobInput) => {
    await client.createJob(input);
    await fetchJobs();
  };

  const handleUpdateJob = async (id: string, patch: UpdateJobPatch) => {
    const updated = await client.updateJob(id, patch);
    setJobs((prev) => prev.map((job) => (job.id === id ? updated : job)));
  };

  const handleDeleteJob = async (id: string) => {
    await client.deleteJob(id);
    setJobs((prev) => prev.filter((job) => job.id !== id));
    setJobRuns((prev) => {
      const next = { ...prev };
      delete next[id];
      return next;
    });
  };

  const handleRunJob = async (id: string) => {
    const updated = await client.runJob(id);
    setJobs((prev) => prev.map((job) => (job.id === id ? updated : job)));
  };

  const handleLoadJobRuns = async (id: string) => {
    try {
      const history = await client.getJobRuns(id);
      setJobRuns((prev) => ({ ...prev, [id]: history }));
    } catch (err) {
      setJobRuns((prev) => ({ ...prev, [id]: [] }));
      throw err;
    }
  };

  const handlePreviewSchedule = (schedule: string, timezone: string) =>
    client.previewSchedule(schedule, timezone);

  useEffect(() => {
    dagRunningRef.current = dagRunning;
  }, [dagRunning]);

  useEffect(() => {
    activeDagIdRef.current = activeDagId;
  }, [activeDagId]);

  // A definition refetch must never reset a live run: only a real selection
  // change (handled in `selectDag`/`fetchDags`) or a new run clears the run
  // state. While idle, adopt the refreshed canonical nodes/edges.
  useEffect(() => {
    if (dagRunningRef.current) return;
    const definition = dagDefinitions.find((item) => item.id === activeDagIdRef.current) ?? null;
    const { nodes, edges } = normalizeDag(definition?.dag);
    setDagNodes(nodes);
    setDagEdges(edges);
  }, [dagDefinitions]);

  // Once a run reaches a terminal state, drop its stream.
  useEffect(() => {
    if (dagRunning) return;
    dagUnsubscribeRef.current?.();
    dagUnsubscribeRef.current = null;
    dagSubscribedTaskRef.current = null;
  }, [dagRunning]);

  useEffect(
    () => () => {
      dagUnsubscribeRef.current?.();
      dagUnsubscribeRef.current = null;
      dagSubscribedTaskRef.current = null;
    },
    []
  );

  const markDagTerminal = useCallback(() => {
    dagTerminalRef.current = true;
    setDagRunning(false);
  }, []);

  const handleTaskEvent = useCallback(
    (event: unknown) => {
      const payload = event as {
        type?: string;
        step_key?: string;
        data?: Record<string, unknown>;
      };
      const stepKey = payload.step_key ?? (payload.data?.step_key as string | undefined);

      if (payload.type === 'step_progress' && stepKey) {
        setDagNodes((prev) =>
          prev.map((node) => {
            if (node.id === stepKey || node.label === stepKey) {
              return { ...node, status: 'running' };
            }
            if (node.status === 'running') {
              return { ...node, status: 'completed' };
            }
            return node;
          })
        );
        setDagTask((prev) => (prev ? { ...prev, status: 'running' } : prev));
        return;
      }

      if (payload.type === 'task_completed') {
        setDagNodes((prev) => prev.map((node) => ({ ...node, status: 'completed' })));
        setDagTask((prev) => (prev ? { ...prev, status: 'completed', progress: 100 } : prev));
        markDagTerminal();
        return;
      }

      if (payload.type === 'task_failed') {
        setDagNodes((prev) =>
          prev.map((node) => (node.status === 'running' ? { ...node, status: 'failed' } : node))
        );
        setDagTask((prev) => (prev ? { ...prev, status: 'failed' } : prev));
        markDagTerminal();
        return;
      }

      if (payload.type === 'task_cancelled') {
        setDagTask((prev) => (prev ? { ...prev, status: 'cancelled' } : prev));
        markDagTerminal();
      }
    },
    [markDagTerminal]
  );

  const subscribeToDag = useCallback(
    (taskId: string) => {
      dagUnsubscribeRef.current?.();
      dagSubscribedTaskRef.current = taskId;
      dagUnsubscribeRef.current = client.subscribeTask(taskId, handleTaskEvent);
    },
    [client, handleTaskEvent]
  );

  const runDag = async () => {
    if (!activeDagId) return;
    dagUnsubscribeRef.current?.();
    dagUnsubscribeRef.current = null;
    dagSubscribedTaskRef.current = null;
    dagTerminalRef.current = false;
    setDagRunning(true);
    setDagTask(null);
    setDagError(null);
    try {
      const task = await client.executeDagWorkflow(activeDagId);
      setDagTask(task);
      subscribeToDag(task.id);
      void fetchStatus();
    } catch (err) {
      setDagRunning(false);
      setDagError(err instanceof Error ? err.message : 'Failed to execute the DAG workflow');
    }
  };

  // Relink the event stream if the task survived a definition refetch (or the
  // initial subscribe raced the task row).
  useEffect(() => {
    if (!isOpen || !dagRunning || !dagTask) return;
    if (dagSubscribedTaskRef.current === dagTask.id && dagUnsubscribeRef.current) return;
    subscribeToDag(dagTask.id);
  }, [isOpen, dagRunning, dagTask, subscribeToDag]);

  const dagPollTaskId = dagTask?.id ?? null;

  // Poll fallback: a dropped SSE stream must not leave the Run button disabled
  // forever with dagRunning stuck true.
  useEffect(() => {
    if (!isOpen || !dagRunning || !dagPollTaskId) return;
    if (typeof client.getTask !== 'function') return;
    let cancelled = false;

    const poll = async () => {
      if (cancelled || dagTerminalRef.current) return;
      try {
        const latest = await client.getTask(dagPollTaskId);
        if (cancelled || dagTerminalRef.current) return;
        setDagTask((prev) =>
          prev && prev.id === dagPollTaskId
            ? { ...prev, status: latest.status, progress: latest.progress ?? prev.progress }
            : prev
        );
        if (!isTerminalDagStatus(latest.status)) return;
        const completed = latest.status.toLowerCase() === 'completed';
        setDagNodes((prev) =>
          prev.map((node) =>
            completed
              ? { ...node, status: 'completed' }
              : node.status === 'running'
                ? { ...node, status: 'failed' }
                : node
          )
        );
        markDagTerminal();
      } catch {
        // The stream may still deliver; retry on the next tick.
      }
    };

    void poll();
    const interval = setInterval(() => void poll(), DAG_POLL_INTERVAL_MS);
    return () => {
      cancelled = true;
      clearInterval(interval);
    };
  }, [isOpen, dagRunning, dagPollTaskId, client, markDagTerminal]);

  const createStarterDag = async () => {
    try {
      const created = await client.createDagWorkflow({
        name: 'Starter DAG',
        description: 'Two-node starter workflow created from the Executive Center.',
        nodes: [
          { id: 'start', type: 'trigger', label: 'Start', position: { x: 40, y: 80 } },
          { id: 'finish', type: 'action', label: 'Finish', position: { x: 300, y: 80 } },
        ],
        edges: [{ id: 'e1', source: 'start', target: 'finish' }],
      });
      setDagDefinitions((prev) => [created, ...prev]);
      resetDagRunState();
      setActiveDagId(created.id);
      activeDagIdRef.current = created.id;
      applyDagDefinition(created);
      setDagError(null);
    } catch (err) {
      setDagError(
        err instanceof Error ? err.message : 'Failed to create the starter DAG'
      );
    }
  };

  // 7. Trigger workflow execution with a per-run abort controller
  const executeWorkflow = async (workflowId: string) => {
    workflowAborts.current.get(workflowId)?.abort();
    const controller = new AbortController();
    workflowAborts.current.set(workflowId, controller);

    setWorkflowStates((prev) => ({
      ...prev,
      [workflowId]: { status: 'running' },
    }));

    try {
      const res: WorkflowExecutionResponse = await client.executeWorkflow(
        workflowId,
        {},
        controller.signal
      );
      if (controller.signal.aborted) return;
      setWorkflowStates((prev) => ({
        ...prev,
        [workflowId]: {
          status: 'completed',
          summary: res.summary,
          timestamp: res.timestamp,
          data: res.data,
        },
      }));
      // Refresh vitals to reflect any state changes
      void fetchStatus();
    } catch (err) {
      if (controller.signal.aborted) {
        setWorkflowStates((prev) => ({
          ...prev,
          [workflowId]: { status: 'cancelled', error: 'Cancelled before the core responded.' },
        }));
      } else {
        setWorkflowStates((prev) => ({
          ...prev,
          [workflowId]: {
            status: 'failed',
            error: err instanceof Error ? err.message : 'Workflow execution failed',
          },
        }));
      }
    } finally {
      if (workflowAborts.current.get(workflowId) === controller) {
        workflowAborts.current.delete(workflowId);
      }
    }
  };

  const cancelWorkflow = (workflowId: string) => {
    workflowAborts.current.get(workflowId)?.abort();
    setWorkflowStates((prev) => ({
      ...prev,
      [workflowId]: { status: 'cancelled', error: 'Cancelled before the core responded.' },
    }));
  };

  // 7. Handle approval resolution inside HUD
  const handleResolveApproval = async (approvalId: string, decision: 'approved' | 'rejected') => {
    setApprovalsResolving((prev) => ({ ...prev, [approvalId]: true }));
    try {
      await client.resolveApproval(approvalId, decision);
      void fetchStatus();
    } catch (err) {
      console.error('Failed to resolve approval:', err);
    } finally {
      setApprovalsResolving((prev) => ({ ...prev, [approvalId]: false }));
    }
  };

  if (!isOpen) return null;

  return (
    <dialog
      ref={dialogRef}
      id="potaeto-executive-drawer"
      aria-label="Potaeto Executive Center"
      className="Drawer"
      onClick={handleDialogClick}
      onCancel={handleDialogCancel}
      onKeyDown={handleKeyDown}
      data-testid="task-workflow-drawer"
    >
      <nav
        className="Drawer-sheet overflow-y-auto flex flex-col w-full min-h-dvh bg-[var(--card)] text-[var(--foreground)]"
        ref={sheetRef}
        data-testid="drawer-sheet"
        aria-label="Executive Center Sheet"
      >
          {/*
            Header + tabs share one sticky block: on a phone the sheet is the
            only scroll container, so both rows must stay pinned or a reopened
            drawer can start scrolled past the tab bar.
          */}
          <div
            data-testid="drawer-sticky-header"
            className="sticky top-0 z-20 shrink-0 bg-[var(--card)]/95 backdrop-blur-md"
          >
          {/* Header with Safe Area Padding */}
          <div className="pt-[max(2.5rem,env(safe-area-inset-top,2.5rem))] pb-3.5 px-4 sm:px-6 border-b border-[var(--card-border)] flex items-center justify-between gap-3">
            <div className="space-y-0.5">
              <div className="flex items-center gap-2">
                <span className="text-xl">🥔</span>
                <h2 className="text-lg font-bold tracking-tight text-[var(--foreground)]">
                  Executive Center
                </h2>
                <span className="inline-flex items-center px-2 py-0.5 rounded-full text-xs font-semibold bg-emerald-100 text-emerald-800 dark:bg-emerald-950/60 dark:text-emerald-300">
                  <span className="w-1.5 h-1.5 rounded-full bg-emerald-500 mr-1.5 animate-pulse" />
                  Live
                </span>
              </div>
              <p className="text-xs text-[var(--muted)]">
                Autonomous Tasks, System Vitals & Executive Workflows
              </p>
            </div>
            {/* Accessible close button with autofocus */}
            <button
              id="drawer-close-btn"
              data-testid="drawer-close-btn"
              type="button"
              autoFocus
              onClick={onClose}
              aria-label="Close Executive Center"
              className="btn-ghost p-2 rounded-xl text-[var(--muted)] hover:text-[var(--foreground)] hover:bg-black/5 dark:hover:bg-white/5 transition-colors"
            >
              <svg className="w-5 h-5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M6 18L18 6M6 6l12 12" />
              </svg>
            </button>
          </div>

          {/* Tab Navigation */}
          <div
            data-testid="tab-list"
            role="tablist"
            className="grid grid-cols-2 gap-1 p-2 border-b border-[var(--card-border)] bg-[var(--card)] sm:flex sm:items-center sm:gap-0 sm:p-0 sm:px-4"
          >
            {TABS.map((tab) => (
              <button
                key={tab.key}
                type="button"
                role="tab"
                aria-selected={activeTab === tab.key}
                data-testid={`tab-${tab.key}`}
                onClick={() => setActiveTab(tab.key)}
                className={`w-full sm:w-auto py-2.5 px-2 sm:py-3 sm:px-3 text-xs sm:text-sm font-semibold border-b-2 text-center transition-all ${
                  tab.key === 'crons' ? 'col-span-2 sm:col-span-1' : ''
                } ${
                  activeTab === tab.key
                    ? 'border-potato-500 text-potato-600 dark:text-potato-400'
                    : 'border-transparent text-[var(--muted)] hover:text-[var(--foreground)]'
                }`}
              >
                {tab.label}
              </button>
            ))}
          </div>
          </div>

          {/* Single vertical scroll body with safe-area bottom padding */}
          <div className="flex-1 p-4 sm:p-5 pb-[max(2.5rem,env(safe-area-inset-bottom,2rem))] space-y-6">
            {activeTab === 'vitals' && (
              <VitalsTab
                monitorStatus={monitorStatus}
                tasks={tasks}
                tasksLoading={tasksLoading}
                tasksError={tasksError}
                telemetry={telemetry}
                loading={vitalsLoading}
                error={vitalsError}
                approvalsResolving={approvalsResolving}
                onRefresh={() => void fetchStatus()}
                onResolveApproval={handleResolveApproval}
                onOpenTask={setSelectedTask}
              />
            )}

            {activeTab === 'workflows' && (
              <WorkflowsTab
                workflows={workflows}
                states={workflowStates}
                loading={workflowsLoading}
                error={workflowsError}
                onExecute={(id) => void executeWorkflow(id)}
                onCancel={cancelWorkflow}
              />
            )}

            {activeTab === 'dag' && (
              <DagTab
                definitions={dagDefinitions}
                activeId={activeDagId}
                nodes={dagNodes}
                edges={dagEdges}
                selectedNode={selectedNode}
                task={dagTask}
                loading={dagLoading}
                error={dagError}
                running={dagRunning}
                onSelect={selectDag}
                onNodeClick={setSelectedNode}
                onNodeMove={handleNodeMove}
                onExecute={() => void runDag()}
                onSave={() => void createStarterDag()}
                onRefresh={() => void fetchDags()}
              />
            )}

            {activeTab === 'swarms' && (
              <SwarmsTab
                status={swarmStatus}
                loading={swarmLoading}
                error={swarmError}
                onRefresh={() => void fetchSwarmStatus()}
              />
            )}

            {activeTab === 'crons' && (
              <CronsTab
                jobs={jobs}
                runs={jobRuns}
                loading={jobsLoading}
                error={jobsError}
                onCreate={handleCreateJob}
                onUpdate={handleUpdateJob}
                onDelete={handleDeleteJob}
                onRun={handleRunJob}
                onLoadRuns={handleLoadJobRuns}
                onRefresh={() => void fetchJobs()}
                onPreview={handlePreviewSchedule}
                onNestedDialogChange={handleNestedDialogChange}
              />
            )}
          </div>

          <TaskDetailSheet
            isOpen={selectedTask !== null}
            taskId={selectedTask?.id ?? null}
            summary={selectedTask}
            client={client}
            onClose={() => setSelectedTask(null)}
            onChanged={() => void fetchStatus()}
            onNestedDialogChange={handleNestedDialogChange}
          />
        </nav>
    </dialog>
  );
}
