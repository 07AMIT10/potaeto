'use client';

import React, { useState, useRef, useCallback, useEffect, useMemo } from 'react';
import type { EdgeStatus, SubagentRole, WorkflowEdge, WorkflowNode } from '@/lib/workflow/types';
import { normalizeDagEdges, normalizeDagNodes } from '@/lib/workflow/layout';
import {
  MAX_SCALE,
  MIN_SCALE,
  NODE_HEIGHT,
  NODE_WIDTH,
  fitView,
  panBy,
  zoomAt,
  type ViewTransform,
} from './usePanZoom';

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

interface PointerPosition {
  x: number;
  y: number;
}

interface PinchState {
  startDistance: number;
  startView: ViewTransform;
}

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
  const [view, setView] = useState<ViewTransform>({ x: 40, y: 40, scale: 1 });
  const [draggingNodeId, setDraggingNodeId] = useState<string | null>(null);

  const containerRef = useRef<HTMLDivElement | null>(null);
  const viewRef = useRef(view);
  useEffect(() => {
    viewRef.current = view;
  }, [view]);

  const activePointers = useRef<Map<number, PointerPosition>>(new Map());
  const pinchRef = useRef<PinchState | null>(null);
  const nodeDragRef = useRef<{ id: string; offsetX: number; offsetY: number } | null>(null);

  // API-authored definitions may omit `position`; fill deterministic slots
  // before any geometry runs so a missing coordinate can never throw.
  const layoutNodes = useMemo(() => normalizeDagNodes(nodes), [nodes]);
  const layoutEdges = useMemo(() => normalizeDagEdges(edges, layoutNodes), [edges, layoutNodes]);

  // Map nodes by id for position lookup
  const nodeMap = new Map<string, WorkflowNode>();
  for (const n of layoutNodes) {
    nodeMap.set(n.id, n);
  }

  const nodeSignature = layoutNodes.map((n) => n.id).join('|');

  const applyFit = useCallback(() => {
    const el = containerRef.current;
    if (!el) return;
    setView(fitView(layoutNodes, el.clientWidth, el.clientHeight));
    // Only refit when the graph composition changes, not on every node drag.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [nodeSignature]);

  useEffect(() => {
    applyFit();
  }, [applyFit]);

  const containerPoint = useCallback((event: React.PointerEvent) => {
    const rect = containerRef.current?.getBoundingClientRect();
    return {
      x: event.clientX - (rect?.left ?? 0),
      y: event.clientY - (rect?.top ?? 0),
    };
  }, []);

  const capturePointer = (target: Element, pointerId: number) => {
    const element = target as Element & { setPointerCapture?: (id: number) => void };
    if (typeof element.setPointerCapture === 'function') {
      try {
        element.setPointerCapture(pointerId);
      } catch {
        // jsdom / detached elements cannot capture; panning still works.
      }
    }
  };

  const pointerDistance = (a: PointerPosition, b: PointerPosition) =>
    Math.hypot(a.x - b.x, a.y - b.y);

  const handlePointerDown = (event: React.PointerEvent<HTMLDivElement>) => {
    if (!interactive) return;
    const target = event.target as HTMLElement;
    if (target.closest('[data-dag-node]')) return;

    capturePointer(event.currentTarget, event.pointerId);
    activePointers.current.set(event.pointerId, { x: event.clientX, y: event.clientY });

    if (activePointers.current.size === 2) {
      const [a, b] = Array.from(activePointers.current.values());
      pinchRef.current = {
        startDistance: Math.max(1, pointerDistance(a, b)),
        startView: viewRef.current,
      };
    }
  };

  const handlePointerMove = (event: React.PointerEvent<HTMLDivElement>) => {
    if (!interactive) return;
    const previous = activePointers.current.get(event.pointerId);
    if (!previous) return;

    const current = { x: event.clientX, y: event.clientY };
    activePointers.current.set(event.pointerId, current);

    if (activePointers.current.size >= 2) {
      const [a, b] = Array.from(activePointers.current.values());
      const distance = Math.max(1, pointerDistance(a, b));
      const pinch = pinchRef.current;
      if (pinch) {
        const targetScale = Math.min(
          MAX_SCALE,
          Math.max(MIN_SCALE, pinch.startView.scale * (distance / pinch.startDistance))
        );
        const midpoint = {
          x: (a.x + b.x) / 2 - (containerRef.current?.getBoundingClientRect().left ?? 0),
          y: (a.y + b.y) / 2 - (containerRef.current?.getBoundingClientRect().top ?? 0),
        };
        setView((prev) => zoomAt(prev, targetScale - prev.scale, midpoint));
      }
      return;
    }

    setView((prev) => panBy(prev, current.x - previous.x, current.y - previous.y));
  };

  const endPointer = (event: React.PointerEvent<HTMLDivElement>) => {
    activePointers.current.delete(event.pointerId);
    if (activePointers.current.size < 2) {
      pinchRef.current = null;
    }
    const target = event.currentTarget as Element & { releasePointerCapture?: (id: number) => void };
    if (typeof target.releasePointerCapture === 'function') {
      try {
        target.releasePointerCapture(event.pointerId);
      } catch {
        // ignore
      }
    }
  };

  const handleNodePointerDown = (node: WorkflowNode, event: React.PointerEvent) => {
    event.stopPropagation();
    if (!interactive || !onNodeMove) return;
    capturePointer(event.currentTarget, event.pointerId);

    const rect = containerRef.current?.getBoundingClientRect();
    const point = {
      x: event.clientX - (rect?.left ?? 0),
      y: event.clientY - (rect?.top ?? 0),
    };
    const worldX = (point.x - view.x) / view.scale;
    const worldY = (point.y - view.y) / view.scale;

    nodeDragRef.current = {
      id: node.id,
      offsetX: worldX - node.position.x,
      offsetY: worldY - node.position.y,
    };
    setDraggingNodeId(node.id);
  };

  const handleNodePointerMove = (event: React.PointerEvent) => {
    const drag = nodeDragRef.current;
    if (!drag || !onNodeMove) return;
    event.stopPropagation();

    const rect = containerRef.current?.getBoundingClientRect();
    const point = {
      x: event.clientX - (rect?.left ?? 0),
      y: event.clientY - (rect?.top ?? 0),
    };
    const worldX = (point.x - view.x) / view.scale - drag.offsetX;
    const worldY = (point.y - view.y) / view.scale - drag.offsetY;

    onNodeMove(drag.id, {
      x: Math.max(0, Math.round(worldX / 10) * 10),
      y: Math.max(0, Math.round(worldY / 10) * 10),
    });
  };

  const handleNodePointerUp = (event: React.PointerEvent) => {
    event.stopPropagation();
    nodeDragRef.current = null;
    setDraggingNodeId(null);
  };

  const zoomFromCenter = (delta: number) => {
    const el = containerRef.current;
    const point = {
      x: (el?.clientWidth ?? 0) / 2,
      y: (el?.clientHeight ?? 0) / 2,
    };
    setView((prev) => zoomAt(prev, delta, point));
  };

  return (
    <div
      ref={containerRef}
      data-testid="workflow-canvas"
      aria-label="Workflow Canvas"
      className="relative w-full h-[520px] bg-slate-950/70 border border-[var(--card-border)] rounded-2xl overflow-hidden select-none cursor-grab active:cursor-grabbing"
      style={{ touchAction: 'none' }}
      onPointerDown={handlePointerDown}
      onPointerMove={handlePointerMove}
      onPointerUp={endPointer}
      onPointerCancel={endPointer}
      onPointerLeave={endPointer}
    >
      {/* Background Grid Dots */}
      <div
        className="absolute inset-0 pointer-events-none opacity-20"
        style={{
          backgroundImage: 'radial-gradient(circle, #64748b 1px, transparent 1px)',
          backgroundSize: `${20 * view.scale}px ${20 * view.scale}px`,
          backgroundPosition: `${view.x}px ${view.y}px`,
        }}
      />

      {/* SVG Connectors Canvas */}
      <svg
        data-testid="canvas-svg"
        className="absolute inset-0 w-full h-full pointer-events-none"
      >
        <g transform={`translate(${view.x}, ${view.y}) scale(${view.scale})`}>
          {layoutEdges.map((edge) => {
            const srcNode = nodeMap.get(edge.source);
            const tgtNode = nodeMap.get(edge.target);
            if (!srcNode || !tgtNode) return null;

            const x1 = srcNode.position.x + NODE_WIDTH;
            const y1 = srcNode.position.y + NODE_HEIGHT / 2;
            const x2 = tgtNode.position.x;
            const y2 = tgtNode.position.y + NODE_HEIGHT / 2;

            // Positions are normalized already; never hand non-finite points to
            // the SVG path builder (it would emit `NaN` geometry).
            if (![x1, y1, x2, y2].every((value) => Number.isFinite(value))) return null;

            const edgeStatus = edge.status || (tgtNode.status === 'running' ? 'running' : tgtNode.status === 'completed' ? 'completed' : 'idle');
            return renderBezierConnector(x1, y1, x2, y2, edgeStatus as EdgeStatus);
          })}
        </g>
      </svg>

      {/* HTML Node Cards */}
      <div
        className="absolute inset-0 pointer-events-none"
        style={{
          transform: `translate(${view.x}px, ${view.y}px) scale(${view.scale})`,
          transformOrigin: '0 0',
        }}
      >
        {layoutNodes.map((node) => {
          const roleKey = node.subagentRole || node.type;
          const badge = ROLE_BADGES[roleKey] || ROLE_BADGES[node.type] || { icon: '📦', label: node.type, color: 'bg-slate-500/10 text-slate-400' };
          const statusClass = STATUS_BORDER_COLORS[node.status || 'idle'] || STATUS_BORDER_COLORS.idle;
          const isSelected = selectedNodeId === node.id;
          const isDragging = draggingNodeId === node.id;

          return (
            <div
              key={node.id}
              data-testid={`dag-node-${node.id}`}
              data-dag-node
              role="button"
              tabIndex={0}
              aria-label={`Node ${node.label} (${node.status || 'idle'})`}
              style={{
                position: 'absolute',
                left: `${node.position.x}px`,
                top: `${node.position.y}px`,
                width: `${NODE_WIDTH}px`,
                height: `${NODE_HEIGHT}px`,
                touchAction: 'none',
              }}
              className={`pointer-events-auto p-3 rounded-xl bg-[var(--card,#1e293b)] text-[var(--foreground,#f8fafc)] shadow-lg border transition-all cursor-pointer flex flex-col justify-between ${statusClass} ${
                isSelected ? 'ring-2 ring-potato-500 scale-105' : 'hover:scale-[1.02]'
              } ${isDragging ? 'cursor-grabbing' : ''}`}
              onPointerDown={(event) => handleNodePointerDown(node, event)}
              onPointerMove={handleNodePointerMove}
              onPointerUp={handleNodePointerUp}
              onPointerCancel={handleNodePointerUp}
              onClick={(event) => {
                event.stopPropagation();
                onNodeClick?.(node);
              }}
              onKeyDown={(event) => {
                if (event.key === 'Enter' || event.key === ' ') {
                  event.preventDefault();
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

      {/* Floating Canvas Controls */}
      <div className="absolute bottom-3 right-3 flex items-center gap-2 bg-slate-900/90 backdrop-blur-md border border-[var(--card-border)] rounded-xl p-1.5 shadow-xl">
        <button
          type="button"
          data-testid="fit-view-btn"
          aria-label="Fit to screen"
          className="px-2 py-1 text-[11px] font-medium rounded-lg hover:bg-white/10 text-slate-300"
          onClick={applyFit}
        >
          Fit
        </button>
        <div className="w-[1px] h-3 bg-slate-700 mx-0.5" />
        <button
          type="button"
          data-testid="zoom-in-btn"
          aria-label="Zoom in"
          className="p-1.5 text-xs font-semibold rounded-lg hover:bg-white/10 text-slate-300"
          onClick={() => zoomFromCenter(0.15)}
        >
          +
        </button>
        <span className="text-[10px] font-mono text-slate-400 min-w-7 text-center">
          {Math.round(view.scale * 100)}%
        </span>
        <button
          type="button"
          data-testid="zoom-out-btn"
          aria-label="Zoom out"
          className="p-1.5 text-xs font-semibold rounded-lg hover:bg-white/10 text-slate-300"
          onClick={() => zoomFromCenter(-0.15)}
        >
          -
        </button>
        <div className="w-[1px] h-3 bg-slate-700 mx-0.5" />
        <button
          type="button"
          data-testid="reset-view-btn"
          aria-label="Reset View"
          className="px-2 py-1 text-[11px] font-medium rounded-lg hover:bg-white/10 text-slate-300"
          onClick={applyFit}
        >
          Reset
        </button>
      </div>
    </div>
  );
}
