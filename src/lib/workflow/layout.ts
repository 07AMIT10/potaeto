/**
 * Layout normalization for stored DAG definitions.
 *
 * `POST /v1/workflows/dag` stores node objects verbatim, so a definition
 * authored through the API may carry only `{ id, type, config }` — no
 * `position` (and no `label`). The canvas does geometry with
 * `node.position.x/y`, which would throw at render time. Every entry path
 * (drawer load, definition switch, refresh, direct tab render) funnels through
 * these helpers before the canvas sees a node.
 *
 * Existing finite positions are preserved untouched; only missing or invalid
 * ones get a deterministic grid slot, so a reload always lays the same graph
 * out the same way and dragging keeps the position the user chose.
 */

import type { WorkflowEdge, WorkflowNode } from './types';

/** Deterministic grid used for nodes without a usable position. */
export const GRID_ORIGIN_X = 40;
export const GRID_ORIGIN_Y = 80;
export const GRID_COLUMN_STEP = 260;
export const GRID_ROW_STEP = 140;
export const GRID_COLUMNS = 3;

export interface NodePosition {
  x: number;
  y: number;
}

/** True only for a `{ x, y }` pair of finite numbers. */
export function isFinitePosition(value: unknown): value is NodePosition {
  if (!value || typeof value !== 'object') return false;
  const candidate = value as { x?: unknown; y?: unknown };
  return (
    typeof candidate.x === 'number' &&
    Number.isFinite(candidate.x) &&
    typeof candidate.y === 'number' &&
    Number.isFinite(candidate.y)
  );
}

/**
 * Deterministic layout slot for the node at `index` (row-major, 3 columns):
 * `x = 40 + col * 260`, `y = 80 + row * 140`.
 */
export function gridPosition(index: number): NodePosition {
  const slot = Number.isFinite(index) && index > 0 ? Math.floor(index) : 0;
  return {
    x: GRID_ORIGIN_X + (slot % GRID_COLUMNS) * GRID_COLUMN_STEP,
    y: GRID_ORIGIN_Y + Math.floor(slot / GRID_COLUMNS) * GRID_ROW_STEP,
  };
}

/** The node's own finite position, or the deterministic grid slot for `index`. */
export function resolveNodePosition(
  node: Pick<WorkflowNode, 'position'> | null | undefined,
  index: number
): NodePosition {
  const position = node?.position;
  return isFinitePosition(position) ? { x: position.x, y: position.y } : gridPosition(index);
}

/**
 * Return the same nodes with every missing/invalid `position` filled in.
 * Nodes that already have a finite position keep their object identity.
 */
export function normalizeDagNodes(nodes: WorkflowNode[] | null | undefined): WorkflowNode[] {
  if (!Array.isArray(nodes)) return [];

  const normalized: WorkflowNode[] = [];
  for (const node of nodes) {
    if (!node || typeof node !== 'object') continue;
    const hasLabel = typeof node.label === 'string' && node.label.trim().length > 0;
    const hasPosition = isFinitePosition(node.position);
    if (hasLabel && hasPosition) {
      normalized.push(node);
      continue;
    }
    normalized.push({
      ...node,
      label: hasLabel ? node.label : node.id || node.type || 'Node',
      position: hasPosition ? node.position : gridPosition(normalized.length),
    });
  }
  return normalized;
}

/**
 * Drop edges that reference a node the definition does not contain. A dangling
 * edge has no geometry to draw and must never reach the canvas math.
 */
export function normalizeDagEdges(
  edges: WorkflowEdge[] | null | undefined,
  nodes: WorkflowNode[]
): WorkflowEdge[] {
  if (!Array.isArray(edges)) return [];
  const nodeIds = new Set(
    nodes.map((node) => node?.id).filter((id): id is string => typeof id === 'string')
  );
  return edges.filter(
    (edge) =>
      edge &&
      typeof edge === 'object' &&
      typeof edge.source === 'string' &&
      typeof edge.target === 'string' &&
      nodeIds.has(edge.source) &&
      nodeIds.has(edge.target)
  );
}

/** Normalize a whole DAG payload in one call (nodes first, then edges). */
export function normalizeDag(dag: {
  nodes?: WorkflowNode[] | null;
  edges?: WorkflowEdge[] | null;
} | null | undefined): { nodes: WorkflowNode[]; edges: WorkflowEdge[] } {
  const nodes = normalizeDagNodes(dag?.nodes);
  return { nodes, edges: normalizeDagEdges(dag?.edges, nodes) };
}
