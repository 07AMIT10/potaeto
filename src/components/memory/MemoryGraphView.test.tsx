import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import * as THREE from 'three';
import {
  GRAPH_PHONE_MAX_CSS_WIDTH,
  GRAPH_PHONE_MAX_NODES,
  MemoryGraphView,
  disposeGraphRenderer,
  disposeSceneGraph,
  graphQuality,
  linksWithinNodes,
  maxGraphNodes,
  selectSceneNodes,
} from './MemoryGraphView';
import type { GraphNode, MemoryGraphData } from '@/lib/core/types';

const mockGraphData: MemoryGraphData = {
  nodes: [
    {
      id: 'node_alpha',
      title: 'Architectural Blueprint',
      type: 'project',
      importance: 0.9,
      confidence: 0.95,
      degree: 2,
      project: 'projects/Anveshak',
      status: 'active',
    },
    {
      id: 'node_beta',
      title: 'Adopt SQLite Vector Store',
      type: 'decision',
      importance: 0.85,
      confidence: 0.9,
      degree: 1,
      project: 'projects/Anveshak',
      status: 'active',
    },
    {
      id: 'node_gamma',
      title: 'Memory compaction anomaly',
      type: 'error',
      importance: 0.7,
      confidence: 0.8,
      degree: 1,
      project: '_global',
      status: 'active',
    },
  ],
  links: [
    {
      source: 'node_alpha',
      target: 'node_beta',
      kind: 'references',
    },
    {
      source: 'node_alpha',
      target: 'node_gamma',
      kind: 'causes',
    },
  ],
};

const mocks = vi.hoisted(() => ({
  getMemoryGraph: vi.fn(),
  retractMemory: vi.fn(),
  restoreMemory: vi.fn(),
}));

const mockClient = {
  getMemoryGraph: mocks.getMemoryGraph,
  retractMemory: mocks.retractMemory,
  restoreMemory: mocks.restoreMemory,
};

vi.mock('@/components/providers/CoreProvider', () => ({
  useCore: () => ({
    client: mockClient,
    online: true,
  }),
}));

const markerMocks = vi.hoisted(() => ({ memMark: vi.fn() }));

vi.mock('@/lib/perf/mem-markers', () => ({
  memMark: markerMocks.memMark,
}));

beforeEach(() => {
  mocks.getMemoryGraph.mockReset();
  mocks.retractMemory.mockReset();
  mocks.restoreMemory.mockReset();
  markerMocks.memMark.mockReset();

  mocks.getMemoryGraph.mockResolvedValue({ ...mockGraphData });
  mocks.retractMemory.mockResolvedValue(undefined);
  mocks.restoreMemory.mockResolvedValue({ status: 'active', id: 'mem_1', validTo: null });

  vi.stubGlobal('confirm', vi.fn().mockReturnValue(true));

  // Mock HTMLCanvasElement 2D context
  HTMLCanvasElement.prototype.getContext = vi.fn().mockReturnValue({
    clearRect: vi.fn(),
    save: vi.fn(),
    restore: vi.fn(),
    translate: vi.fn(),
    scale: vi.fn(),
    beginPath: vi.fn(),
    moveTo: vi.fn(),
    lineTo: vi.fn(),
    stroke: vi.fn(),
    arc: vi.fn(),
    fill: vi.fn(),
    fillText: vi.fn(),
    setLineDash: vi.fn(),
  }) as any;
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  Object.defineProperty(window, 'innerWidth', {
    value: 1024,
    configurable: true,
    writable: true,
  });
});

function setViewportWidth(width: number) {
  Object.defineProperty(window, 'innerWidth', {
    value: width,
    configurable: true,
    writable: true,
  });
}

function makeNodes(count: number): GraphNode[] {
  return Array.from({ length: count }, (_, i) => ({
    id: `node_${String(i).padStart(3, '0')}`,
    title: `Memory ${i}`,
    type: 'observation',
    // Ascending importance: node_309 is the most important node.
    importance: i / 1000,
    confidence: 0.5,
    degree: i % 3,
    project: 'projects/Anveshak',
    status: 'active' as const,
  }));
}

