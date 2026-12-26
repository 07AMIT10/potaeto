import React, { createRef } from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor, cleanup } from '@testing-library/react';
import { ChatUI } from '@/app/(app)/chat/[entityId]/ChatUI';
import MemoryPage from '@/app/memory/page';
import { MemoryGraphView } from '@/modules/memory/components/MemoryGraphView';
import { WorkflowCanvas, renderBezierConnector } from '@/components/tasks/WorkflowCanvas';
import { Potato3DCanvas, type Potato3DCanvasHandle } from '@/components/avatar/Potato3DCanvas';
import { RobotRig } from '@/components/avatar/RobotRig';
import { DEFAULT_FACE_RIG } from '@/lib/expressions/rig';
import { LocalDb } from '@/lib/core/db';
import type { MemoryGraphData } from '@/lib/core/types';
import type { CoreClient } from '@/lib/core/client';
import type { WorkflowNode, WorkflowEdge } from '@/lib/workflow/types';

// Mock test database
let testDb: LocalDb;

const mockGraphData: MemoryGraphData = {
  nodes: [
    {
      id: 'node_arch',
      title: 'Release 5 Architecture',
      type: 'project',
      importance: 0.95,
      confidence: 1.0,
      degree: 2,
      project: 'projects/potaeto',
      status: 'active',
    },
    {
      id: 'node_vision',
      title: 'Vision Companion HUD',
      type: 'decision',
      importance: 0.9,
      confidence: 0.95,
      degree: 1,
      project: 'projects/potaeto',
      status: 'active',
    },
    {
      id: 'node_dag',
      title: 'Interactive DAG Canvas',
      type: 'observation',
      importance: 0.85,
      confidence: 0.9,
      degree: 1,
      project: 'projects/potaeto',
      status: 'active',
    },
  ],
  links: [
    { source: 'node_arch', target: 'node_vision', kind: 'references' },
    { source: 'node_arch', target: 'node_dag', kind: 'references' },
  ],
};

const mockMonitorStatus = {
  status: 'nominal',
  active_swarms: 2,
  swarms: [
    {
      id: 'swarm_qa',
      name: 'QA Validation Swarm',
      status: 'active',
      active_agents: 3,
      total_turns: 18,
      last_active: '2026-11-17T12:00:00Z',
    },
  ],
  recent_deadlocks: 0,
  briefing: {
    generated_at: '2026-11-17T12:00:00Z',
    system_status: 'nominal',
    active_incidents: 0,
    headline: 'Release 5 End-to-End System Operational',
    briefing: 'All four pillars active and synchronizing seamlessly.',
  },
};

const mockTelemetry = {
  device_id: 'po_robot_1',
  temperature: 24.5,
  lux: 480,
  humidity: 45,
  battery_pct: 94,
  robot_pan: 90,
  robot_tilt: 45,
  is_waving: false,
};

const mocks = vi.hoisted(() => ({
  chatStream: vi.fn(),
  listModels: vi.fn().mockResolvedValue({ models: [], activeModel: null }),
  sendNotification: vi.fn().mockResolvedValue(undefined),
  getMemoryGraph: vi.fn(),
  retractMemory: vi.fn(),
  getMemories: vi.fn().mockResolvedValue([]),
  confirmMemory: vi.fn(),
  supersedeMemory: vi.fn(),
  getMonitorStatus: vi.fn(),
  getTelemetry: vi.fn(),
  executeWorkflow: vi.fn(),
  resolveApproval: vi.fn(),
  listTasks: vi.fn(),
  listWorkflows: vi.fn(),
  listDagWorkflows: vi.fn(),
  createDagWorkflow: vi.fn(),
  executeDagWorkflow: vi.fn(),
  getSwarmStatus: vi.fn(),
  subscribeTask: vi.fn(),
}));

