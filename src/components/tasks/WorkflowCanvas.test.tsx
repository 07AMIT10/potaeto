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

describe('WorkflowCanvas with API-authored DAG nodes (no positions)', () => {
  afterEach(() => {
    cleanup();
  });

  /** Exactly the payload `POST /v1/workflows/dag` stores: id/type/config only. */
  const apiNodes = [
    { id: 'start', type: 'trigger', config: {} },
    { id: 'health', type: 'action', config: { tool_name: 'system_health' } },
  ] as unknown as WorkflowNode[];

  const apiEdges: WorkflowEdge[] = [{ id: 'e1', source: 'start', target: 'health' }];

  it('renders, selects, and connects nodes that carry no position', () => {
    const onNodeClick = vi.fn();
    const { container } = render(
      <WorkflowCanvas nodes={apiNodes} edges={apiEdges} onNodeClick={onNodeClick} />
    );

    // Deterministic grid: index 0 -> (40, 80), index 1 -> (300, 80).
    expect(screen.getByTestId('dag-node-start')).toHaveStyle({ left: '40px', top: '80px' });
    expect(screen.getByTestId('dag-node-health')).toHaveStyle({ left: '300px', top: '80px' });

    // The edge has real geometry, not NaN from an undefined position.
    const paths = container.querySelectorAll('[data-testid="edge-idle"] path');
    expect(paths).toHaveLength(1);
    const d = paths[0].getAttribute('d') ?? '';
    expect(d).toMatch(/^M /);
    expect(d).not.toMatch(/NaN|undefined|Infinity/);

    fireEvent.click(screen.getByTestId('dag-node-start'));
    expect(onNodeClick).toHaveBeenCalledTimes(1);
    expect(onNodeClick.mock.calls[0][0]).toMatchObject({
      id: 'start',
      position: { x: 40, y: 80 },
    });
  });

  it('ignores edges whose target node is missing instead of throwing', () => {
    const edges: WorkflowEdge[] = [
      ...apiEdges,
      { id: 'dangling', source: 'start', target: 'ghost' },
      { id: 'no-source', source: 'ghost', target: 'health' },
    ];

    const { container } = render(<WorkflowCanvas nodes={apiNodes} edges={edges} />);

    expect(screen.getByTestId('workflow-canvas')).toBeInTheDocument();
    expect(screen.getByTestId('dag-node-start')).toBeInTheDocument();
    // Only the fully-connected edge is drawn.
    expect(container.querySelectorAll('[data-testid="edge-idle"]')).toHaveLength(1);
  });

  it('leaves nodes that already have positions untouched', () => {
    const nodes: WorkflowNode[] = [
      { id: 'a', type: 'trigger', label: 'A', position: { x: 123, y: 45 } },
      { id: 'b', type: 'action', label: 'B', position: { x: 480, y: 260 } },
    ];
    const edges: WorkflowEdge[] = [{ id: 'e1', source: 'a', target: 'b' }];

    const { container } = render(<WorkflowCanvas nodes={nodes} edges={edges} />);

    expect(screen.getByTestId('dag-node-a')).toHaveStyle({ left: '123px', top: '45px' });
    expect(screen.getByTestId('dag-node-b')).toHaveStyle({ left: '480px', top: '260px' });

    // Connector runs output socket (a) -> input socket (b): 123+180, 45+40 -> 480, 260+40.
    const path = container.querySelector('[data-testid="edge-idle"] path');
    expect(path?.getAttribute('d')).toContain('M 303 85');
    expect(path?.getAttribute('d')).toContain('480 300');
  });
});