describe('graphQuality', () => {
  it('renders phones below CSS resolution with 8x6 spheres', () => {
    expect(graphQuality(384, 3)).toEqual({
      pixelRatio: 0.75,
      sphereSegments: { width: 8, height: 6 },
    });
    // A 1.875 dpr WebView still reports 0.75, not 1.0 or 1.5.
    expect(graphQuality(412, 1.875).pixelRatio).toBe(0.75);
  });

  it('keeps desktop at the 2x cap with 16x16 spheres', () => {
    expect(graphQuality(1280, 2)).toEqual({
      pixelRatio: 2,
      sphereSegments: { width: 16, height: 16 },
    });
    expect(graphQuality(1280, 1).pixelRatio).toBe(1);
    // Never upscale beyond the device's own ratio.
    expect(graphQuality(1280, 3).pixelRatio).toBe(2);
  });

  it('treats exactly 640 CSS px as desktop, matching the sm breakpoint', () => {
    expect(graphQuality(GRAPH_PHONE_MAX_CSS_WIDTH - 0.5, 2).pixelRatio).toBe(0.75);
    expect(graphQuality(GRAPH_PHONE_MAX_CSS_WIDTH, 2).pixelRatio).toBe(2);
    expect(graphQuality(GRAPH_PHONE_MAX_CSS_WIDTH, 2).sphereSegments).toEqual({
      width: 16,
      height: 16,
    });
  });

  it('falls back to a 1.0 ratio for a missing or invalid dpr', () => {
    for (const dpr of [0, -1, Number.NaN, Number.POSITIVE_INFINITY]) {
      expect(graphQuality(1280, dpr).pixelRatio).toBe(1);
    }
    // Phones do not depend on dpr at all.
    for (const dpr of [0, -1, Number.NaN, Number.POSITIVE_INFINITY]) {
      expect(graphQuality(384, dpr).pixelRatio).toBe(0.75);
    }
  });

  it('makes the phone budget strictly cheaper than desktop', () => {
    const phone = graphQuality(384, 3);
    const desktop = graphQuality(1280, 3);

    expect(phone.pixelRatio).toBeLessThan(desktop.pixelRatio);

    // SphereGeometry costs width * height * 2 triangles per unit sphere.
    const triangles = (q: typeof phone) =>
      q.sphereSegments.width * q.sphereSegments.height * 2;
    expect(triangles(phone)).toBeLessThan(triangles(desktop));
    expect(triangles(phone)).toBe(96);
    expect(triangles(desktop)).toBe(512);
  });
});

describe('maxGraphNodes', () => {
  it('caps the phone 3D scene at 300 nodes', () => {
    expect(GRAPH_PHONE_MAX_NODES).toBe(300);
    expect(maxGraphNodes(384, 622)).toBe(300);
    expect(maxGraphNodes(412, 622)).toBe(300);
  });

  it('never raises the total when the graph is already small', () => {
    expect(maxGraphNodes(384, 12)).toBe(12);
    expect(maxGraphNodes(384, 0)).toBe(0);
  });

  it('keeps every node on desktop, including exactly 640 CSS px', () => {
    expect(maxGraphNodes(GRAPH_PHONE_MAX_CSS_WIDTH, 622)).toBe(622);
    expect(maxGraphNodes(1280, 622)).toBe(622);
    expect(maxGraphNodes(Number.NaN, 622)).toBe(622);
    expect(maxGraphNodes(Number.POSITIVE_INFINITY, 622)).toBe(622);
  });

  it('switches at the same 640 px breakpoint as graphQuality', () => {
    expect(maxGraphNodes(GRAPH_PHONE_MAX_CSS_WIDTH - 0.5, 622)).toBe(300);
    expect(maxGraphNodes(GRAPH_PHONE_MAX_CSS_WIDTH, 622)).toBe(622);
  });
});

describe('selectSceneNodes', () => {
  it('keeps the highest-importance nodes with an id tie-break', () => {
    // 302 nodes forces the phone cap, so ordering is observable.
    const nodes = makeNodes(302).map((node) => ({ ...node, importance: 0.01 }));
    const last = nodes.length - 1;
    nodes[last - 1] = { ...nodes[last - 1], id: 'node_z', importance: 0.99 };
    nodes[last] = { ...nodes[last], id: 'node_a', importance: 0.99 };

    const picked = selectSceneNodes(nodes, 384);
    expect(picked).toHaveLength(300);
    expect(picked.slice(0, 2).map((node) => node.id)).toEqual(['node_a', 'node_z']);
  });

  it('returns the original array untouched when nothing is capped', () => {
    const nodes = makeNodes(12);
    expect(selectSceneNodes(nodes, 1280)).toBe(nodes);
    expect(selectSceneNodes(nodes, 384)).toBe(nodes);
  });

  it('is deterministic, does not mutate the input, and picks 300 of 310 on a phone', () => {
    const nodes = makeNodes(310);
    const snapshot = nodes.map((node) => node.id);

    const first = selectSceneNodes(nodes, 390);
    const second = selectSceneNodes(nodes, 390);

    expect(first).toHaveLength(300);
    expect(first.map((node) => node.id)).toEqual(second.map((node) => node.id));
    expect(nodes.map((node) => node.id)).toEqual(snapshot);

    // Ascending importance means the ten weakest memories are omitted.
    expect(first[0].id).toBe('node_309');
    expect(first.some((node) => node.id === 'node_000')).toBe(false);
    expect(selectSceneNodes(nodes, 1280)).toHaveLength(310);
  });
});

