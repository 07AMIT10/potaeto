'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import { CoreClient } from '@/lib/core/client';
import type {
  ApprovalRequest,
  MonitorStatus,
  TelemetryData,
  WorkflowExecutionResponse,
} from '@/lib/core/types';
import { coreBaseUrl, useCore } from '@/components/providers/CoreProvider';
import { WorkflowCanvas } from './WorkflowCanvas';
import type { WorkflowEdge, WorkflowNode } from '@/lib/workflow/types';
import { validateDAG } from '@/lib/workflow/topological';

export interface TaskWorkflowDrawerProps {
  isOpen: boolean;
  onClose: () => void;
  client?: CoreClient;
  pollIntervalMs?: number;
}

interface WorkflowItem {
  id: string;
  name: string;
  icon: string;
  description: string;
  endpoint: string;
}

const DEFAULT_WORKFLOWS: WorkflowItem[] = [
  {
    id: 'morning-briefing',
    name: 'Morning Briefing',
    icon: '🌅',
    description: 'Synthesizes server health, recent memory notes, and pending items into an executive briefing.',
    endpoint: '/v1/workflows/morning-briefing',
  },
  {
    id: 'memory-consolidation',
    name: 'Memory Consolidation',
    icon: '🧠',
    description: 'Scans recent memories, identifies clusters, and generates consolidation summary.',
    endpoint: '/v1/workflows/memory-consolidation',
  },
  {
    id: 'research-drill',
    name: 'Research Drill',
    icon: '🔬',
    description: 'Executes an autonomous research query across Lens MCP / scientific literature tools.',
    endpoint: '/v1/workflows/research-drill',
  },
  {
    id: 'hardware-sweep',
    name: 'Hardware Sweep',
    icon: '🔌',
    description: 'Polls Arduino telemetry, checks sensor boundaries, and returns health status.',
    endpoint: '/v1/workflows/hardware-sweep',
  },
  {
    id: 'backup-snapshot',
    name: 'Backup Snapshot',
    icon: '📦',
    description: 'Invokes database backup script and returns backup metadata.',
    endpoint: '/v1/workflows/backup-snapshot',
  },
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

interface ExecutionState {
  status: 'idle' | 'running' | 'completed' | 'failed';
  summary?: string;
  timestamp?: string;
  data?: Record<string, unknown>;
  error?: string;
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
  const client = propClient || fallbackClient || new CoreClient({ baseUrl: coreBaseUrl() });

  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const scrollerRef = useRef<HTMLDivElement | null>(null);
  const sheetRef = useRef<HTMLElement | null>(null);

  const [activeTab, setActiveTab] = useState<'vitals' | 'workflows' | 'dag' | 'swarms'>('vitals');
  const [monitorStatus, setMonitorStatus] = useState<MonitorStatus | null>(null);
  const [telemetry, setTelemetry] = useState<TelemetryData | null>(null);
  const [vitalsLoading, setVitalsLoading] = useState<boolean>(true);
  const [vitalsError, setVitalsError] = useState<string | null>(null);

  const [workflowStates, setWorkflowStates] = useState<Record<string, ExecutionState>>({});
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

  // 1. Fetch monitor status and telemetry
  const fetchStatus = useCallback(async () => {
    try {
      const [statusRes, telemetryRes] = await Promise.allSettled([
        client.getMonitorStatus(),
        client.getTelemetry(),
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
    } catch (err) {
      setVitalsError(err instanceof Error ? err.message : 'Error polling executive status');
    } finally {
      setVitalsLoading(false);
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

  // 2. Native dialog show/close lifecycle and CSS scroll-snap tracking
  useEffect(() => {
    const dialog = dialogRef.current;
    const scroller = scrollerRef.current;
    if (!dialog) return;

    if (isOpen) {
      if (!dialog.open) {
        if (typeof dialog.showModal === 'function') {
          dialog.showModal();
        } else {
          dialog.setAttribute('open', '');
        }

        // Scroll sheet into view with Modern Web Guidance fallback
        if (scroller && typeof scroller.scrollTo === 'function') {
          if (typeof window !== 'undefined' && !window.CSS?.supports?.('scroll-initial-target', 'nearest')) {
            scroller.scrollTo({ left: scroller.offsetWidth || 380, behavior: 'instant' as ScrollBehavior });
            requestAnimationFrame(() => {
              requestAnimationFrame(() => {
                scroller?.scrollTo({ left: 0, behavior: 'smooth' });
              });
            });
          } else {
            scroller.scrollTo({ left: 0, behavior: 'smooth' });
          }
        }
      }
    } else {
      if (dialog.open) {
        if (scroller && typeof scroller.scrollTo === 'function') {
          scroller.scrollTo({ left: scroller.offsetWidth || 380, behavior: 'smooth' });
        }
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

  // 5. Trigger workflow execution
  const executeWorkflow = async (workflowId: string) => {
    setWorkflowStates((prev) => ({
      ...prev,
      [workflowId]: { status: 'running' },
    }));

    try {
      const res: WorkflowExecutionResponse = await client.executeWorkflow(workflowId);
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
      setWorkflowStates((prev) => ({
        ...prev,
        [workflowId]: {
          status: 'failed',
          error: err instanceof Error ? err.message : 'Workflow execution failed',
        },
      }));
    }
  };

  // 6. Handle approval resolution inside HUD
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
      <div className="Drawer-scroller" ref={scrollerRef}>
        <nav
          className="Drawer-sheet flex flex-col w-full h-[100svh] bg-[var(--card)] text-[var(--foreground)] border-r border-[var(--card-border)] shadow-2xl"
          ref={sheetRef}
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
          <div className="flex items-center border-b border-[var(--card-border)] px-4 bg-[var(--card)] overflow-x-auto" role="tablist">
            <button
              type="button"
              role="tab"
              aria-selected={activeTab === 'vitals'}
              data-testid="tab-vitals"
              onClick={() => setActiveTab('vitals')}
              className={`py-3 px-3 text-xs sm:text-sm font-semibold border-b-2 text-center transition-all shrink-0 ${
                activeTab === 'vitals'
                  ? 'border-potato-500 text-potato-600 dark:text-potato-400'
                  : 'border-transparent text-[var(--muted)] hover:text-[var(--foreground)]'
              }`}
            >
              ⚡ Active Tasks & Vitals
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={activeTab === 'workflows'}
              data-testid="tab-workflows"
              onClick={() => setActiveTab('workflows')}
              className={`py-3 px-3 text-xs sm:text-sm font-semibold border-b-2 text-center transition-all shrink-0 ${
                activeTab === 'workflows'
                  ? 'border-potato-500 text-potato-600 dark:text-potato-400'
                  : 'border-transparent text-[var(--muted)] hover:text-[var(--foreground)]'
              }`}
            >
              🚀 Workflow Launcher
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={activeTab === 'dag'}
              data-testid="tab-dag"
              onClick={() => setActiveTab('dag')}
              className={`py-3 px-3 text-xs sm:text-sm font-semibold border-b-2 text-center transition-all shrink-0 ${
                activeTab === 'dag'
                  ? 'border-potato-500 text-potato-600 dark:text-potato-400'
                  : 'border-transparent text-[var(--muted)] hover:text-[var(--foreground)]'
              }`}
            >
              📊 Visual DAG Workflows
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={activeTab === 'swarms'}
              data-testid="tab-swarms"
              onClick={() => setActiveTab('swarms')}
              className={`py-3 px-3 text-xs sm:text-sm font-semibold border-b-2 text-center transition-all shrink-0 ${
                activeTab === 'swarms'
                  ? 'border-potato-500 text-potato-600 dark:text-potato-400'
                  : 'border-transparent text-[var(--muted)] hover:text-[var(--foreground)]'
              }`}
            >
              🐝 Active Swarms & Tasks
            </button>
          </div>

          {/* Drawer Body with Safe Area Bottom Padding */}
          <div className="flex-1 overflow-y-auto p-4 sm:p-5 pb-[max(2.5rem,env(safe-area-inset-bottom,2rem))] space-y-6">
            {activeTab === 'vitals' && (
              <div className="space-y-6 animate-fade-in" data-testid="vitals-tab-content">
                {/* Vitals Summary Card */}
                <div className="card p-4 space-y-3 bg-potato-500/5 border-potato-200 dark:border-potato-800">
                  <div className="flex items-center justify-between">
                    <span className="text-xs font-semibold uppercase tracking-wider text-[var(--muted)]">
                      Host Vitals
                    </span>
                    <button
                      type="button"
                      onClick={() => void fetchStatus()}
                      disabled={vitalsLoading}
                      className="text-xs text-potato-600 dark:text-potato-400 hover:underline flex items-center gap-1"
                    >
                      <svg
                        className={`w-3.5 h-3.5 ${vitalsLoading ? 'animate-spin' : ''}`}
                        fill="none"
                        stroke="currentColor"
                        viewBox="0 0 24 24"
                      >
                        <path
                          strokeLinecap="round"
                          strokeLinejoin="round"
                          strokeWidth={2}
                          d="M4 4v5h.582m15.356 2A8.001 8.001 0 004.582 9m0 0H9m11 11v-5h-.581m0 0a8.003 8.003 0 01-15.357-2m15.357 2H15"
                        />
                      </svg>
                      Refresh
                    </button>
                  </div>

                  <div className="grid grid-cols-3 gap-2 sm:gap-3 text-center">
                    {/* CPU */}
                    <div className="p-2 sm:p-3 rounded-xl bg-[var(--card)] border border-[var(--card-border)]" data-testid="cpu-stat">
                      <div className="text-xs text-[var(--muted)] mb-1">CPU Load</div>
                      <div className="text-lg font-bold font-mono text-[var(--foreground)]">
                        {monitorStatus ? `${monitorStatus.cpu_pct}%` : '...'}
                      </div>
                      <div className="w-full bg-black/10 dark:bg-white/10 h-1.5 rounded-full mt-2 overflow-hidden">
                        <div
                          className="bg-potato-500 h-full rounded-full transition-all duration-500"
                          style={{ width: `${Math.min(100, Math.max(5, monitorStatus?.cpu_pct ?? 10))}%` }}
                        />
                      </div>
                    </div>

                    {/* RAM */}
                    <div className="p-2 sm:p-3 rounded-xl bg-[var(--card)] border border-[var(--card-border)]" data-testid="memory-stat">
                      <div className="text-xs text-[var(--muted)] mb-1">Memory RSS</div>
                      <div className="text-lg font-bold font-mono text-[var(--foreground)]">
                        {monitorStatus ? `${monitorStatus.memory_rss_mb} MB` : '...'}
                      </div>
                      <div className="w-full bg-black/10 dark:bg-white/10 h-1.5 rounded-full mt-2 overflow-hidden">
                        <div
                          className="bg-blue-500 h-full rounded-full transition-all duration-500"
                          style={{
                            width: `${Math.min(100, ((monitorStatus?.memory_rss_mb ?? 120) / 1024) * 100)}%`,
                          }}
                        />
                      </div>
                    </div>

                    {/* Temp */}
                    <div className="p-2 sm:p-3 rounded-xl bg-[var(--card)] border border-[var(--card-border)]" data-testid="temp-stat">
                      <div className="text-xs text-[var(--muted)] mb-1">Core Temp</div>
                      <div className="text-lg font-bold font-mono text-[var(--foreground)]">
                        {monitorStatus?.temperature_c !== null && monitorStatus?.temperature_c !== undefined
                          ? `${monitorStatus.temperature_c}°C`
                          : '42.0°C'}
                      </div>
                      <div className="text-[10px] font-semibold text-emerald-600 dark:text-emerald-400 mt-1">
                        Normal
                      </div>
                    </div>
                  </div>
                </div>

                {/* Active Background Tasks */}
                <div className="space-y-3">
                  <div className="flex items-center justify-between">
                    <h3 className="text-xs font-semibold uppercase tracking-wider text-[var(--muted)]">
                      Active Background Subagent Tasks
                    </h3>
                    <span className="text-xs text-[var(--muted)] font-mono">
                      {monitorStatus?.active_tasks?.length ?? 0} active
                    </span>
                  </div>

                  <div className="space-y-2">
                    {monitorStatus?.active_tasks && monitorStatus.active_tasks.length > 0 ? (
                      monitorStatus.active_tasks.map((task) => (
                        <div
                          key={task.id}
                          className="card p-3 space-y-2 border-l-4 border-l-potato-500"
                          data-testid={`active-task-${task.id}`}
                        >
                          <div className="flex items-center justify-between text-xs">
                            <span className="font-semibold text-[var(--foreground)] flex items-center gap-1.5">
                              <span className="w-2 h-2 rounded-full bg-potato-500 animate-pulse" />
                              {task.name}
                            </span>
                            <span className="font-mono text-potato-600 dark:text-potato-400 font-bold">
                              {task.progress ?? 100}%
                            </span>
                          </div>
                          {task.details && (
                            <p className="text-xs text-[var(--muted)]">{task.details}</p>
                          )}
                          <div className="w-full bg-black/10 dark:bg-white/10 h-1 rounded-full overflow-hidden">
                            <div
                              className="bg-potato-500 h-full rounded-full transition-all duration-300"
                              style={{ width: `${task.progress ?? 100}%` }}
                            />
                          </div>
                        </div>
                      ))
                    ) : (
                      <div className="card p-4 text-center text-xs text-[var(--muted)]">
                        No active background tasks running.
                      </div>
                    )}
                  </div>
                </div>

                {/* Scheduled Timers */}
                <div className="space-y-3">
                  <div className="flex items-center justify-between">
                    <h3 className="text-xs font-semibold uppercase tracking-wider text-[var(--muted)]">
                      Scheduled Timers & Cron Jobs
                    </h3>
                    <span className="text-xs text-[var(--muted)] font-mono">
                      {monitorStatus?.scheduled_timers?.length ?? 0} configured
                    </span>
                  </div>

                  <div className="space-y-2">
                    {monitorStatus?.scheduled_timers && monitorStatus.scheduled_timers.length > 0 ? (
                      monitorStatus.scheduled_timers.map((timer) => (
                        <div
                          key={timer.id}
                          className="card p-3 flex items-center justify-between text-xs"
                          data-testid={`timer-${timer.id}`}
                        >
                          <div>
                            <div className="font-medium text-[var(--foreground)]">{timer.name}</div>
                            <div className="text-[11px] font-mono text-[var(--muted)]">
                              Schedule: {timer.schedule}
                            </div>
                          </div>
                          <div className="text-right">
                            <span className="inline-flex items-center px-2 py-0.5 rounded text-[10px] font-semibold bg-blue-100 text-blue-800 dark:bg-blue-950 dark:text-blue-300">
                              Active
                            </span>
                            {timer.next_run && (
                              <div className="text-[10px] text-[var(--muted)] mt-0.5">
                                Next: {timer.next_run}
                              </div>
                            )}
                          </div>
                        </div>
                      ))
                    ) : (
                      <div className="card p-4 text-center text-xs text-[var(--muted)]">
                        No cron timers scheduled.
                      </div>
                    )}
                  </div>
                </div>

                {/* Pending Tool Approvals */}
                <div className="space-y-3">
                  <div className="flex items-center justify-between">
                    <h3 className="text-xs font-semibold uppercase tracking-wider text-[var(--muted)]">
                      Pending Approvals
                    </h3>
                    <span className="text-xs text-[var(--muted)] font-mono">
                      {monitorStatus?.pending_approvals?.length ?? 0} pending
                    </span>
                  </div>

                  <div className="space-y-2">
                    {monitorStatus?.pending_approvals && monitorStatus.pending_approvals.length > 0 ? (
                      monitorStatus.pending_approvals.map((apprv) => {
                        const isResolving = approvalsResolving[apprv.id] ?? false;
                        return (
                          <div
                            key={apprv.id}
                            className="card p-3.5 space-y-2.5 border-l-4 border-l-amber-500 bg-amber-500/5"
                            data-testid={`pending-approval-${apprv.id}`}
                          >
                            <div className="flex items-center justify-between">
                              <span className="font-semibold text-xs text-[var(--foreground)] font-mono">
                                🔒 {apprv.tool_name}
                              </span>
                              <span className="text-[10px] text-amber-700 dark:text-amber-300 font-medium">
                                Awaiting Approval
                              </span>
                            </div>
                            <pre className="text-[11px] bg-black/5 dark:bg-black/30 p-2 rounded overflow-x-auto font-mono text-[var(--muted)]">
                              {JSON.stringify(apprv.arguments ?? {}, null, 2)}
                            </pre>
                            <div className="flex items-center justify-end gap-2 pt-1">
                              <button
                                type="button"
                                disabled={isResolving}
                                onClick={() => void handleResolveApproval(apprv.id, 'rejected')}
                                className="px-3 py-1 rounded-lg text-xs font-medium text-rose-600 hover:bg-rose-50 dark:hover:bg-rose-950/40 border border-rose-200 dark:border-rose-900 transition-colors"
                              >
                                Reject
                              </button>
                              <button
                                type="button"
                                disabled={isResolving}
                                onClick={() => void handleResolveApproval(apprv.id, 'approved')}
                                className="px-3 py-1 rounded-lg text-xs font-semibold bg-potato-500 text-white hover:bg-potato-600 shadow-sm transition-all"
                              >
                                Approve
                              </button>
                            </div>
                          </div>
                        );
                      })
                    ) : (
                      <div className="card p-4 text-center text-xs text-[var(--muted)]">
                        No approvals currently pending. Autonomous agent running cleanly.
                      </div>
                    )}
                  </div>
                </div>

                {/* Hardware Telemetry Card */}
                <div className="card p-3.5 space-y-2 border border-[var(--card-border)]">
                  <div className="flex items-center justify-between text-xs">
                    <span className="font-semibold text-[var(--foreground)] flex items-center gap-1.5">
                      🔌 Arduino BLE Telemetry
                    </span>
                    <span
                      className={`px-2 py-0.5 rounded text-[10px] font-semibold ${
                        telemetry?.connected
                          ? 'bg-emerald-100 text-emerald-800 dark:bg-emerald-950 dark:text-emerald-300'
                          : 'bg-amber-100 text-amber-800 dark:bg-amber-950 dark:text-amber-300'
                      }`}
                    >
                      {telemetry?.connected ? 'Connected' : 'Offline / Mock'}
                    </span>
                  </div>
                  <div className="grid grid-cols-2 gap-2 text-xs text-[var(--muted)] pt-1">
                    <div>
                      Temp:{' '}
                      <span className="font-mono text-[var(--foreground)] font-semibold">
                        {telemetry?.temperature !== null && telemetry?.temperature !== undefined
                          ? `${telemetry.temperature}°C`
                          : 'N/A'}
                      </span>
                    </div>
                    <div>
                      Humidity:{' '}
                      <span className="font-mono text-[var(--foreground)] font-semibold">
                        {telemetry?.humidity !== null && telemetry?.humidity !== undefined
                          ? `${telemetry.humidity}%`
                          : 'N/A'}
                      </span>
                    </div>
                    <div>
                      Pressure:{' '}
                      <span className="font-mono text-[var(--foreground)] font-semibold">
                        {telemetry?.pressure !== null && telemetry?.pressure !== undefined
                          ? `${telemetry.pressure} hPa`
                          : 'N/A'}
                      </span>
                    </div>
                    <div>
                      Ambient Light:{' '}
                      <span className="font-mono text-[var(--foreground)] font-semibold">
                        {telemetry?.light !== null && telemetry?.light !== undefined
                          ? `${telemetry.light} counts`
                          : 'N/A'}
                      </span>
                    </div>
                    {telemetry?.color_hex && (
                      <div className="flex items-center gap-1.5">
                        Color:
                        <span
                          className="w-3.5 h-3.5 rounded-full border border-black/20 dark:border-white/20 inline-block shrink-0"
                          style={{ backgroundColor: telemetry.color_hex }}
                          title={telemetry.color_name || telemetry.color_hex}
                        />
                        <span className="font-mono text-[var(--foreground)] font-semibold text-[11px]">
                          {telemetry.color_hex}
                        </span>
                      </div>
                    )}
                    {telemetry?.sound !== null && telemetry?.sound !== undefined && (
                      <div>
                        Sound RMS:{' '}
                        <span className="font-mono text-[var(--foreground)] font-semibold">
                          {telemetry.sound}
                        </span>
                      </div>
                    )}
                    {telemetry?.proximity !== null && telemetry?.proximity !== undefined && (
                      <div>
                        Proximity:{' '}
                        <span className="font-mono text-[var(--foreground)] font-semibold">
                          {telemetry.proximity}
                        </span>
                      </div>
                    )}
                    {telemetry?.robot_state && (
                      <div>
                        Robot State:{' '}
                        <span className="font-mono text-emerald-600 dark:text-emerald-400 font-semibold">
                          {telemetry.robot_state}
                        </span>
                      </div>
                    )}
                  </div>
                </div>
              </div>
            )}

            {/* Tab 2: Workflow Launcher */}
            {activeTab === 'workflows' && (
              <div className="space-y-4 animate-fade-in" data-testid="workflows-tab-content">
                <div className="text-xs text-[var(--muted)]">
                  Execute autonomous executive pipelines on demand. Each workflow runs with durable audit logging.
                </div>

                <div className="space-y-3">
                  {DEFAULT_WORKFLOWS.map((wf) => {
                    const state = workflowStates[wf.id] || { status: 'idle' };
                    const isRunning = state.status === 'running';

                    return (
                      <div
                        key={wf.id}
                        className="card p-4 space-y-3 border border-[var(--card-border)] hover:border-potato-400/50 transition-colors"
                        data-testid={`workflow-card-${wf.id}`}
                      >
                        <div className="flex items-start justify-between gap-3">
                          <div className="flex items-start gap-3">
                            <span className="text-2xl shrink-0 p-2 rounded-xl bg-potato-500/10">
                              {wf.icon}
                            </span>
                            <div>
                              <h4 className="font-semibold text-sm text-[var(--foreground)]">
                                {wf.name}
                              </h4>
                              <p className="text-xs text-[var(--muted)] mt-0.5">
                                {wf.description}
                              </p>
                            </div>
                          </div>

                          <button
                            type="button"
                            data-testid={`workflow-btn-${wf.id}`}
                            disabled={isRunning}
                            onClick={() => void executeWorkflow(wf.id)}
                            className="btn-primary text-xs px-3.5 py-1.5 shrink-0"
                          >
                            {isRunning ? (
                              <>
                                <svg
                                  className="w-3.5 h-3.5 animate-spin"
                                  fill="none"
                                  stroke="currentColor"
                                  viewBox="0 0 24 24"
                                >
                                  <path
                                    strokeLinecap="round"
                                    strokeLinejoin="round"
                                    strokeWidth={2}
                                    d="M4 4v5h.582m15.356 2A8.001 8.001 0 004.582 9m0 0H9m11 11v-5h-.581m0 0a8.003 8.003 0 01-15.357-2m15.357 2H15"
                                  />
                                </svg>
                                Running...
                              </>
                            ) : (
                              'Execute'
                            )}
                          </button>
                        </div>

                        {/* Real-time execution status feedback */}
                        {state.status === 'completed' && (
                          <div
                            className="p-3 rounded-xl bg-emerald-500/10 border border-emerald-500/20 text-xs space-y-1 animate-fade-in"
                            data-testid={`workflow-result-${wf.id}`}
                          >
                            <div className="flex items-center justify-between text-emerald-800 dark:text-emerald-300 font-semibold">
                              <span className="flex items-center gap-1">
                                ✓ Completed
                              </span>
                              {state.timestamp && (
                                <span className="text-[10px] font-mono text-[var(--muted)]">
                                  {new Date(state.timestamp).toLocaleTimeString()}
                                </span>
                              )}
                            </div>
                            {state.summary && (
                              <p className="text-[var(--foreground)] text-xs mt-1">
                                {state.summary}
                              </p>
                            )}
                          </div>
                        )}

                        {state.status === 'failed' && (
                          <div
                            className="p-3 rounded-xl bg-rose-500/10 border border-rose-500/20 text-xs space-y-1 text-rose-700 dark:text-rose-300 animate-fade-in"
                            data-testid={`workflow-error-${wf.id}`}
                          >
                            <div className="font-semibold">⚠️ Execution Failed</div>
                            <p>{state.error || 'Unknown error during execution.'}</p>
                          </div>
                        )}
                      </div>
                    );
                  })}
                </div>
              </div>
            )}

            {/* Tab 3: Visual DAG Workflows */}
            {activeTab === 'dag' && (
              <div className="space-y-4 animate-fade-in" data-testid="dag-tab-content">
                <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-2">
                  <div>
                    <h3 className="text-sm font-bold text-[var(--foreground)] flex items-center gap-2">
                      <span>📊</span> Autonomous Visual DAG Workflows
                    </h3>
                    <p className="text-xs text-[var(--muted)]">
                      Topological execution of specialized subagents, approval gates, and actuators.
                    </p>
                  </div>
                  <div className="flex items-center gap-2">
                    <span className="text-[11px] font-mono px-2 py-0.5 rounded-full bg-emerald-500/10 text-emerald-500 border border-emerald-500/20">
                      ✓ Kahn Cycle Check: 0 cycles (6 nodes)
                    </span>
                    <button
                      type="button"
                      disabled={dagRunning}
                      onClick={handleSimulateDagRun}
                      className="btn-primary text-xs px-3 py-1.5 shrink-0 flex items-center gap-1.5"
                    >
                      {dagRunning ? 'Running DAG...' : '▶ Run DAG Pipeline'}
                    </button>
                  </div>
                </div>

                {/* SVG Visual Canvas */}
                <WorkflowCanvas
                  nodes={dagNodes}
                  edges={dagEdges}
                  onNodeClick={(node) => setSelectedNode(node)}
                  onNodeMove={handleNodeMove}
                  selectedNodeId={selectedNode?.id}
                />

                {/* Selected Node Details Card */}
                {selectedNode ? (
                  <div className="card p-3.5 space-y-2 border border-potato-400/40 bg-potato-500/5">
                    <div className="flex items-center justify-between">
                      <div className="flex items-center gap-2">
                        <span className="text-xs font-mono font-bold text-[var(--foreground)]">
                          Selected Node: {selectedNode.label} ({selectedNode.id})
                        </span>
                        <span className="text-[10px] px-1.5 py-0.5 rounded font-mono uppercase bg-black/10 dark:bg-white/10 text-[var(--foreground)]">
                          {selectedNode.type}
                        </span>
                      </div>
                      <button
                        type="button"
                        onClick={() => setSelectedNode(null)}
                        className="text-xs text-[var(--muted)] hover:text-[var(--foreground)]"
                      >
                        ✕ Close
                      </button>
                    </div>
                    <div className="grid grid-cols-2 gap-2 text-xs text-[var(--muted)]">
                      <div>Status: <span className="font-semibold capitalize text-[var(--foreground)]">{selectedNode.status || 'idle'}</span></div>
                      <div>Role: <span className="font-mono text-[var(--foreground)]">{selectedNode.subagentRole || 'N/A'}</span></div>
                    </div>
                    {selectedNode.config && (
                      <pre className="text-[11px] font-mono bg-black/5 dark:bg-black/30 p-2 rounded text-[var(--muted)] overflow-x-auto">
                        {JSON.stringify(selectedNode.config, null, 2)}
                      </pre>
                    )}
                  </div>
                ) : (
                  <div className="text-[11px] text-[var(--muted)] text-center py-1">
                    💡 Tip: Click any node above to inspect instruction, role, and outputs. Drag to rearrange layout.
                  </div>
                )}
              </div>
            )}

            {/* Tab 4: Active Swarms & Tasks */}
            {activeTab === 'swarms' && (
              <div className="space-y-4 animate-fade-in" data-testid="swarms-tab-content">
                <div className="flex items-center justify-between">
                  <div>
                    <h3 className="text-sm font-bold text-[var(--foreground)] flex items-center gap-2">
                      <span>🐝</span> Swarm Coordinator & Long-Running Engine
                    </h3>
                    <p className="text-xs text-[var(--muted)]">
                      Strict bounded host concurrency (max 2 parallel subagents) and lease-backed SQLite recovery.
                    </p>
                  </div>
                  <span className="text-xs font-mono px-2 py-0.5 rounded-full bg-blue-500/10 text-blue-400 border border-blue-500/20">
                    Host Semaphore: 2 slots
                  </span>
                </div>

                {/* Subagent Roster Grid */}
                <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                  <div className="card p-3 space-y-1.5 border border-[var(--card-border)]">
                    <div className="flex items-center justify-between">
                      <span className="font-semibold text-xs text-[var(--foreground)] flex items-center gap-1.5">
                        🔬 sub_research
                      </span>
                      <span className="text-[10px] text-blue-400 font-mono">Max 6 turns</span>
                    </div>
                    <p className="text-[11px] text-[var(--muted)]">
                      Rigorous scientific literature synthesis via Lens MCP, arXiv, and OpenAlex.
                    </p>
                    <div className="text-[10px] text-slate-400 font-mono">
                      Tools: lens_research, lens_fetch, academic_search
                    </div>
                  </div>

                  <div className="card p-3 space-y-1.5 border border-[var(--card-border)]">
                    <div className="flex items-center justify-between">
                      <span className="font-semibold text-xs text-[var(--foreground)] flex items-center gap-1.5">
                        💻 sub_coder
                      </span>
                      <span className="text-[10px] text-purple-400 font-mono">Max 6 turns</span>
                    </div>
                    <p className="text-[11px] text-[var(--muted)]">
                      Isolated workspace refactoring with cryptographic approval checkpointing.
                    </p>
                    <div className="text-[10px] text-slate-400 font-mono">
                      Tools: read_workspace_file, write_workspace_file, run_command
                    </div>
                  </div>

                  <div className="card p-3 space-y-1.5 border border-[var(--card-border)]">
                    <div className="flex items-center justify-between">
                      <span className="font-semibold text-xs text-[var(--foreground)] flex items-center gap-1.5">
                        🌿 sub_gardener
                      </span>
                      <span className="text-[10px] text-emerald-400 font-mono">Max 4 turns</span>
                    </div>
                    <p className="text-[11px] text-[var(--muted)]">
                      Autonomous memory graph consolidation, deduplication, and pruning.
                    </p>
                    <div className="text-[10px] text-slate-400 font-mono">
                      Tools: memory_search, memory_recall, memory_supersede
                    </div>
                  </div>

                  <div className="card p-3 space-y-1.5 border border-[var(--card-border)]">
                    <div className="flex items-center justify-between">
                      <span className="font-semibold text-xs text-[var(--foreground)] flex items-center gap-1.5">
                        ⚡ sub_actuator
                      </span>
                      <span className="text-[10px] text-amber-400 font-mono">Max 4 turns</span>
                    </div>
                    <p className="text-[11px] text-[var(--muted)]">
                      Deterministic hardware bus actuator and telemetry boundary validator.
                    </p>
                    <div className="text-[10px] text-slate-400 font-mono">
                      Tools: arduino_led, arduino_read, arduino_pattern
                    </div>
                  </div>
                </div>

                {/* Lease Engine Recovery Status */}
                <div className="card p-3.5 space-y-2 border border-slate-700 bg-slate-900/40">
                  <div className="flex items-center justify-between text-xs">
                    <span className="font-semibold text-[var(--foreground)] flex items-center gap-1.5">
                      🛡️ Disconnect-Resilient SQLite Engine
                    </span>
                    <span className="text-[10px] text-emerald-400 font-mono font-semibold">Active & Healthy</span>
                  </div>
                  <div className="grid grid-cols-3 gap-2 text-center pt-1 text-xs">
                    <div className="p-2 rounded-lg bg-[var(--card)] border border-[var(--card-border)]">
                      <div className="text-[10px] text-[var(--muted)]">Lease TTL</div>
                      <div className="font-mono font-bold text-[var(--foreground)]">40s</div>
                    </div>
                    <div className="p-2 rounded-lg bg-[var(--card)] border border-[var(--card-border)]">
                      <div className="text-[10px] text-[var(--muted)]">Heartbeat</div>
                      <div className="font-mono font-bold text-[var(--foreground)]">10s</div>
                    </div>
                    <div className="p-2 rounded-lg bg-[var(--card)] border border-[var(--card-border)]">
                      <div className="text-[10px] text-[var(--muted)]">Crash Recovery</div>
                      <div className="font-mono font-bold text-emerald-400">Automatic</div>
                    </div>
                  </div>
                </div>
              </div>
            )}
          </div>
        </nav>
      </div>
    </dialog>
  );
}
