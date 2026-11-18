'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import { CoreClient } from '@/lib/core/client';
import type {
  ApprovalRequest,
  MonitorStatus,
  TaskSummary,
  TelemetryData,
  WorkflowExecutionResponse,
  WorkflowInfo,
} from '@/lib/core/types';
import { coreBaseUrl, useCore } from '@/components/providers/CoreProvider';
import type { WorkflowEdge, WorkflowNode } from '@/lib/workflow/types';
import { DagTab } from './tabs/DagTab';
import { SwarmsTab } from './tabs/SwarmsTab';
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
];

const DEFAULT_DAG_NODES: WorkflowNode[] = [
  {
    id: 'trigger_cron',
    type: 'trigger',
    label: '8AM Trigger',
    status: 'completed',
    position: { x: 30, y: 140 },
  },
  {
    id: 'sub_research',
    type: 'subagent',
    subagentRole: 'sub_research',
    label: 'arXiv Literature Drill',
    status: 'completed',
    position: { x: 250, y: 80 },
    config: { instruction: 'Fetch preprints for edge neuromorphic fusion' },
  },
  {
    id: 'gate_approval',
    type: 'approval_gate',
    label: 'Patch Gate',
    status: 'waiting_approval',
    position: { x: 470, y: 80 },
    config: { tool_name: 'write_workspace_file', path: 'firmware/filter.c' },
  },
  {
    id: 'sub_coder',
    type: 'subagent',
    subagentRole: 'sub_coder',
    label: 'AST Refactor',
    status: 'idle',
    position: { x: 690, y: 80 },
    config: { instruction: 'Apply C code optimizations' },
  },
  {
    id: 'sub_gardener',
    type: 'subagent',
    subagentRole: 'sub_gardener',
    label: 'Memory Consolidate',
    status: 'completed',
    position: { x: 250, y: 220 },
    config: { instruction: 'Prune and cluster duplicate memories' },
  },
  {
    id: 'sub_actuator',
    type: 'subagent',
    subagentRole: 'sub_actuator',
    label: 'RGB Pulse',
    status: 'running',
    position: { x: 470, y: 220 },
    config: { instruction: 'Set Arduino LED pattern' },
  },
];

const DEFAULT_DAG_EDGES: WorkflowEdge[] = [
  { id: 'e1', source: 'trigger_cron', target: 'sub_research', status: 'completed' },
  { id: 'e2', source: 'sub_research', target: 'gate_approval', status: 'waiting' },
  { id: 'e3', source: 'gate_approval', target: 'sub_coder', status: 'idle' },
  { id: 'e4', source: 'trigger_cron', target: 'sub_gardener', status: 'completed' },
  { id: 'e5', source: 'sub_gardener', target: 'sub_actuator', status: 'running' },
];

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
  const client = propClient || fallbackClient || new CoreClient({ baseUrl: coreBaseUrl() });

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

  const [workflowStates, setWorkflowStates] = useState<Record<string, ExecutionState>>({});
  const [workflows, setWorkflows] = useState<WorkflowInfo[]>([]);
  const [workflowsLoading, setWorkflowsLoading] = useState<boolean>(false);
  const [workflowsError, setWorkflowsError] = useState<string | null>(null);
  const workflowAborts = useRef<Map<string, AbortController>>(new Map());
  const [approvalsResolving, setApprovalsResolving] = useState<Record<string, boolean>>({});

  // Visual DAG State
  const [dagNodes, setDagNodes] = useState<WorkflowNode[]>(DEFAULT_DAG_NODES);
  const [dagEdges, setDagEdges] = useState<WorkflowEdge[]>(DEFAULT_DAG_EDGES);
  const [selectedNode, setSelectedNode] = useState<WorkflowNode | null>(null);
  const [dagRunning, setDagRunning] = useState<boolean>(false);

  const handleNodeMove = (nodeId: string, newPos: { x: number; y: number }) => {
    setDagNodes((prev) =>
      prev.map((n) => (n.id === nodeId ? { ...n, position: newPos } : n))
    );
  };

  const handleSimulateDagRun = () => {
    setDagRunning(true);
    setDagNodes((prev) =>
      prev.map((n) => ({ ...n, status: n.id === 'trigger_cron' ? 'completed' : 'running' }))
    );
    setTimeout(() => {
      setDagNodes((prev) =>
        prev.map((n) => ({
          ...n,
          status: n.id === 'gate_approval' ? 'waiting_approval' : 'completed',
        }))
      );
      setDagRunning(false);
    }, 1200);
  };

  // 1. Fetch monitor status, telemetry, and the real background task list
  const fetchStatus = useCallback(async () => {
    try {
      const [statusRes, telemetryRes, tasksRes] = await Promise.allSettled([
        client.getMonitorStatus(),
        client.getTelemetry(),
        client.listTasks('running', 20),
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

  // 3. Close on backdrop tap (click inside dialog but outside sheet)
  const handleDialogClick = (e: React.MouseEvent<HTMLDialogElement>) => {
    if (sheetRef.current && !sheetRef.current.contains(e.target as Node)) {
      onClose();
    }
  };

  // 4. Close on Escape
  const handleDialogCancel = (e: React.SyntheticEvent) => {
    e.preventDefault();
    onClose();
  };

  const handleKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === 'Escape') {
      e.preventDefault();
      onClose();
    }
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

  // 6. Trigger workflow execution with a per-run abort controller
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
          {/* Header with Safe Area Padding */}
          <div className="pt-[max(2.5rem,env(safe-area-inset-top,2.5rem))] pb-3.5 px-4 sm:px-6 border-b border-[var(--card-border)] bg-[var(--card)]/95 backdrop-blur-md sticky top-0 z-10 flex items-center justify-between gap-3">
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
                  activeTab === tab.key
                    ? 'border-potato-500 text-potato-600 dark:text-potato-400'
                    : 'border-transparent text-[var(--muted)] hover:text-[var(--foreground)]'
                }`}
              >
                {tab.label}
              </button>
            ))}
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
                definitions={[]}
                activeId={null}
                nodes={dagNodes}
                edges={dagEdges}
                selectedNode={selectedNode}
                loading={false}
                error={null}
                running={dagRunning}
                onSelect={() => undefined}
                onNodeClick={setSelectedNode}
                onNodeMove={handleNodeMove}
                onExecute={handleSimulateDagRun}
                onSave={() => undefined}
                onRefresh={() => undefined}
              />
            )}

            {activeTab === 'swarms' && (
              <SwarmsTab
                status={null}
                loading={false}
                error={null}
                onRefresh={() => undefined}
              />
            )}
          </div>
        </nav>
    </dialog>
  );
}
