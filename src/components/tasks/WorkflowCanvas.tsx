'use client';

import React, { useState, useRef, useCallback } from 'react';
import type { EdgeStatus, NodeStatus, SubagentRole, WorkflowEdge, WorkflowNode } from '@/lib/workflow/types';

export interface WorkflowCanvasProps {
  nodes: WorkflowNode[];
  edges: WorkflowEdge[];
  onNodeClick?: (node: WorkflowNode) => void;
  onNodeMove?: (nodeId: string, newPos: { x: number; y: number }) => void;
  selectedNodeId?: string | null;
  interactive?: boolean;
}

const ROLE_BADGES: Record<string, { icon: string; label: string; color: string }> = {
  sub_research: { icon: '🔬', label: 'Research', color: 'bg-blue-500/10 text-blue-500 border-blue-500/20' },
  sub_coder: { icon: '💻', label: 'Coder', color: 'bg-purple-500/10 text-purple-500 border-purple-500/20' },
  sub_gardener: { icon: '🌿', label: 'Gardener', color: 'bg-emerald-500/10 text-emerald-500 border-emerald-500/20' },
  sub_actuator: { icon: '⚡', label: 'Actuator', color: 'bg-amber-500/10 text-amber-500 border-amber-500/20' },
  trigger: { icon: '⏱️', label: 'Trigger', color: 'bg-slate-500/10 text-slate-400 border-slate-500/20' },
  approval_gate: { icon: '🛡️', label: 'Approval Gate', color: 'bg-yellow-500/10 text-yellow-500 border-yellow-500/20' },
  action: { icon: '⚙️', label: 'Action', color: 'bg-cyan-500/10 text-cyan-500 border-cyan-500/20' },
  condition: { icon: '🔀', label: 'Condition', color: 'bg-indigo-500/10 text-indigo-500 border-indigo-500/20' },
};

const STATUS_BORDER_COLORS: Record<string, string> = {
  idle: 'border-[var(--card-border,#334155)]',
  running: 'border-amber-500 ring-2 ring-amber-500/40 animate-pulse',
  waiting: 'border-yellow-500',
  waiting_approval: 'border-yellow-500 ring-2 ring-yellow-500/40',
  paused_approval: 'border-yellow-500 ring-2 ring-yellow-500/40',
  completed: 'border-emerald-500',
  failed: 'border-rose-500',
  skipped: 'border-slate-600 opacity-60',
};

/**
 * Connecting output socket (x1, y1) of source node to input socket (x2, y2) of target node
 * with smooth cubic Bezier curve connectors and animated execution marching ants when running.
 */
export function renderBezierConnector(
  x1: number,
  y1: number,
  x2: number,
  y2: number,
  status: EdgeStatus = 'idle'
) {
  const dx = Math.max(40, Math.abs(x2 - x1) * 0.5);
  const path = `M ${x1} ${y1} C ${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}`;

  const strokeColors: Record<EdgeStatus, string> = {
    idle: 'var(--card-border, #334155)',
    running: 'var(--accent, #f59e0b)',
    waiting: '#eab308',
    completed: '#10b981',
    failed: '#ef4444',
  };

  return (
    <g className="dag-edge" key={`edge-${x1}-${y1}-${x2}-${y2}`} data-testid={`edge-${status}`}>
      <path
        d={path}
        fill="none"
        stroke={strokeColors[status] || strokeColors.idle}
        strokeWidth="2.5"
        strokeDasharray={status === 'running' ? '6 4' : undefined}
        className={status === 'running' ? 'animate-marching-ants' : undefined}
      />
      <circle cx={x2} cy={y2} r="4" fill={strokeColors[status] || strokeColors.idle} />
    </g>
  );
}