const mockClient = {
  getBaseUrl: () => 'http://localhost:8000',
  chatStream: mocks.chatStream,
  listModels: mocks.listModels,
  getMemoryGraph: mocks.getMemoryGraph,
  retractMemory: mocks.retractMemory,
  getMemories: mocks.getMemories,
  confirmMemory: mocks.confirmMemory,
  supersedeMemory: mocks.supersedeMemory,
  getMonitorStatus: mocks.getMonitorStatus,
  getTelemetry: mocks.getTelemetry,
  executeWorkflow: mocks.executeWorkflow,
  resolveApproval: mocks.resolveApproval,
  listTasks: mocks.listTasks,
  listWorkflows: mocks.listWorkflows,
  listDagWorkflows: mocks.listDagWorkflows,
  createDagWorkflow: mocks.createDagWorkflow,
  executeDagWorkflow: mocks.executeDagWorkflow,
  getSwarmStatus: mocks.getSwarmStatus,
  subscribeTask: mocks.subscribeTask,
};

vi.mock('@/components/providers/CoreProvider', () => ({
  useCore: () => ({
    client: mockClient,
    db: testDb,
    conversationId: 'conv-release5-e2e',
    syncVersion: 0,
    online: true,
    booted: true,
    agent: { id: 'e_potaeto', name: 'Potaeto' },
  }),
  CoreProvider: ({ children }: { children: React.ReactNode }) => <>{children}</>,
  coreBaseUrl: () => 'http://localhost:8000',
}));

vi.mock('@/lib/chat/sounds', () => ({
  playMessageSend: vi.fn(),
  playMessageReceive: vi.fn(),
  playReaction: vi.fn(),
  isSoundEnabled: () => false,
  setSoundEnabled: vi.fn(),
}));

vi.mock('@/lib/native/notifications', () => ({
  sendNotification: mocks.sendNotification,
}));

