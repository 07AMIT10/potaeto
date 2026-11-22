'use client';

import { useMemo } from 'react';
import type { DagWorkflowDefinition, TaskRun } from '@/lib/core/types';
import type { WorkflowEdge, WorkflowNode } from '@/lib/workflow/types';
import { normalizeDagEdges, normalizeDagNodes } from '@/lib/workflow/layout';
import { validateDAG } from '@/lib/workflow/topological';
import { WorkflowCanvas } from '../WorkflowCanvas';

export interface DagTabProps {
  definitions: DagWorkflowDefinition[];
  activeId: string | null;
  nodes: WorkflowNode[];
  edges: WorkflowEdge[];
  selectedNode: WorkflowNode | null;
  task?: TaskRun | null;
  loading: boolean;
  error: string | null;
  running: boolean;
  onSelect: (id: string) => void;
  onNodeClick: (node: WorkflowNode) => void;
  onNodeMove: (nodeId: string, newPos: { x: number; y: number }) => void;
  onExecute: () => void;
  onSave: () => void;
  onRefresh: () => void;
}

export function DagTab({
  definitions,
  activeId,
  nodes,
  edges,
  selectedNode,
  task,
  loading,
  error,
  running,
  onSelect,
  onNodeClick,
  onNodeMove,
  onExecute,
  onSave,
  onRefresh,
}: DagTabProps) {
  const validation = validateDAG(nodes, edges);
  const activeDefinition = definitions.find((definition) => definition.id === activeId) ?? null;

  // The canvas is also rendered directly (tests, future entry points), so it
  // gets its own normalized graph rather than trusting the caller's payload.
  const canvasNodes = useMemo(() => normalizeDagNodes(nodes), [nodes]);
  const canvasEdges = useMemo(
    () => normalizeDagEdges(edges, canvasNodes),
    [edges, canvasNodes]
  );

  return (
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
          <button
            type="button"
            data-testid="dag-refresh-btn"
            onClick={onRefresh}
            disabled={loading}
            className="text-xs text-potato-600 dark:text-potato-400 hover:underline"
          >
            Refresh
          </button>
          <button
            type="button"
            data-testid="run-dag-btn"
            disabled={running || !activeDefinition}
            onClick={onExecute}
            className="btn-primary text-xs px-3 py-1.5 shrink-0 flex items-center gap-1.5"
          >
            {running ? 'Running DAG...' : '▶ Run DAG Pipeline'}
          </button>
        </div>
      </div>

      {error && (
        <div
          role="alert"
          data-testid="dag-error"
          className="card p-3 text-xs border border-rose-300 dark:border-rose-900 bg-rose-500/10 text-rose-700 dark:text-rose-300"
        >
          ⚠️ {error}
        </div>
      )}

      {loading && (
        <div className="card p-4 text-center text-xs text-[var(--muted)]">
          Loading DAG definitions…
        </div>
      )}

      {!loading && definitions.length > 0 && (
        <div className="flex flex-col sm:flex-row sm:items-center gap-2">
          <label className="text-[11px] font-semibold uppercase tracking-wider text-[var(--muted)]" htmlFor="dag-definition">
            Definition
          </label>
          <select
            id="dag-definition"
            data-testid="dag-definition-select"
            value={activeId ?? ''}
            onChange={(event) => onSelect(event.target.value)}
            className="flex-1 text-xs rounded-lg border border-[var(--card-border)] bg-[var(--card)] px-2 py-1.5 text-[var(--foreground)]"
          >
            {definitions.map((definition) => (
              <option key={definition.id} value={definition.id}>
                {definition.name}
              </option>
            ))}
          </select>
          <span
            data-testid="dag-validation"
            className={`text-[11px] font-mono px-2 py-0.5 rounded-full border ${
              validation.valid
                ? 'bg-emerald-500/10 text-emerald-500 border-emerald-500/20'
                : 'bg-rose-500/10 text-rose-500 border-rose-500/20'
            }`}
          >
            {validation.valid
              ? `✓ No cycles · ${nodes.length} nodes / ${edges.length} edges`
              : `✕ ${validation.error ?? 'Invalid DAG'}`}
          </span>
        </div>
      )}

      {!loading && !error && definitions.length === 0 && (
        <div
          className="card p-4 space-y-3 text-center text-xs text-[var(--muted)]"
          data-testid="dag-empty"
        >
          <p>No DAG workflows are defined on the core.</p>
          <button
            type="button"
            data-testid="create-starter-dag-btn"
            onClick={onSave}
            className="btn-primary text-xs px-3 py-1.5"
          >
            Create starter DAG
          </button>
        </div>
      )}

      {activeDefinition?.description && (
        <div className="text-[11px] text-[var(--muted)]" data-testid="dag-active-description">
          {activeDefinition.description}
        </div>
      )}

      {task && (
        <div
          className="card p-3 flex items-center justify-between text-xs"
          data-testid="dag-task-status"
        >
          <span className="font-mono text-[var(--foreground)]">{task.id}</span>
          <span className="font-semibold capitalize text-[var(--muted)]">{task.status}</span>
        </div>
      )}

      {/* SVG Visual Canvas */}
      <WorkflowCanvas
        nodes={canvasNodes}
        edges={canvasEdges}
        onNodeClick={onNodeClick}
        onNodeMove={onNodeMove}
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
          💡 Tip: Tap any node above to inspect instruction, role, and outputs. Drag to rearrange layout.
        </div>
      )}
    </div>
  );
}