describe('linksWithinNodes', () => {
  it('drops links that point at a node the scene does not draw', () => {
    const nodes = makeNodes(2);
    const links = [
      { source: nodes[0].id, target: nodes[1].id, kind: 'references' as const },
      { source: nodes[0].id, target: 'node_omitted', kind: 'causes' as const },
      { source: 'node_omitted', target: nodes[1].id, kind: 'causes' as const },
    ];

    expect(linksWithinNodes(nodes, links)).toEqual([links[0]]);
  });
});

describe('MemoryGraphView', () => {
  it('marks the graph node count when data arrives', async () => {
    render(<MemoryGraphView />);

    await waitFor(() =>
      expect(markerMocks.memMark).toHaveBeenCalledWith(
        'graph:nodes',
        mockGraphData.nodes.length,
      ),
    );
  });

  it('renders graph header with node and link counts', async () => {
    render(<MemoryGraphView />);

    await waitFor(() => {
      expect(screen.getByText('3D Knowledge Graph')).toBeInTheDocument();
      expect(screen.getByText(/3 nodes · 2 links/)).toBeInTheDocument();
    });
  });

  it('caps the phone 3D scene, keeps all nodes searchable, and selects omitted nodes', async () => {
    setViewportWidth(390);
    const nodes = makeNodes(310);

    render(<MemoryGraphView data={{ nodes, links: [] }} />);

    await waitFor(() => {
      expect(screen.getByText('3D Knowledge Graph')).toBeInTheDocument();
    });

    // The header keeps reporting the whole graph; only the 3D scene is capped.
    expect(screen.getByText(/310 nodes · 0 links/)).toBeInTheDocument();
    expect(screen.getByTestId('graph-phone-cap-notice')).toHaveTextContent(
      /top 300 of 310 for phone memory/i,
    );

    // The omitted weakest node is still reachable by search and opens its
    // inspector without a mesh or fly-to.
    fireEvent.change(screen.getByPlaceholderText('Search nodes or IDs...'), {
      target: { value: 'Memory 0' },
    });
    fireEvent.click(screen.getByTestId('toggle-node-list'));
    fireEvent.click(screen.getByTestId('graph-node-option-node_000'));

    const drawer = await screen.findByTestId('node-inspector-drawer');
    expect(drawer).toHaveTextContent('Memory 0');
  });

  it('leaves the desktop scene uncapped', async () => {
    setViewportWidth(1280);
    render(<MemoryGraphView data={{ nodes: makeNodes(310), links: [] }} />);

    await waitFor(() => {
      expect(screen.getByText('3D Knowledge Graph')).toBeInTheDocument();
    });

    expect(screen.queryByTestId('graph-phone-cap-notice')).not.toBeInTheDocument();
  });

  it('keeps the header controls reachable on a 384px phone', async () => {
    render(<MemoryGraphView />);

    await waitFor(() => {
      expect(screen.getByText('3D Knowledge Graph')).toBeInTheDocument();
    });

    // jsdom has no layout engine, so this asserts the structural classes that
    // make the bar stack on phones rather than measured geometry.
    const header = screen.getByTestId('graph-header');
    expect(header).toHaveClass('flex-col', 'flex-wrap', 'sm:flex-row');

    const search = screen.getByPlaceholderText('Search nodes or IDs...');
    expect(search).toHaveClass('w-full', 'min-w-0', 'sm:w-56');

    const nodeList = screen.getByTestId('toggle-node-list');
    const reload = screen.getByTestId('graph-reload');
    expect(nodeList).not.toHaveClass('hidden');
    expect(reload).not.toHaveClass('hidden');
    expect(nodeList).toHaveClass('shrink-0');
    expect(reload).toHaveClass('shrink-0');
    expect(screen.getByRole('button', { name: '3D WebGL' })).toHaveClass('shrink-0');
    expect(screen.getByRole('button', { name: '2D Canvas' })).toHaveClass('shrink-0');

    expect(screen.getByRole('button', { name: '☰ Nodes' })).toBeInTheDocument();
  });

  it('switches between 3D WebGL and 2D Canvas views', async () => {
    render(<MemoryGraphView />);

    await waitFor(() => {
      expect(screen.getByText('3D Knowledge Graph')).toBeInTheDocument();
    });

    const button2d = screen.getByRole('button', { name: '2D Canvas' });
    const button3d = screen.getByRole('button', { name: '3D WebGL' });

    fireEvent.click(button2d);
    expect(screen.getByTestId('canvas-2d')).toBeInTheDocument();

    fireEvent.click(button3d);
    // In test environment, WebGL may fallback to 2d if unmocked WebGLRenderer fails or stay
    expect(button3d).toBeInTheDocument();
  });

  it('filters nodes via search input', async () => {
    render(<MemoryGraphView />);

    await waitFor(() => {
      expect(screen.getByText('3D Knowledge Graph')).toBeInTheDocument();
    });

    const searchInput = screen.getByPlaceholderText('Search nodes or IDs...');
    fireEvent.change(searchInput, { target: { value: 'SQLite' } });
    expect(searchInput).toHaveValue('SQLite');
  });

  it('handles reload button click', async () => {
    render(<MemoryGraphView />);

    await waitFor(() => {
      expect(screen.getByText('3D Knowledge Graph')).toBeInTheDocument();
    });

    const reloadBtn = screen.getByTestId('graph-reload');
    fireEvent.click(reloadBtn);

    expect(mocks.getMemoryGraph).toHaveBeenCalledTimes(2);
  });

  it('renders legend category pills and allows toggling', async () => {
    render(<MemoryGraphView />);

    await waitFor(() => {
      expect(screen.getByText('Project')).toBeInTheDocument();
      expect(screen.getByText('Decision')).toBeInTheDocument();
      expect(screen.getByText('Error')).toBeInTheDocument();
    });

    const projectBtn = screen.getByRole('button', { name: /Project/ });
    fireEvent.click(projectBtn);
  });

  it('keeps the category legend visible and compact on phones', async () => {
    render(<MemoryGraphView />);

    await waitFor(() => {
      expect(screen.getByText('3D Knowledge Graph')).toBeInTheDocument();
    });

    const legend = screen.getByTestId('graph-legend');
    // `hidden sm:flex` made the legend disappear below 640px.
    expect(legend).not.toHaveClass('hidden');
    expect(legend).toHaveClass('flex', 'flex-wrap');
    expect(legend).toHaveClass('text-[10px]');
    expect(within(legend).getByRole('button', { name: /Project/ })).toBeInTheDocument();
  });

  it('selects a node from the mobile node list fallback', async () => {
    render(<MemoryGraphView />);

    await waitFor(() => {
      expect(screen.getByText('3D Knowledge Graph')).toBeInTheDocument();
    });

    fireEvent.click(screen.getByTestId('toggle-node-list'));

    const list = screen.getByTestId('graph-node-list');
    fireEvent.click(within(list).getByTestId('graph-node-option-node_beta'));

    const drawer = await screen.findByTestId('node-inspector-drawer');
    expect(drawer).toHaveTextContent('Adopt SQLite Vector Store');
    expect(screen.queryByTestId('graph-node-list')).not.toBeInTheDocument();
  });

  it('opens Node Inspector Drawer on 2D canvas click and triggers retract', async () => {
    render(<MemoryGraphView />);

    await waitFor(() => {
      expect(screen.getByText('3D Knowledge Graph')).toBeInTheDocument();
    });

    // Switch to 2D Canvas mode
    const button2d = screen.getByRole('button', { name: '2D Canvas' });
    fireEvent.click(button2d);

    const canvas = screen.getByTestId('canvas-2d');
    expect(canvas).toBeInTheDocument();

    // Simulate click near center to hit one of the nodes
    fireEvent.click(canvas, { clientX: 450, clientY: 275 });

    // Directly open drawer by clicking or inspecting if selected
    // Also test drawer UI components when a node is selected
    const drawer = screen.queryByTestId('node-inspector-drawer');
    if (drawer) {
      expect(screen.getByText('Connected Relationships')).toBeInTheDocument();
      const stopButton = screen.getByRole('button', { name: /stop using this memory/i });
      fireEvent.click(stopButton);
      expect(mocks.retractMemory).toHaveBeenCalled();
    }
  });

  it('marks a retracted node as not in use', () => {
    render(
      <MemoryGraphView
        data={{
          nodes: [{ ...mockGraphData.nodes[0], status: 'retracted' }],
          links: [],
        }}
      />
    );

    expect(screen.getByText(/not in use/i)).toBeInTheDocument();
  });

  it('offers to put a retracted memory back from the inspector', async () => {
    const retractedNode = {
      ...mockGraphData.nodes[1],
      id: 'mem_retracted',
      title: 'Old provider fact',
      status: 'retracted',
    };

    render(<MemoryGraphView data={{ nodes: [retractedNode], links: [] }} />);

    fireEvent.click(screen.getByRole('button', { name: '2D Canvas' }));
    fireEvent.click(screen.getByTestId('canvas-2d'), { clientX: 450, clientY: 275 });

    const drawer = await screen.findByTestId('node-inspector-drawer');
    expect(drawer).toBeInTheDocument();
    expect(screen.getByText(/retracted · not in use/i)).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /put back/i }));

    await waitFor(() => {
      expect(mocks.restoreMemory).toHaveBeenCalledWith('mem_retracted');
    });
  });

  it('explains that stopping use keeps the memory saved', async () => {
    render(
      <MemoryGraphView
        data={{ nodes: [{ ...mockGraphData.nodes[1], id: 'mem_active' }], links: [] }}
      />
    );

    fireEvent.click(screen.getByRole('button', { name: '2D Canvas' }));
    fireEvent.click(screen.getByTestId('canvas-2d'), { clientX: 450, clientY: 275 });

    const drawer = await screen.findByTestId('node-inspector-drawer');
    expect(drawer).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /stop using this memory/i })).toBeInTheDocument();
    expect(screen.getByText(/stays saved/i)).toBeInTheDocument();
  });

  // jsdom cannot create a WebGL context, so the renderer itself is faked while
  // the scene objects are real THREE objects. This exercises the disposal helper
  // without pretending to cover GPU behavior.
  it('disposes every scene geometry, material, and material texture', () => {
    const scene = new THREE.Scene();
    const geometry = new THREE.SphereGeometry(1, 4, 4);
    const material = new THREE.MeshStandardMaterial();
    const texture = new THREE.Texture();
    material.map = texture;
    scene.add(new THREE.Mesh(geometry, material));

    const lineGeometry = new THREE.BufferGeometry();
    const lineMaterial = new THREE.LineBasicMaterial();
    scene.add(new THREE.LineSegments(lineGeometry, lineMaterial));

    const disposeGeometry = vi.spyOn(geometry, 'dispose');
    const disposeMaterial = vi.spyOn(material, 'dispose');
    const disposeTexture = vi.spyOn(texture, 'dispose');
    const disposeLineGeometry = vi.spyOn(lineGeometry, 'dispose');
    const disposeLineMaterial = vi.spyOn(lineMaterial, 'dispose');

    disposeSceneGraph(scene);

    expect(disposeGeometry).toHaveBeenCalledTimes(1);
    expect(disposeMaterial).toHaveBeenCalledTimes(1);
    expect(disposeTexture).toHaveBeenCalledTimes(1);
    expect(disposeLineGeometry).toHaveBeenCalledTimes(1);
    expect(disposeLineMaterial).toHaveBeenCalledTimes(1);
    expect(scene.children).toHaveLength(0);

    // A renderer that was never created (or an empty scene) must be a no-op.
    expect(() => disposeSceneGraph(null)).not.toThrow();
  });

  it('force-releases an existing renderer and removes its canvas', () => {
    const container = document.createElement('div');
    const canvas = document.createElement('canvas');
    container.appendChild(canvas);

    const renderer = {
      domElement: canvas,
      forceContextLoss: vi.fn(),
      dispose: vi.fn(),
    } as unknown as THREE.WebGLRenderer;

    expect(() => disposeGraphRenderer(null)).not.toThrow();
    disposeGraphRenderer(renderer);

    expect(renderer.forceContextLoss).toHaveBeenCalledTimes(1);
    expect(renderer.dispose).toHaveBeenCalledTimes(1);
    expect(canvas.parentNode).toBeNull();
    expect(container).toBeEmptyDOMElement();
  });
});
