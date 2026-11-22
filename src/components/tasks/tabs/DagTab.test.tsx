import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { DagTab } from './DagTab';
import type { DagWorkflowDefinition } from '@/lib/core/types';
import type { WorkflowEdge, WorkflowNode } from '@/lib/workflow/types';

describe('DagTab with API-authored DAG nodes (no positions)', () => {
  afterEach(() => {
    cleanup();
  });

  const definition = {
    id: 'wf_api',
    name: 'API DAG',
    description: '',
    enabled: true,
    dag: {
      nodes: [
        { id: 'start', type: 'trigger', config: {} },
        { id: 'health', type: 'action', config: { tool_name: 'system_health' } },
      ],
      edges: [{ id: 'e1', source: 'start', target: 'health' }],
    },
  } as unknown as DagWorkflowDefinition;

  function renderTab(overrides: {
    nodes?: WorkflowNode[];
    edges?: WorkflowEdge[];
    onNodeClick?: (node: WorkflowNode) => void;
  } = {}) {
    const nodes = overrides.nodes ?? definition.dag.nodes;
    const edges = overrides.edges ?? definition.dag.edges;
    const onNodeClick = vi.fn();
    const view = render(
      <DagTab
        definitions={[definition]}
        activeId={definition.id}
        nodes={nodes}
        edges={edges}
        selectedNode={null}
        loading={false}
        error={null}
        running={false}
        onSelect={vi.fn()}
        onNodeClick={overrides.onNodeClick ?? onNodeClick}
        onNodeMove={vi.fn()}
        onExecute={vi.fn()}
        onSave={vi.fn()}
        onRefresh={vi.fn()}
      />
    );
    return { ...view, onNodeClick };
  }

  it('renders position-less nodes in the canvas and reports the graph shape', () => {
    renderTab();

    expect(screen.getByTestId('workflow-canvas')).toBeInTheDocument();
    expect(screen.getByTestId('dag-node-start')).toHaveStyle({ left: '40px', top: '80px' });
    expect(screen.getByTestId('dag-node-health')).toHaveStyle({ left: '300px', top: '80px' });
    expect(screen.getByTestId('dag-validation')).toHaveTextContent(/2 nodes \/ 1 edges/);
  });

  it('selects a position-less node and draws its edge', () => {
    const { container, onNodeClick } = renderTab();

    fireEvent.click(screen.getByTestId('dag-node-health'));

    expect(onNodeClick).toHaveBeenCalledTimes(1);
    expect(onNodeClick.mock.calls[0][0]).toMatchObject({ id: 'health' });
    expect(container.querySelectorAll('[data-testid="edge-idle"] path')).toHaveLength(1);
  });

  it('drops a dangling edge without taking down the tab', () => {
    const { container } = renderTab({
      edges: [
        { id: 'e1', source: 'start', target: 'health' },
        { id: 'e2', source: 'health', target: 'ghost' },
      ],
    });

    expect(screen.getByTestId('dag-node-start')).toBeInTheDocument();
    expect(container.querySelectorAll('[data-testid="edge-idle"]')).toHaveLength(1);
  });
});
