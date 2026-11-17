import { describe, expect, it } from 'vitest';
import { hasCycle, topologicalSort, validateDAG } from './topological';
import type { WorkflowEdge, WorkflowNode } from './types';

describe('topological DAG sorting and cycle detection', () => {
  it('correctly sorts a linear 3-node graph', () => {
    const nodes: WorkflowNode[] = [
      { id: 'c', type: 'subagent', label: 'C', position: { x: 300, y: 0 } },
      { id: 'a', type: 'trigger', label: 'A', position: { x: 0, y: 0 } },
      { id: 'b', type: 'subagent', label: 'B', position: { x: 150, y: 0 } },
    ];
    const edges: WorkflowEdge[] = [
      { id: 'e1', source: 'a', target: 'b' },
      { id: 'e2', source: 'b', target: 'c' },
    ];

    const result = topologicalSort(nodes, edges);
    expect(result.order).toEqual(['a', 'b', 'c']);
    expect(hasCycle(nodes, edges)).toBe(false);
    expect(validateDAG(nodes, edges).valid).toBe(true);
  });

  it('correctly sorts a diamond branching graph', () => {
    const nodes: WorkflowNode[] = [
      { id: 'start', type: 'trigger', label: 'Start', position: { x: 0, y: 50 } },
      { id: 'branch1', type: 'subagent', label: 'Branch 1', position: { x: 100, y: 0 } },
      { id: 'branch2', type: 'subagent', label: 'Branch 2', position: { x: 100, y: 100 } },
      { id: 'end', type: 'subagent', label: 'End', position: { x: 200, y: 50 } },
    ];
    const edges: WorkflowEdge[] = [
      { id: 'e1', source: 'start', target: 'branch1' },
      { id: 'e2', source: 'start', target: 'branch2' },
      { id: 'e3', source: 'branch1', target: 'end' },
      { id: 'e4', source: 'branch2', target: 'end' },
    ];

    const result = topologicalSort(nodes, edges);
    expect(result.order[0]).toBe('start');
    expect(result.order[3]).toBe('end');
    expect(hasCycle(nodes, edges)).toBe(false);
  });

  it('detects a simple 2-node cycle', () => {
    const nodes: WorkflowNode[] = [
      { id: 'node_a', type: 'subagent', label: 'A', position: { x: 0, y: 0 } },
      { id: 'node_b', type: 'subagent', label: 'B', position: { x: 100, y: 0 } },
    ];
    const edges: WorkflowEdge[] = [
      { id: 'e1', source: 'node_a', target: 'node_b' },
      { id: 'e2', source: 'node_b', target: 'node_a' },
    ];

    expect(hasCycle(nodes, edges)).toBe(true);
    expect(() => topologicalSort(nodes, edges)).toThrow(/DAG cycle detected/);
    const val = validateDAG(nodes, edges);
    expect(val.valid).toBe(false);
    expect(val.error).toContain('DAG cycle detected');
  });

  it('detects a 3-node cycle in a larger graph', () => {
    const nodes: WorkflowNode[] = [
      { id: 'n1', type: 'trigger', label: '1', position: { x: 0, y: 0 } },
      { id: 'n2', type: 'subagent', label: '2', position: { x: 50, y: 0 } },
      { id: 'n3', type: 'subagent', label: '3', position: { x: 100, y: 0 } },
      { id: 'n4', type: 'subagent', label: '4', position: { x: 150, y: 0 } },
    ];
    const edges: WorkflowEdge[] = [
      { id: 'e1', source: 'n1', target: 'n2' },
      { id: 'e2', source: 'n2', target: 'n3' },
      { id: 'e3', source: 'n3', target: 'n4' },
      { id: 'e4', source: 'n4', target: 'n2' }, // Cycle back to n2
    ];

    expect(hasCycle(nodes, edges)).toBe(true);
    expect(() => topologicalSort(nodes, edges)).toThrow(/DAG cycle detected/);
  });

  it('handles disconnected nodes gracefully', () => {
    const nodes: WorkflowNode[] = [
      { id: 'n1', type: 'trigger', label: '1', position: { x: 0, y: 0 } },
      { id: 'n2', type: 'subagent', label: '2', position: { x: 50, y: 0 } },
      { id: 'n3', type: 'subagent', label: '3', position: { x: 100, y: 0 } },
    ];
    const edges: WorkflowEdge[] = [{ id: 'e1', source: 'n1', target: 'n2' }];

    const result = topologicalSort(nodes, edges);
    expect(result.order).toHaveLength(3);
    expect(hasCycle(nodes, edges)).toBe(false);
  });
});
