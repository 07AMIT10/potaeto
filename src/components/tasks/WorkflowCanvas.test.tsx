import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { WorkflowCanvas, renderBezierConnector } from './WorkflowCanvas';
import type { WorkflowEdge, WorkflowNode } from '@/lib/workflow/types';

describe('WorkflowCanvas component & Bezier curves', () => {
  afterEach(() => {
    cleanup();
  });

  const mockNodes: WorkflowNode[] = [
    {
      id: 'node_trigger',
      type: 'trigger',
      label: 'Cron 8AM',
      status: 'completed',
      position: { x: 50, y: 50 },
    },
    {
      id: 'node_research',
      type: 'subagent',
      subagentRole: 'sub_research',
      label: 'Fetch Preprints',
      status: 'running',
      position: { x: 280, y: 50 },
    },
    {
      id: 'node_gate',
      type: 'approval_gate',
      label: 'Approval Gate',
      status: 'waiting_approval',
      position: { x: 500, y: 50 },
    },
  ];

  const mockEdges: WorkflowEdge[] = [
    { id: 'e1', source: 'node_trigger', target: 'node_research', status: 'running' },
    { id: 'e2', source: 'node_research', target: 'node_gate', status: 'idle' },
  ];

  it('renders canvas with nodes, roles, and status indicators', () => {
    render(<WorkflowCanvas nodes={mockNodes} edges={mockEdges} />);

    expect(screen.getByTestId('workflow-canvas')).toBeDefined();
    expect(screen.getByTestId('canvas-svg')).toBeDefined();

    expect(screen.getByText('Cron 8AM')).toBeDefined();
    expect(screen.getByText('Fetch Preprints')).toBeDefined();
    expect(screen.getAllByText('Approval Gate').length).toBeGreaterThanOrEqual(1);
  });

  it('invokes onNodeClick when a node card is clicked', () => {
    const onNodeClick = vi.fn();
    render(<WorkflowCanvas nodes={mockNodes} edges={mockEdges} onNodeClick={onNodeClick} />);

    const nodeEl = screen.getByTestId('dag-node-node_research');
    fireEvent.click(nodeEl);

    expect(onNodeClick).toHaveBeenCalledWith(mockNodes[1]);
  });

  it('renders Bezier curve connector with correct status and marching ants animation', () => {
    const { container: runningContainer } = render(
      <svg>{renderBezierConnector(0, 0, 100, 100, 'running')}</svg>
    );
    const runningPath = runningContainer.querySelector('path');
    expect(runningPath).not.toBeNull();
    expect(runningPath?.getAttribute('stroke-dasharray')).toBe('6 4');
    expect(runningPath?.getAttribute('class')).toContain('animate-marching-ants');

    const { container: completedContainer } = render(
      <svg>{renderBezierConnector(0, 0, 100, 100, 'completed')}</svg>
    );
    const completedPath = completedContainer.querySelector('path');
    expect(completedPath?.getAttribute('stroke')).toBe('#10b981');
    expect(completedPath?.getAttribute('stroke-dasharray')).toBeNull();
  });

  it('supports zoom controls and reset view', () => {
    render(<WorkflowCanvas nodes={mockNodes} edges={mockEdges} />);

    const zoomInBtn = screen.getByTestId('zoom-in-btn');
    const zoomOutBtn = screen.getByTestId('zoom-out-btn');
    const resetBtn = screen.getByTestId('reset-view-btn');

    expect(screen.getByText('100%')).toBeDefined();

    fireEvent.click(zoomInBtn);
    expect(screen.getByText('115%')).toBeDefined();

    fireEvent.click(zoomOutBtn);
    expect(screen.getByText('100%')).toBeDefined();

    fireEvent.click(zoomInBtn);
    fireEvent.click(resetBtn);
    expect(screen.getByText('100%')).toBeDefined();
  });

  it('uses a non-scrolling touch surface and exposes a fit control', () => {
    render(<WorkflowCanvas nodes={[]} edges={[]} />);
    expect(screen.getByTestId('workflow-canvas')).toHaveStyle({ touchAction: 'none' });
    expect(screen.getByTestId('fit-view-btn')).toBeInTheDocument();
  });
});