export function WorkflowCanvas({
  nodes,
  edges,
  onNodeClick,
  onNodeMove,
  selectedNodeId,
  interactive = true,
}: WorkflowCanvasProps) {
  const [pan, setPan] = useState({ x: 40, y: 40 });
  const [scale, setScale] = useState(1);
  const [isPanning, setIsPanning] = useState(false);
  const [dragStart, setDragStart] = useState({ x: 0, y: 0 });
  const [draggingNodeId, setDraggingNodeId] = useState<string | null>(null);
  const [nodeOffset, setNodeOffset] = useState({ x: 0, y: 0 });

  const containerRef = useRef<HTMLDivElement | null>(null);

  // Map nodes by id for position lookup
  const nodeMap = new Map<string, WorkflowNode>();
  for (const n of nodes) {
    nodeMap.set(n.id, n);
  }

  const NODE_WIDTH = 180;
  const NODE_HEIGHT = 80;

  // Pan controls
  const handleMouseDown = useCallback((e: React.MouseEvent) => {
    if (!interactive) return;
    if (e.target === containerRef.current || (e.target as HTMLElement).tagName === 'svg') {
      setIsPanning(true);
      setDragStart({ x: e.clientX - pan.x, y: e.clientY - pan.y });
    }
  }, [interactive, pan]);

  const handleMouseMove = useCallback((e: React.MouseEvent) => {
    if (isPanning) {
      setPan({ x: e.clientX - dragStart.x, y: e.clientY - dragStart.y });
    } else if (draggingNodeId && onNodeMove) {
      const newX = Math.round((e.clientX - nodeOffset.x) / 10) * 10;
      const newY = Math.round((e.clientY - nodeOffset.y) / 10) * 10;
      onNodeMove(draggingNodeId, { x: Math.max(0, newX), y: Math.max(0, newY) });
    }
  }, [isPanning, dragStart, draggingNodeId, nodeOffset, onNodeMove]);

  const handleMouseUp = useCallback(() => {
    setIsPanning(false);
    setDraggingNodeId(null);
  }, []);

  const handleResetView = () => {
    setPan({ x: 40, y: 40 });
    setScale(1);
  };

  return (
    <div
      ref={containerRef}
      data-testid="workflow-canvas"
      aria-label="Workflow Canvas"
      className="relative w-full h-[520px] bg-slate-950/70 border border-[var(--card-border)] rounded-2xl overflow-hidden select-none cursor-grab active:cursor-grabbing"
      onMouseDown={handleMouseDown}
      onMouseMove={handleMouseMove}
      onMouseUp={handleMouseUp}
      onMouseLeave={handleMouseUp}
    >
      {/* Background Grid Dots */}
      <div
        className="absolute inset-0 pointer-events-none opacity-20"
        style={{
          backgroundImage: 'radial-gradient(circle, #64748b 1px, transparent 1px)',
          backgroundSize: '20px 20px',
          backgroundPosition: `${pan.x}px ${pan.y}px`,
        }}
      />

      {/* SVG Connectors Canvas */}
      <svg
        data-testid="canvas-svg"
        className="absolute inset-0 w-full h-full pointer-events-none"
        style={{ transform: `scale(${scale})`, transformOrigin: '0 0' }}
      >
        <g transform={`translate(${pan.x}, ${pan.y})`}>
          {edges.map((edge) => {
            const srcNode = nodeMap.get(edge.source);
            const tgtNode = nodeMap.get(edge.target);
            if (!srcNode || !tgtNode) return null;

            const x1 = srcNode.position.x + NODE_WIDTH;
            const y1 = srcNode.position.y + NODE_HEIGHT / 2;
            const x2 = tgtNode.position.x;
            const y2 = tgtNode.position.y + NODE_HEIGHT / 2;

            const edgeStatus = edge.status || (tgtNode.status === 'running' ? 'running' : tgtNode.status === 'completed' ? 'completed' : 'idle');
            return renderBezierConnector(x1, y1, x2, y2, edgeStatus as EdgeStatus);
          })}
        </g>
      </svg>

      {/* HTML Node Cards */}
      <div
        className="absolute inset-0 pointer-events-none"
        style={{ transform: `scale(${scale})`, transformOrigin: '0 0' }}
      >
        <div style={{ transform: `translate(${pan.x}px, ${pan.y}px)` }} className="relative">
          {nodes.map((node) => {
            const roleKey = node.subagentRole || node.type;
            const badge = ROLE_BADGES[roleKey] || ROLE_BADGES[node.type] || { icon: '📦', label: node.type, color: 'bg-slate-500/10 text-slate-400' };
            const statusClass = STATUS_BORDER_COLORS[node.status || 'idle'] || STATUS_BORDER_COLORS.idle;
            const isSelected = selectedNodeId === node.id;

            return (
              <div
                key={node.id}
                data-testid={`dag-node-${node.id}`}
                role="button"
                tabIndex={0}
                aria-label={`Node ${node.label} (${node.status || 'idle'})`}
                style={{
                  position: 'absolute',
                  left: `${node.position.x}px`,
                  top: `${node.position.y}px`,
                  width: `${NODE_WIDTH}px`,
                  height: `${NODE_HEIGHT}px`,
                }}
                className={`pointer-events-auto p-3 rounded-xl bg-[var(--card,#1e293b)] text-[var(--foreground,#f8fafc)] shadow-lg border transition-all cursor-pointer flex flex-col justify-between ${statusClass} ${
                  isSelected ? 'ring-2 ring-potato-500 scale-105' : 'hover:scale-[1.02]'
                }`}
                onClick={(e) => {
                  e.stopPropagation();
                  onNodeClick?.(node);
                }}
                onMouseDown={(e) => {
                  if (e.button === 0 && onNodeMove) {
                    setDraggingNodeId(node.id);
                    setNodeOffset({ x: e.clientX - node.position.x, y: e.clientY - node.position.y });
                  }
                }}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' || e.key === ' ') {
                    e.preventDefault();
                    onNodeClick?.(node);
                  }
                }}
              >
                {/* Node Header */}
                <div className="flex items-center justify-between gap-1">
                  <div className="flex items-center gap-1.5 min-w-0">
                    <span className="text-sm shrink-0">{badge.icon}</span>
                    <span className="text-xs font-bold truncate">{node.label}</span>
                  </div>
                  <span
                    className={`text-[10px] px-1.5 py-0.5 rounded-md border font-mono font-semibold shrink-0 ${badge.color}`}
                  >
                    {badge.label}
                  </span>
                </div>

                {/* Node Status / Output preview */}
                <div className="flex items-center justify-between text-[11px] text-[var(--muted,#94a3b8)]">
                  <span className="capitalize">{node.status || 'idle'}</span>
                  {node.status === 'completed' && <span className="text-emerald-400">✓</span>}
                  {node.status === 'running' && <span className="text-amber-400 animate-spin">●</span>}
                  {node.status === 'waiting_approval' && <span className="text-yellow-400">⚠️</span>}
                  {node.status === 'failed' && <span className="text-rose-400">✕</span>}
                </div>
              </div>
            );
          })}
        </div>
      </div>

      {/* Floating Canvas Controls */}
      <div className="absolute bottom-3 right-3 flex items-center gap-2 bg-slate-900/90 backdrop-blur-md border border-[var(--card-border)] rounded-xl p-1.5 shadow-xl">
        <button
          type="button"
          data-testid="zoom-in-btn"
          aria-label="Zoom in"
          className="p-1.5 text-xs font-semibold rounded-lg hover:bg-white/10 text-slate-300"
          onClick={() => setScale((s) => Math.min(2, s + 0.15))}
        >
          +
        </button>
        <span className="text-[10px] font-mono text-slate-400 min-w-7 text-center">
          {Math.round(scale * 100)}%
        </span>
        <button
          type="button"
          data-testid="zoom-out-btn"
          aria-label="Zoom out"
          className="p-1.5 text-xs font-semibold rounded-lg hover:bg-white/10 text-slate-300"
          onClick={() => setScale((s) => Math.max(0.5, s - 0.15))}
        >
          -
        </button>
        <div className="w-[1px] h-3 bg-slate-700 mx-0.5" />
        <button
          type="button"
          data-testid="reset-view-btn"
          aria-label="Reset View"
          className="px-2 py-1 text-[11px] font-medium rounded-lg hover:bg-white/10 text-slate-300"
          onClick={handleResetView}
        >
          Reset
        </button>
      </div>
    </div>
  );
}
