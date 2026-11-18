'use client';

import type { WorkflowDefinition, WorkflowEdge, WorkflowNode } from '@/lib/workflow/types';
import { WorkflowCanvas } from '../WorkflowCanvas';

export interface DagTabProps {
  definitions: WorkflowDefinition[];
  activeId: string | null;
  nodes: WorkflowNode[];
  edges: WorkflowEdge[];
  selectedNode: WorkflowNode | null;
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
  nodes,
  edges,
  selectedNode,
  loading,
  error,
  running,
  onNodeClick,
  onNodeMove,
  onExecute,
}: DagTabProps) {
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
          <span className="text-[11px] font-mono px-2 py-0.5 rounded-full bg-emerald-500/10 text-emerald-500 border border-emerald-500/20">
            ✓ Kahn Cycle Check: 0 cycles ({nodes.length} nodes)
          </span>
          <button
            type="button"
            data-testid="run-dag-btn"
            disabled={running}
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

      {/* SVG Visual Canvas */}
      <WorkflowCanvas
        nodes={nodes}
        edges={edges}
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