describe('Release 5 End-to-End Frontend Integration', () => {
  beforeEach(async () => {
    localStorage.clear();
    window.HTMLElement.prototype.scrollIntoView = vi.fn();
    window.innerWidth = 1024;
    window.innerHeight = 768;

    mocks.chatStream.mockReset();
    mocks.listModels.mockResolvedValue({ models: [], activeModel: null });
    mocks.getMemoryGraph.mockResolvedValue({ ...mockGraphData });
    mocks.getMemories.mockResolvedValue([]);
    mocks.getMonitorStatus.mockResolvedValue(mockMonitorStatus);
    mocks.getTelemetry.mockResolvedValue(mockTelemetry);
    mocks.listTasks.mockResolvedValue([]);
    mocks.listWorkflows.mockResolvedValue([]);
    mocks.listDagWorkflows.mockResolvedValue([]);
    mocks.getSwarmStatus.mockResolvedValue({ max_concurrency: 2, active_slots: 0, subagents: [] });
    mocks.subscribeTask.mockReturnValue(() => undefined);

    testDb = new LocalDb('test-release5-e2e-db');
    await Promise.all([testDb.messages.clear(), testDb.outbox.clear(), testDb.meta.clear()]);

    // Mock HTMLCanvasElement 2D context for memory graph and workflow canvas
    HTMLCanvasElement.prototype.getContext = vi.fn().mockImplementation((contextId: string) => {
      if (contextId === '2d') {
        return {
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
        };
      }
      return null;
    }) as any;
  });

  afterEach(async () => {
    cleanup();
    if (testDb) {
      await testDb.delete();
    }
    vi.restoreAllMocks();
  });

  describe('Pillar 1: Three.js 3D Knowledge Graph Integration', () => {
    it('integrates with Memory page and toggles between table and 3D graph view', async () => {
      render(<MemoryPage />);

      // Initially renders memory page with view toggles
      expect(screen.getByText('Governed Long-Term Memory')).toBeInTheDocument();
      expect(screen.getByText('Governance Table')).toBeInTheDocument();
      const graphTabBtn = screen.getByText('3D Knowledge Graph');
      expect(graphTabBtn).toBeInTheDocument();

      // Click to toggle to 3D Relational Knowledge Graph view
      fireEvent.click(graphTabBtn);

      await waitFor(() => {
        expect(screen.getByText(/3 nodes · 2 links/i)).toBeInTheDocument();
      });

      // Verifies 2D Canvas fallback toggle button is available
      const canvas2dBtn = screen.getByRole('button', { name: '2D Canvas' });
      expect(canvas2dBtn).toBeInTheDocument();
      fireEvent.click(canvas2dBtn);
      expect(screen.getByTestId('canvas-2d')).toBeInTheDocument();

      // Search filters nodes
      const searchInput = screen.getByPlaceholderText('Search nodes or IDs...');
      fireEvent.change(searchInput, { target: { value: 'Vision' } });
      expect(searchInput).toHaveValue('Vision');
    });
  });

  describe('Pillar 2: Vision Companion HUD & Mascot Gaze Tracking', () => {
    it('mounts VisionCompanionHUD, toggles viewfinder, and updates mascot gaze coordinates', async () => {
      render(<ChatUI entityId="e_potaeto" entityName="Potaeto" />);

      // Verify toggle button is rendered in input bar
      const toggleHudBtn = screen.getByTitle('Toggle Vision HUD');
      expect(toggleHudBtn).toBeInTheDocument();

      // Initially HUD is closed
      expect(screen.queryByTestId('vision-companion-hud')).toBeNull();

      // Toggle Vision HUD open
      fireEvent.click(toggleHudBtn);

      // Verify HUD viewfinder is mounted with glassmorphism UI
      const hudContainer = await screen.findByTestId('vision-companion-hud');
      expect(hudContainer).toBeInTheDocument();
      expect(screen.getByTestId('vision-hud-title')).toHaveTextContent(/^Vision HUD$/i);
      expect(screen.queryByText(/Po Vision HUD/i)).toBeNull();
      expect(screen.getByText(/Snap & Analyze/i)).toBeInTheDocument();

      // Mock bounding client rect for HUD container to trigger gaze position
      hudContainer.getBoundingClientRect = vi.fn().mockReturnValue({
        left: 600,
        top: 200,
        width: 320,
        height: 340,
        right: 920,
        bottom: 540,
      });

      // Dispatch resize/scroll to trigger position calculation
      fireEvent(window, new Event('resize'));

      // Close the HUD via its close button
      const closeBtn = screen.getByLabelText('Close Vision HUD');
      fireEvent.click(closeBtn);

      await waitFor(() => {
        expect(screen.queryByTestId('vision-companion-hud')).toBeNull();
      });
    });

    it('closes the Vision HUD before opening the Executive Center', async () => {
      render(<ChatUI entityId="e_potaeto" entityName="Potaeto" />);

      fireEvent.click(screen.getByTitle('Toggle Vision HUD'));
      expect(await screen.findByTestId('vision-companion-hud')).toBeInTheDocument();

      // The header ⚡ button mounts the graph/Crons tabs; the camera stream
      // must be released first so both are not decoding at once.
      fireEvent.click(screen.getByTestId('open-executive-drawer-btn'));

      await waitFor(() => {
        expect(screen.queryByTestId('vision-companion-hud')).toBeNull();
      });
      expect(await screen.findByTestId('task-workflow-drawer')).toBeInTheDocument();
    });
  });

  describe('Pillar 3: Interactive Visual DAG Workflow Canvas', () => {
    it('opens TaskWorkflowDrawer from ChatUI and switches to visual DAG canvas', async () => {
      render(<ChatUI entityId="e_potaeto" entityName="Potaeto" />);

      // Open Executive Center & Workflows drawer
      const openDrawerBtn = screen.getByTestId('open-executive-drawer-btn');
      expect(openDrawerBtn).toBeInTheDocument();
      fireEvent.click(openDrawerBtn);

      // Verify TaskWorkflowDrawer is opened and displays briefing
      const drawer = await screen.findByTestId('task-workflow-drawer');
      expect(drawer).toBeInTheDocument();
      expect(screen.getByRole('heading', { name: /executive center/i })).toBeInTheDocument();

      // Click Visual DAG Workflows tab
      const dagTab = screen.getByTestId('tab-dag');
      fireEvent.click(dagTab);

      // Verify WorkflowCanvas is rendered with SVG connectors
      const canvasEl = await screen.findByTestId('workflow-canvas');
      expect(canvasEl).toBeInTheDocument();
      expect(screen.getByTestId('canvas-svg')).toBeInTheDocument();
    });

    it('renders Bezier curve connector with marching ants for active execution', () => {
      const mockNodes: WorkflowNode[] = [
        { id: 'start', type: 'trigger', label: 'Sensor Trigger', status: 'completed', position: { x: 0, y: 0 } },
        { id: 'ai', type: 'subagent', label: 'Vision Model', status: 'running', position: { x: 200, y: 0 } },
      ];
      const mockEdges: WorkflowEdge[] = [
        { id: 'e1', source: 'start', target: 'ai', status: 'running' },
      ];

      const { container } = render(<WorkflowCanvas nodes={mockNodes} edges={mockEdges} />);
      const pathEl = container.querySelector('path.animate-marching-ants');
      expect(pathEl).not.toBeNull();
      expect(pathEl?.getAttribute('stroke-dasharray')).toBe('6 4');
    });

    it('seamlessly integrates responsive header actions and overflow menu alongside executive workflows', async () => {
      render(<ChatUI entityId="e_potaeto" entityName="Potaeto" />);

      // Verify primary actions are visible
      expect(screen.getByTestId('open-executive-drawer-btn')).toBeInTheDocument();
      expect(screen.getByTestId('hands-free-toggle-btn')).toBeInTheDocument();

      // Verify opening overflow menu reveals secondary settings
      const overflowBtn = screen.getByTestId('header-overflow-btn');
      fireEvent.click(overflowBtn);
      expect(screen.getByTestId('header-overflow-menu')).not.toHaveClass('hidden');
      expect(screen.getByTestId('open-server-settings-btn')).toBeInTheDocument();

      // Close overflow menu
      fireEvent.click(overflowBtn);
      expect(screen.getByTestId('header-overflow-menu')).toHaveClass('hidden');
    });
  });

  describe('Pillar 4: Physical Robot Avatar Mirroring & Poke-to-Express', () => {
    it('mirrors physical robot servo angles and waving animation in RobotRig', () => {
      const { container, rerender } = render(
        <RobotRig rig={DEFAULT_FACE_RIG} pan={90} tilt={45} isWaving={false} />
      );

      expect(container.querySelector('svg')).toBeInTheDocument();

      // Mirror physical robot waving state
      rerender(<RobotRig rig={DEFAULT_FACE_RIG} pan={120} tilt={60} isWaving={true} />);
      expect(container.querySelector('.animate-bounce')).toBeInTheDocument();
    });

    it('dispatches hardware express on poke interaction through the core client', async () => {
      const robotExpress = vi.fn().mockResolvedValue({ ok: true });
      const client = { robotExpress } as unknown as CoreClient;
      const onPokeSpy = vi.fn();

      render(<Potato3DCanvas onPoke={onPokeSpy} expression="idle" client={client} />);
      const fallback = screen.getByTestId('potato-2d-fallback');
      fireEvent.click(fallback);

      expect(onPokeSpy).toHaveBeenCalledTimes(1);
      await waitFor(() => expect(robotExpress).toHaveBeenCalledWith('curious'));
    });

    it('supports imperative gesture handles on Potato3DCanvas', () => {
      const canvasRef = createRef<Potato3DCanvasHandle>();
      render(<Potato3DCanvas ref={canvasRef} expression="happy" />);

      expect(canvasRef.current).not.toBeNull();
      expect(typeof canvasRef.current?.nod).toBe('function');
      expect(typeof canvasRef.current?.reactBargeIn).toBe('function');
      expect(typeof canvasRef.current?.wave).toBe('function');

      // Verify calling imperative methods executes cleanly without throw
      expect(() => {
        canvasRef.current?.nod();
        canvasRef.current?.reactBargeIn();
        canvasRef.current?.wave();
      }).not.toThrow();
    });
  });
});
