/**
 * Types and interfaces for Autonomous Swarms, Background Tasks, and Visual DAG Workflows.
 */

export type SubagentRole = 'sub_research' | 'sub_coder' | 'sub_gardener' | 'sub_actuator' | string;

export type NodeStatus =
  | 'idle'
  | 'running'
  | 'waiting'
  | 'waiting_approval'
  | 'paused_approval'
  | 'completed'
  | 'failed'
  | 'skipped';

export type EdgeStatus = 'idle' | 'running' | 'waiting' | 'completed' | 'failed';

export type NodeType = 'trigger' | 'subagent' | 'approval_gate' | 'action' | 'condition';

export interface WorkflowNode {
  id: string;
  type: NodeType;
  label: string;
  subagentRole?: SubagentRole;
  status?: NodeStatus;
  position: { x: number; y: number };
  config?: Record<string, unknown>;
  outputs?: Record<string, unknown>;
}

export interface WorkflowEdge {
  id: string;
  source: string;
  target: string;
  conditionExpr?: string;
  status?: EdgeStatus;
}

export interface WorkflowDAG {
  nodes: WorkflowNode[];
  edges: WorkflowEdge[];
}

export interface WorkflowDefinition {
  id: string;
  name: string;
  description?: string;
  dag: WorkflowDAG;
  enabled: boolean;
  userId?: string;
  createdAt?: number;
  updatedAt?: number;
}

export type TaskStatus =
  | 'queued'
  | 'running'
  | 'paused_approval'
  | 'waiting_approval'
  | 'completed'
  | 'failed'
  | 'cancelled';

export interface TaskRun {
  id: string;
  title: string;
  workflowId?: string;
  status: TaskStatus;
  progress: number;
  priority: number;
  leaseOwner?: string | null;
  leaseUntil?: number | null;
  metadata?: Record<string, unknown>;
  error?: string | null;
  createdAt: number;
  updatedAt: number;
}

export interface TaskStep {
  id: string;
  taskId: string;
  nodeId: string;
  stepKey?: string;
  subagentRole?: string;
  status: string;
  inputs?: Record<string, unknown>;
  outputs?: Record<string, unknown>;
  approvalId?: string;
  startedAt?: number;
  completedAt?: number;
  elapsedSec?: number;
  error?: string;
}

export interface HostConcurrencyStatus {
  active_subagents: number;
  max_concurrency: number;
  available_slots: number;
  queued_tasks: number;
}
