import { describe, expect, it } from 'vitest';
import {
  GRID_COLUMN_STEP,
  GRID_ORIGIN_X,
  GRID_ORIGIN_Y,
  GRID_ROW_STEP,
  gridPosition,
  isFinitePosition,
  normalizeDag,
  normalizeDagEdges,
  normalizeDagNodes,
  resolveNodePosition,
} from './layout';
import type { WorkflowEdge, WorkflowNode } from './types';

/** Nodes exactly as `POST /v1/workflows/dag` stores them: no position. */
const apiNodes = [
  { id: 'start', type: 'trigger', config: {} },
  { id: 'health', type: 'action', config: { tool_name: 'system_health' } },
] as unknown as WorkflowNode[];

describe('DAG layout normalization', () => {
  it('assigns a deterministic row-major grid to nodes without a position', () => {
    const nodes = normalizeDagNodes(apiNodes);

    expect(nodes).toHaveLength(2);
    expect(nodes[0]).toMatchObject({ id: 'start', position: { x: GRID_ORIGIN_X, y: GRID_ORIGIN_Y } });
    expect(nodes[1]).toMatchObject({
      id: 'health',
      position: { x: GRID_ORIGIN_X + GRID_COLUMN_STEP, y: GRID_ORIGIN_Y },
    });

    // Two calls on the same payload always produce the same layout.
    expect(normalizeDagNodes(apiNodes)).toEqual(nodes);
  });

  it('fills a missing label from the node id so cards never render "undefined"', () => {
    const nodes = normalizeDagNodes(apiNodes);
    expect(nodes.map((node) => node.label)).toEqual(['start', 'health']);

    const positionedWithoutLabel = normalizeDagNodes([
      { id: 'kept', type: 'action', position: { x: 1, y: 2 } },
      { id: 'labelled', type: 'action', label: 'Real label', position: { x: 3, y: 4 } },
    ] as unknown as WorkflowNode[]);
    expect(positionedWithoutLabel[0].label).toBe('kept');
    expect(positionedWithoutLabel[1].label).toBe('Real label');
  });

  it('wraps to a new row after three columns', () => {
    expect(gridPosition(0)).toEqual({ x: 40, y: 80 });
    expect(gridPosition(2)).toEqual({ x: 560, y: 80 });
    expect(gridPosition(3)).toEqual({ x: 40, y: 80 + GRID_ROW_STEP });
    expect(gridPosition(4)).toEqual({ x: 40 + GRID_COLUMN_STEP, y: 80 + GRID_ROW_STEP });
    // Defensive inputs stay deterministic instead of producing NaN.
    expect(gridPosition(-1)).toEqual({ x: 40, y: 80 });
    expect(gridPosition(Number.NaN)).toEqual({ x: 40, y: 80 });
  });

  it('preserves existing positions and object identity', () => {
    const positioned: WorkflowNode[] = [
      { id: 'a', type: 'trigger', label: 'A', position: { x: 12, y: 34 } },
      { id: 'b', type: 'action', label: 'B', position: { x: -500, y: 900 } },
    ];

    const nodes = normalizeDagNodes(positioned);

    expect(nodes[0]).toBe(positioned[0]);
    expect(nodes[1]).toBe(positioned[1]);
    expect(nodes.map((node) => node.position)).toEqual([
      { x: 12, y: 34 },
      { x: -500, y: 900 },
    ]);
  });

  it('replaces invalid or non-finite coordinates with grid slots', () => {
    const broken = [
      { id: 'nan', type: 'action' },
      { id: 'stringy', type: 'action' },
      { id: 'partial', type: 'action' },
      { id: 'nullish', type: 'action' },
    ] as unknown as Array<Record<string, unknown>>;
    broken[0].position = { x: Number.NaN, y: 10 };
    broken[1].position = { x: '300', y: 80 };
    broken[2].position = { y: 40 };
    broken[3].position = null;

    const nodes = normalizeDagNodes(broken as unknown as WorkflowNode[]);

    expect(nodes.map((node) => node.position)).toEqual([
      { x: 40, y: 80 },
      { x: 300, y: 80 },
      { x: 560, y: 80 },
      { x: 40, y: 80 + GRID_ROW_STEP },
    ]);
  });

  it('resolves a position for a raw node and validates finite pairs', () => {
    expect(resolveNodePosition(apiNodes[0], 1)).toEqual({ x: 300, y: 80 });
    expect(resolveNodePosition({ position: { x: 7, y: 8 } }, 1)).toEqual({ x: 7, y: 8 });
    expect(resolveNodePosition(null, 2)).toEqual({ x: 560, y: 80 });
    expect(isFinitePosition({ x: 1, y: 2 })).toBe(true);
    expect(isFinitePosition({ x: 1, y: Infinity })).toBe(false);
    expect(isFinitePosition(undefined)).toBe(false);
  });

  it('drops edges whose source or target node is missing', () => {
    const nodes = normalizeDagNodes(apiNodes);
    const edges: WorkflowEdge[] = [
      { id: 'ok', source: 'start', target: 'health' },
      { id: 'missing-target', source: 'start', target: 'ghost' },
      { id: 'missing-source', source: 'ghost', target: 'health' },
      { id: 'empty', source: '', target: '' },
    ] as WorkflowEdge[];

    const kept = normalizeDagEdges(edges, nodes);

    expect(kept.map((edge) => edge.id)).toEqual(['ok']);
  });

  it('normalizes a whole DAG payload and tolerates empty input', () => {
    const dag = normalizeDag({
      nodes: apiNodes,
      edges: [
        { id: 'e1', source: 'start', target: 'health' },
        { id: 'e2', source: 'health', target: 'ghost' },
      ],
    });

    expect(dag.nodes).toHaveLength(2);
    expect(dag.nodes[0].position).toBeDefined();
    expect(dag.edges.map((edge) => edge.id)).toEqual(['e1']);

    expect(normalizeDag(null)).toEqual({ nodes: [], edges: [] });
    expect(normalizeDagNodes(undefined)).toEqual([]);
    expect(normalizeDagEdges(null, [])).toEqual([]);
  });
});
