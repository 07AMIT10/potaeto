/**
 * Kahn's algorithm for topological sorting and cycle detection in Directed Acyclic Graphs (DAG).
 */

import type { WorkflowEdge, WorkflowNode } from './types';

export interface TopologicalSortResult {
  order: string[];
  sortedNodes: WorkflowNode[];
}

export interface DAGValidationResult {
  valid: boolean;
  error?: string;
  order?: string[];
}

/**
 * Topologically sorts DAG nodes using Kahn's algorithm.
 * Throws an Error if a cycle is detected.
 */
export function topologicalSort(
  nodes: WorkflowNode[],
  edges: WorkflowEdge[]
): TopologicalSortResult {
  const nodeMap = new Map<string, WorkflowNode>();
  const inDegree = new Map<string, number>();
  const adj = new Map<string, string[]>();

  for (const node of nodes) {
    nodeMap.set(node.id, node);
    inDegree.set(node.id, 0);
    adj.set(node.id, []);
  }

  for (const edge of edges) {
    if (inDegree.has(edge.target) && adj.has(edge.source)) {
      inDegree.set(edge.target, (inDegree.get(edge.target) || 0) + 1);
      adj.get(edge.source)!.push(edge.target);
    }
  }

  // Queue of nodes with in-degree 0
  const queue: string[] = [];
  for (const [id, deg] of inDegree.entries()) {
    if (deg === 0) {
      queue.push(id);
    }
  }

  const order: string[] = [];
  const sortedNodes: WorkflowNode[] = [];

  while (queue.length > 0) {
    const curr = queue.shift()!;
    order.push(curr);
    const node = nodeMap.get(curr);
    if (node) {
      sortedNodes.push(node);
    }

    const neighbors = adj.get(curr) || [];
    for (const neighbor of neighbors) {
      const newDeg = (inDegree.get(neighbor) || 0) - 1;
      inDegree.set(neighbor, newDeg);
      if (newDeg === 0) {
        queue.push(neighbor);
      }
    }
  }

  if (order.length !== nodes.length) {
    const cycleNodes: string[] = [];
    for (const [id, deg] of inDegree.entries()) {
      if (deg > 0) {
        cycleNodes.push(id);
      }
    }
    throw new Error(`DAG cycle detected involving nodes: ${cycleNodes.join(', ')}`);
  }

  return { order, sortedNodes };
}

/**
 * Returns true if the graph formed by nodes and edges contains a directed cycle.
 */
export function hasCycle(nodes: WorkflowNode[], edges: WorkflowEdge[]): boolean {
  try {
    topologicalSort(nodes, edges);
    return false;
  } catch {
    return true;
  }
}

/**
 * Validates a DAG and returns a safe result object with error message if invalid.
 */
export function validateDAG(nodes: WorkflowNode[], edges: WorkflowEdge[]): DAGValidationResult {
  try {
    const { order } = topologicalSort(nodes, edges);
    return { valid: true, order };
  } catch (err) {
    return {
      valid: false,
      error: err instanceof Error ? err.message : 'Invalid DAG structure',
    };
  }
}
