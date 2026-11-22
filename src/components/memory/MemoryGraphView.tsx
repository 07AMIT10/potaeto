'use client';

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import * as THREE from 'three';
import { OrbitControls } from 'three/examples/jsm/controls/OrbitControls.js';
import { useCore } from '@/components/providers/CoreProvider';
import { useAppVisibility } from '@/lib/platform/useAppVisibility';
import { memMark } from '@/lib/perf/mem-markers';
import { restoreMemoryMessage } from '@/lib/core/memory-restore';
import type {
  GraphLink,
  GraphNode,
  GraphNodeType,
  MemoryGraphData,
  RestoreMemoryResult,
} from '@/lib/core/types';

export const TYPE_CONFIG: Record<
  GraphNodeType,
  { hex: string; three: number; emissive: number; label: string; bg: string }
> = {
  project: { hex: '#06b6d4', three: 0x06b6d4, emissive: 0x0891b2, label: 'Project', bg: 'bg-cyan-500/20 text-cyan-400 border-cyan-500/40' },
  decision: { hex: '#10b981', three: 0x10b981, emissive: 0x059669, label: 'Decision', bg: 'bg-emerald-500/20 text-emerald-400 border-emerald-500/40' },
  observation: { hex: '#3b82f6', three: 0x3b82f6, emissive: 0x2563eb, label: 'Observation', bg: 'bg-blue-500/20 text-blue-400 border-blue-500/40' },
  reflection: { hex: '#8b5cf6', three: 0x8b5cf6, emissive: 0x7c3aed, label: 'Reflection', bg: 'bg-purple-500/20 text-purple-400 border-purple-500/40' },
  error: { hex: '#f43f5e', three: 0xf43f5e, emissive: 0xe11d48, label: 'Error', bg: 'bg-rose-500/20 text-rose-400 border-rose-500/40' },
  pattern: { hex: '#f59e0b', three: 0xf59e0b, emissive: 0xd97706, label: 'Pattern', bg: 'bg-amber-500/20 text-amber-400 border-amber-500/40' },
  reference: { hex: '#64748b', three: 0x64748b, emissive: 0x475569, label: 'Reference', bg: 'bg-slate-500/20 text-slate-400 border-slate-500/40' },
};

interface SimulationNode extends GraphNode {
  x: number;
  y: number;
  z: number;
  vx: number;
  vy: number;
  vz: number;
  radius: number;
}

export interface MemoryGraphViewProps {
  /** Optional pre-loaded graph; when omitted the view fetches it. */
  data?: MemoryGraphData;
}

export interface GraphQuality {
  /** Device-pixel ratio the WebGL renderer is allowed to use. */
  pixelRatio: number;
  /** Unit-sphere tessellation shared by every node mesh. */
  sphereSegments: { width: number; height: number };
}

/** Tailwind's `sm` breakpoint: below this the graph is treated as a phone. */
export const GRAPH_PHONE_MAX_CSS_WIDTH = 640;

/**
 * Pick the cheapest WebGL settings that still look sharp on the current
 * viewport. Phones pay for every extra device pixel and every sphere triangle,
 * and the 3D graph renders hundreds of spheres at once, so both are reduced
 * below 640 CSS px: three-quarter-resolution rendering (0.75 device pixels per
 * CSS pixel) and 8x6 sphere tessellation. Desktop keeps the original quality.
 */
export function graphQuality(width: number, dpr: number): GraphQuality {
  const phone = width < GRAPH_PHONE_MAX_CSS_WIDTH;
  const safeDpr = Number.isFinite(dpr) && dpr > 0 ? dpr : 1;
  return {
    pixelRatio: phone ? 0.75 : Math.min(safeDpr, 2),
    sphereSegments: phone ? { width: 8, height: 6 } : { width: 16, height: 16 },
  };
}

/**
 * Maximum number of node meshes the 3D scene builds on a phone. Each node is
 * its own geometry + material, so the full graph (600+) is the largest single
 * renderer allocation; 300 keeps the shape recognisable in a 550 px viewport.
 * Desktop keeps every node. A non-finite width is treated as desktop.
 */
export const GRAPH_PHONE_MAX_NODES = 300;

export function maxGraphNodes(width: number, total: number): number {
  const safeTotal = Number.isFinite(total) ? Math.max(0, Math.floor(total)) : 0;
  if (!Number.isFinite(width) || width >= GRAPH_PHONE_MAX_CSS_WIDTH) {
    return safeTotal;
  }
  return Math.min(safeTotal, GRAPH_PHONE_MAX_NODES);
}

/**
 * Pick the nodes the 3D scene draws: the highest-importance memories first with
 * a deterministic id tie-break, so the same graph always yields the same scene.
 * Returns the original array untouched when nothing is capped.
 */
export function selectSceneNodes(nodes: GraphNode[], width: number): GraphNode[] {
  const limit = maxGraphNodes(width, nodes.length);
  if (limit >= nodes.length) return nodes;
  const importance = (node: GraphNode) =>
    Number.isFinite(node.importance) ? node.importance : 0;
  return [...nodes]
    .sort(
      (a, b) =>
        importance(b) - importance(a) || (a.id < b.id ? -1 : a.id > b.id ? 1 : 0),
    )
    .slice(0, limit);
}

/** Keep only links whose both endpoints are drawn in the 3D scene. */
export function linksWithinNodes(
  nodes: readonly GraphNode[],
  links: GraphLink[],
): GraphLink[] {
  const ids = new Set(nodes.map((node) => node.id));
  return links.filter((link) => ids.has(link.source) && ids.has(link.target));
}

function isRetracted(node: GraphNode): boolean {
  return node.status === 'retracted';
}

function checkWebGLSupport(): boolean {
  try {
    if (typeof window === 'undefined') return false;
    const canvas = document.createElement('canvas');
    const gl = canvas.getContext('webgl') || canvas.getContext('experimental-webgl');
    return Boolean(gl && gl instanceof WebGLRenderingContext);
  } catch {
    return false;
  }
}

type GraphObject = THREE.Object3D & {
  geometry?: THREE.BufferGeometry;
  material?: THREE.Material | THREE.Material[];
};

function disposeMaterial(material: THREE.Material): void {
  // Textures hang off materials (map, emissiveMap, ...), not the scene graph.
  for (const value of Object.values(material as unknown as Record<string, unknown>)) {
    const texture = value as THREE.Texture | null;
    if (
      texture &&
      typeof texture === 'object' &&
      (texture as THREE.Texture).isTexture &&
      typeof texture.dispose === 'function'
    ) {
      texture.dispose();
    }
  }
  material.dispose();
}

/**
 * Release every GPU resource the 3D graph owns. `WebGLRenderer.dispose()` alone
 * leaves geometries, materials, and textures allocated, so repeated graph
 * rebuilds leak memory until the Android WebView renderer is killed.
 */
export function disposeSceneGraph(scene: THREE.Scene | null): void {
  if (!scene) return;
  scene.traverse((object) => {
    const node = object as GraphObject;
    node.geometry?.dispose();
    const material = node.material;
    if (Array.isArray(material)) material.forEach(disposeMaterial);
    else if (material) disposeMaterial(material);
  });
  scene.clear();
}

/** Drop the WebGL context and canvas; a renderer that never existed is a no-op. */
export function disposeGraphRenderer(renderer: THREE.WebGLRenderer | null): void {
  if (!renderer) return;
  renderer.forceContextLoss?.();
  renderer.dispose();
  const canvas = renderer.domElement;
  if (canvas?.parentNode) canvas.parentNode.removeChild(canvas);
}

export function MemoryGraphView({ data: providedData }: MemoryGraphViewProps = {}) {
  const { client, online } = useCore();
  const providedDataRef = useRef(providedData);
  const [data, setData] = useState<MemoryGraphData>(
    providedData ?? { nodes: [], links: [] }
  );
  const [loading, setLoading] = useState(!providedData);
  const [error, setError] = useState<string | null>(null);

  // Visualization state
  const [mode, setMode] = useState<'3d' | '2d'>('3d');
  const [selectedNode, setSelectedNode] = useState<GraphNode | null>(null);
  const [nodeListOpen, setNodeListOpen] = useState(false);
  const [searchQuery, setSearchQuery] = useState('');
  const [selectedTypeFilter, setSelectedTypeFilter] = useState<string>('all');
  const [retractingId, setRetractingId] = useState<string | null>(null);
  const [restoringId, setRestoringId] = useState<string | null>(null);
  const [statusMessage, setStatusMessage] = useState<string | null>(null);

  // The phone node cap depends on the live viewport width, including rotation.
  const [viewportWidth, setViewportWidth] = useState(() =>
    typeof window === 'undefined' ? GRAPH_PHONE_MAX_CSS_WIDTH : window.innerWidth,
  );

  useEffect(() => {
    const handleWidthChange = () => setViewportWidth(window.innerWidth);
    handleWidthChange();
    window.addEventListener('resize', handleWidthChange);
    return () => window.removeEventListener('resize', handleWidthChange);
  }, []);

  // Refs for 3D Three.js
  const container3dRef = useRef<HTMLDivElement>(null);
  const rendererRef = useRef<THREE.WebGLRenderer | null>(null);
  const sceneRef = useRef<THREE.Scene | null>(null);
  const cameraRef = useRef<THREE.PerspectiveCamera | null>(null);
  const controlsRef = useRef<OrbitControls | null>(null);
  const animFrameIdRef = useRef<number | null>(null);
  const loopControlRef = useRef<{ start: () => void; stop: () => void } | null>(null);
  const nodeMeshesRef = useRef<Map<string, THREE.Mesh>>(new Map());
  const simulationNodesRef = useRef<SimulationNode[]>([]);
  const isFlyingRef = useRef(false);
  const targetCamPosRef = useRef<THREE.Vector3>(new THREE.Vector3());
  const targetLookAtRef = useRef<THREE.Vector3>(new THREE.Vector3());

  // Refs for 2D Canvas
  const canvas2dRef = useRef<HTMLCanvasElement>(null);
  const pan2dRef = useRef<{ x: number; y: number }>({ x: 0, y: 0 });
  const zoom2dRef = useRef<number>(1);
  const isDragging2dRef = useRef(false);
  const lastMouse2dRef = useRef<{ x: number; y: number }>({ x: 0, y: 0 });

  // Park the 3D render loop while the app is hidden; the GL effect installs
  // idempotent start/stop controls and this only flips them.
  useAppVisibility((hidden) => {
    if (hidden) loopControlRef.current?.stop();
    else loopControlRef.current?.start();
  });

  // Initial WebGL capability check
  useEffect(() => {
    if (!checkWebGLSupport()) {
      setMode('2d');
    }
  }, []);

  const fetchGraph = useCallback(async (): Promise<MemoryGraphData> => {
    if (providedDataRef.current) return providedDataRef.current;
    if (client?.getMemoryGraph) {
      return client.getMemoryGraph();
    }
    // Fallback fetch
    const res = await fetch('/v1/memory/graph');
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return res.json();
  }, [client]);

  const loadGraph = useCallback(async () => {
    if (!providedDataRef.current) setLoading(true);
    setError(null);
    try {
      setData(await fetchGraph());
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to fetch memory graph');
    } finally {
      setLoading(false);
    }
  }, [fetchGraph]);

  useEffect(() => {
    loadGraph();
  }, [loadGraph]);

  // Renderer-memory marker: node count drives sphere count and geometry.
  useEffect(() => {
    memMark('graph:nodes', data.nodes.length);
  }, [data.nodes.length]);

  // Phone scenes draw a top-importance subset; desktop draws the whole graph.
  // The simulation still lays out every node so the 2D canvas and the node
  // list keep complete coverage.
  const sceneNodes = useMemo(
    () => selectSceneNodes(data.nodes, viewportWidth),
    [data.nodes, viewportWidth],
  );
  const sceneLinks = useMemo(
    () => linksWithinNodes(sceneNodes, data.links),
    [sceneNodes, data.links],
  );
  const omittedNodeCount = data.nodes.length - sceneNodes.length;

  // Compute 3D physics / layout simulation
  useEffect(() => {
    if (data.nodes.length === 0) {
      simulationNodesRef.current = [];
      return;
    }

    const n = data.nodes.length;
    const spread = Math.max(120, Math.cbrt(n) * 45);

    // Initialize 3D positions with deterministic pseudo-random distribution
    const simNodes: SimulationNode[] = data.nodes.map((node, i) => {
      const phi = Math.acos(-1 + (2 * i) / n);
      const theta = Math.sqrt(n * Math.PI) * phi;
      const r = spread * (0.4 + 0.6 * Math.sqrt((i + 1) / n));
      const radius = 3.5 + Math.min(node.degree, 12) * 1.0;

      return {
        ...node,
        x: r * Math.sin(phi) * Math.cos(theta),
        y: r * Math.sin(phi) * Math.sin(theta),
        z: r * Math.cos(phi),
        vx: 0,
        vy: 0,
        vz: 0,
        radius,
      };
    });

    const nodeMap = new Map<string, SimulationNode>(simNodes.map((s) => [s.id, s]));

    // Pre-relax simulation iterations
    const iterations = Math.min(75, 20 + n);
    for (let it = 0; it < iterations; it++) {
      // Repulsion between nodes
      for (let i = 0; i < simNodes.length; i++) {
        const a = simNodes[i];
        for (let j = i + 1; j < simNodes.length; j++) {
          const b = simNodes[j];
          const dx = b.x - a.x;
          const dy = b.y - a.y;
          const dz = b.z - a.z;
          const distSq = dx * dx + dy * dy + dz * dz + 1.0;
          const dist = Math.sqrt(distSq);
          const force = 350 / distSq;
          const fx = (dx / dist) * force;
          const fy = (dy / dist) * force;
          const fz = (dz / dist) * force;

          a.vx -= fx;
          a.vy -= fy;
          a.vz -= fz;
          b.vx += fx;
          b.vy += fy;
          b.vz += fz;
        }
      }

      // Spring attraction along links
      for (const link of data.links) {
        const a = nodeMap.get(link.source);
        const b = nodeMap.get(link.target);
        if (!a || !b) continue;

        const dx = b.x - a.x;
        const dy = b.y - a.y;
        const dz = b.z - a.z;
        const dist = Math.sqrt(dx * dx + dy * dy + dz * dz) + 0.1;
        const targetDist = 45;
        const force = (dist - targetDist) * 0.05;
        const fx = (dx / dist) * force;
        const fy = (dy / dist) * force;
        const fz = (dz / dist) * force;

        a.vx += fx;
        a.vy += fy;
        a.vz += fz;
        b.vx -= fx;
        b.vy -= fy;
        b.vz -= fz;
      }

      // Center pull & damping
      for (const node of simNodes) {
        node.vx -= node.x * 0.02;
        node.vy -= node.y * 0.02;
        node.vz -= node.z * 0.02;

        node.vx *= 0.85;
        node.vy *= 0.85;
        node.vz *= 0.85;

        node.x += node.vx;
        node.y += node.vy;
        node.z += node.vz;
      }
    }

    simulationNodesRef.current = simNodes;
  }, [data]);

  // Setup Three.js WebGL 3D Scene
  useEffect(() => {
    if (mode !== '3d' || !container3dRef.current || simulationNodesRef.current.length === 0) {
      return;
    }

    const container = container3dRef.current;
    const width = container.clientWidth || 800;
    const height = container.clientHeight || 550;
    const quality = graphQuality(width, window.devicePixelRatio || 1);

    // 1. Scene & Depth Fog
    const scene = new THREE.Scene();
    scene.background = new THREE.Color(0x0a0f1d);
    scene.fog = new THREE.FogExp2(0x0a0f1d, 0.0018);
    sceneRef.current = scene;

    // 2. Camera
    const camera = new THREE.PerspectiveCamera(50, width / height, 0.1, 2000);
    camera.position.set(0, 80, 260);
    cameraRef.current = camera;

    // 3. Renderer
    let renderer: THREE.WebGLRenderer;
    try {
      renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true });
      renderer.setSize(width, height);
      // Phones render at 0.75 device pixels per CSS pixel instead of paying for
      // every device pixel; desktop keeps the 2x cap for sharpness.
      renderer.setPixelRatio(quality.pixelRatio);
      container.replaceChildren();
      container.appendChild(renderer.domElement);
      rendererRef.current = renderer;
      memMark('gl', 'create');
    } catch {
      disposeSceneGraph(scene);
      sceneRef.current = null;
      cameraRef.current = null;
      setMode('2d');
      return;
    }

    // 4. OrbitControls
    const controls = new OrbitControls(camera, renderer.domElement);
    controls.enableDamping = true;
    controls.dampingFactor = 0.05;
    controls.maxDistance = 800;
    controls.minDistance = 20;
    controlsRef.current = controls;

    // 5. Ambient & Directional Lights
    const ambientLight = new THREE.AmbientLight(0xffffff, 0.7);
    scene.add(ambientLight);
    const pointLight = new THREE.PointLight(0xffffff, 1.2, 800);
    pointLight.position.set(100, 150, 100);
    scene.add(pointLight);

    // 6. Add Node Meshes
    const nodeMeshes = new Map<string, THREE.Mesh>();
    const simNodes = simulationNodesRef.current;
    const simNodeMap = new Map<string, SimulationNode>(simNodes.map((s) => [s.id, s]));

    sceneNodes.forEach((node) => {
      const positioned = simNodeMap.get(node.id);
      if (!positioned) return;
      const typeCfg = TYPE_CONFIG[node.type] || TYPE_CONFIG.observation;
      // Retracted memories stay in the graph for context, but render dimmed so
      // they never look like active knowledge.
      const dimmed = isRetracted(node);
      const geo = new THREE.SphereGeometry(
        positioned.radius,
        quality.sphereSegments.width,
        quality.sphereSegments.height
      );
      const mat = new THREE.MeshStandardMaterial({
        color: dimmed ? 0x334155 : typeCfg.three,
        emissive: dimmed ? 0x0f172a : typeCfg.emissive,
        emissiveIntensity: dimmed ? 0.1 : 0.5,
        roughness: 0.3,
        metalness: 0.2,
        transparent: dimmed,
        opacity: dimmed ? 0.35 : 1,
      });

      const mesh = new THREE.Mesh(geo, mat);
      mesh.position.set(positioned.x, positioned.y, positioned.z);
      mesh.userData = { nodeId: node.id };
      scene.add(mesh);
      nodeMeshes.set(node.id, mesh);
    });
    nodeMeshesRef.current = nodeMeshes;

    // 7. Add Link Lines
    const linePositions: number[] = [];
    const lineColors: number[] = [];
    sceneLinks.forEach((link) => {
      const a = simNodeMap.get(link.source);
      const b = simNodeMap.get(link.target);
      if (!a || !b) return;

      linePositions.push(a.x, a.y, a.z, b.x, b.y, b.z);
      lineColors.push(0.3, 0.4, 0.5, 0.3, 0.4, 0.5);
    });

    if (linePositions.length > 0) {
      const lineGeo = new THREE.BufferGeometry();
      lineGeo.setAttribute('position', new THREE.Float32BufferAttribute(linePositions, 3));
      lineGeo.setAttribute('color', new THREE.Float32BufferAttribute(lineColors, 3));
      const lineMat = new THREE.LineBasicMaterial({
        vertexColors: true,
        transparent: true,
        opacity: 0.45,
      });
      const linesMesh = new THREE.LineSegments(lineGeo, lineMat);
      scene.add(linesMesh);
    }

    // 8. Raycaster for tapping nodes. Pointer events cover mouse, touch, and
    // pen; a small movement threshold distinguishes a tap from an orbit drag,
    // which is what makes node selection work on a phone.
    const raycaster = new THREE.Raycaster();
    const mouse = new THREE.Vector2();
    let tapStart: { x: number; y: number; at: number } | null = null;

    const pickNodeAt = (clientX: number, clientY: number) => {
      const rect = renderer.domElement.getBoundingClientRect();
      if (!rect.width || !rect.height) return;
      mouse.x = ((clientX - rect.left) / rect.width) * 2 - 1;
      mouse.y = -((clientY - rect.top) / rect.height) * 2 + 1;

      raycaster.setFromCamera(mouse, camera);
      const intersects = raycaster.intersectObjects(Array.from(nodeMeshes.values()));

      if (intersects.length === 0) return;
      const clickedMesh = intersects[0].object as THREE.Mesh;
      const nid = clickedMesh.userData.nodeId;
      const found = simNodes.find((s) => s.id === nid);
      if (found) {
        setSelectedNode(found);
        flyToNode(found);
      }
    };

    const handlePointerDown = (e: PointerEvent) => {
      tapStart = { x: e.clientX, y: e.clientY, at: Date.now() };
    };

    const handlePointerUp = (e: PointerEvent) => {
      if (!tapStart) return;
      const moved = Math.hypot(e.clientX - tapStart.x, e.clientY - tapStart.y);
      const elapsed = Date.now() - tapStart.at;
      tapStart = null;
      if (moved > 10 || elapsed > 700) return;
      pickNodeAt(e.clientX, e.clientY);
    };

    const handlePointerCancel = () => {
      tapStart = null;
    };

    renderer.domElement.addEventListener('pointerdown', handlePointerDown);
    renderer.domElement.addEventListener('pointerup', handlePointerUp);
    renderer.domElement.addEventListener('pointercancel', handlePointerCancel);

    // 9. Resize listener
    const handleResize = () => {
      if (!container || !renderer || !camera) return;
      const w = container.clientWidth;
      const h = container.clientHeight;
      camera.aspect = w / h;
      camera.updateProjectionMatrix();
      renderer.setSize(w, h);
      // A rotation across the 640px breakpoint must not inherit the old ratio.
      renderer.setPixelRatio(graphQuality(w, window.devicePixelRatio || 1).pixelRatio);
    };
    window.addEventListener('resize', handleResize);

    // 10. Animation Loop
    let isRunning = false;
    const stopLoop = () => {
      isRunning = false;
      if (animFrameIdRef.current !== null) {
        cancelAnimationFrame(animFrameIdRef.current);
        animFrameIdRef.current = null;
      }
    };
    const animate = () => {
      if (!isRunning) return;
      animFrameIdRef.current = requestAnimationFrame(animate);

      // Handle Fly-To animation lerp
      if (isFlyingRef.current) {
        camera.position.lerp(targetCamPosRef.current, 0.08);
        controls.target.lerp(targetLookAtRef.current, 0.08);
        if (camera.position.distanceTo(targetCamPosRef.current) < 1.0) {
          isFlyingRef.current = false;
        }
      }

      controls.update();
      renderer.render(scene, camera);
    };
    const startLoop = () => {
      if (isRunning) return;
      isRunning = true;
      animate();
    };

    loopControlRef.current = { start: startLoop, stop: stopLoop };
    if (typeof document === 'undefined' || document.visibilityState !== 'hidden') {
      startLoop();
    }

    return () => {
      stopLoop();
      loopControlRef.current = null;
      window.removeEventListener('resize', handleResize);
      renderer.domElement.removeEventListener('pointerdown', handlePointerDown);
      renderer.domElement.removeEventListener('pointerup', handlePointerUp);
      renderer.domElement.removeEventListener('pointercancel', handlePointerCancel);
      controls.dispose();
      controlsRef.current = null;
      isFlyingRef.current = false;
      nodeMeshesRef.current.clear();
      disposeSceneGraph(scene);
      sceneRef.current = null;
      cameraRef.current = null;
      rendererRef.current = null;
      memMark('gl', 'dispose');
      disposeGraphRenderer(renderer);
      container.replaceChildren();
    };
  }, [mode, sceneNodes, sceneLinks]);

  // Fly-to smooth animation helper
  const flyToNode = useCallback((node: GraphNode) => {
    const simNode = simulationNodesRef.current.find((s) => s.id === node.id);
    if (!simNode) return;

    if (mode === '3d') {
      // Phones draw a capped subset; an omitted node still opens the inspector,
      // it just has no mesh to fly to.
      if (!nodeMeshesRef.current.has(node.id)) return;
      if (cameraRef.current && controlsRef.current) {
        targetLookAtRef.current.set(simNode.x, simNode.y, simNode.z);
        targetCamPosRef.current.set(simNode.x + 10, simNode.y + 15, simNode.z + 45);
        isFlyingRef.current = true;
      }
    } else if (mode === '2d') {
      pan2dRef.current = { x: -simNode.x, y: -simNode.y };
      zoom2dRef.current = 1.3;
      render2D();
    }
  }, [mode]);

  /** Shared selection used by the canvas, the inspector links, and the phone list. */
  const selectNode = useCallback(
    (node: GraphNode) => {
      setSelectedNode(node);
      setNodeListOpen(false);
      flyToNode(node);
    },
    [flyToNode]
  );

  // 2D Canvas Fallback Renderer
  const render2D = useCallback(() => {
    const canvas = canvas2dRef.current;
    if (!canvas) return;
    const ctx = canvas.getContext('2d');
    if (!ctx) return;

    const width = canvas.width;
    const height = canvas.height;
    ctx.clearRect(0, 0, width, height);

    ctx.save();
    ctx.translate(width / 2, height / 2);
    ctx.scale(zoom2dRef.current, zoom2dRef.current);
    ctx.translate(pan2dRef.current.x, pan2dRef.current.y);

    const simNodes = simulationNodesRef.current;
    const nodeMap = new Map<string, SimulationNode>(simNodes.map((s) => [s.id, s]));

    // Draw links
    ctx.lineWidth = 1;
    ctx.strokeStyle = 'rgba(71, 85, 105, 0.4)';
    data.links.forEach((link) => {
      const a = nodeMap.get(link.source);
      const b = nodeMap.get(link.target);
      if (!a || !b) return;

      ctx.beginPath();
      ctx.moveTo(a.x, a.y);
      ctx.lineTo(b.x, b.y);
      ctx.stroke();
    });

    // Draw nodes
    simNodes.forEach((node) => {
      const typeCfg = TYPE_CONFIG[node.type] || TYPE_CONFIG.observation;
      const isSelected = selectedNode?.id === node.id;
      const dimmed = isRetracted(node);
      const isMatch =
        searchQuery &&
        (node.title.toLowerCase().includes(searchQuery.toLowerCase()) ||
          node.id.toLowerCase().includes(searchQuery.toLowerCase()));

      ctx.beginPath();
      ctx.arc(node.x, node.y, node.radius + (isSelected ? 3 : 0), 0, Math.PI * 2);
      ctx.fillStyle = isMatch ? '#ec4899' : dimmed ? '#26314a' : typeCfg.hex;
      ctx.fill();

      if (dimmed && !isSelected && !isMatch) {
        ctx.setLineDash([4, 3]);
        ctx.lineWidth = 1;
        ctx.strokeStyle = 'rgba(148, 163, 184, 0.6)';
        ctx.stroke();
        ctx.setLineDash([]);
      }

      if (isSelected || isMatch) {
        ctx.lineWidth = 2.5;
        ctx.strokeStyle = '#ffffff';
        ctx.stroke();
      }

      // Title label
      if (isSelected || isMatch || node.degree >= 3 || simNodes.length <= 40) {
        ctx.font = '10px ui-sans-serif, system-ui';
        ctx.fillStyle = dimmed ? '#94a3b8' : '#e2e8f0';
        ctx.fillText(node.title.slice(0, 24), node.x + node.radius + 4, node.y + 3);
      }
    });

    ctx.restore();
  }, [data.links, selectedNode, searchQuery]);

  useEffect(() => {
    if (mode === '2d') {
      render2D();
    }
  }, [mode, render2D, selectedNode, searchQuery]);

  // 2D Mouse Event Handlers
  const handle2DMouseDown = (e: React.MouseEvent<HTMLCanvasElement>) => {
    isDragging2dRef.current = true;
    lastMouse2dRef.current = { x: e.clientX, y: e.clientY };
  };

  const handle2DMouseMove = (e: React.MouseEvent<HTMLCanvasElement>) => {
    if (!isDragging2dRef.current) return;
    const dx = e.clientX - lastMouse2dRef.current.x;
    const dy = e.clientY - lastMouse2dRef.current.y;
    lastMouse2dRef.current = { x: e.clientX, y: e.clientY };

    pan2dRef.current.x += dx / zoom2dRef.current;
    pan2dRef.current.y += dy / zoom2dRef.current;
    render2D();
  };

  const handle2DMouseUp = () => {
    isDragging2dRef.current = false;
  };

  const handle2DClick = (e: React.MouseEvent<HTMLCanvasElement>) => {
    const canvas = canvas2dRef.current;
    if (!canvas) return;
    const rect = canvas.getBoundingClientRect();
    const clickX = e.clientX - rect.left - canvas.width / 2;
    const clickY = e.clientY - rect.top - canvas.height / 2;

    const simX = clickX / zoom2dRef.current - pan2dRef.current.x;
    const simY = clickY / zoom2dRef.current - pan2dRef.current.y;

    const clicked = simulationNodesRef.current.find((node) => {
      const dist = Math.hypot(node.x - simX, node.y - simY);
      return dist <= node.radius + 5;
    });

    if (clicked) {
      selectNode(clicked);
    }
  };

  const handle2DWheel = (e: React.WheelEvent<HTMLCanvasElement>) => {
    e.preventDefault();
    const factor = e.deltaY > 0 ? 0.9 : 1.1;
    zoom2dRef.current = Math.min(3.0, Math.max(0.3, zoom2dRef.current * factor));
    render2D();
  };

  const handleRetractSelected = async () => {
    if (!selectedNode) return;
    if (
      !confirm(
        'Stop using this memory? It stays saved, and you can put it back later.'
      )
    ) {
      return;
    }

    const targetId = selectedNode.id;
    setRetractingId(targetId);
    setStatusMessage(null);
    try {
      if (client?.retractMemory) {
        await client.retractMemory(targetId);
      } else {
        await fetch(`/v1/memory/${encodeURIComponent(targetId)}/retract`, { method: 'POST' });
      }
      const graph = await fetchGraph();
      setData(graph);
      setSelectedNode(graph.nodes.find((n) => n.id === targetId) ?? null);
      setStatusMessage('Memory hidden. Put it back');
    } catch (err) {
      alert(err instanceof Error ? err.message : 'Failed to retract memory');
    } finally {
      setRetractingId(null);
    }
  };

  const handleRestoreSelected = async () => {
    if (!selectedNode) return;
    const targetId = selectedNode.id;
    setRestoringId(targetId);
    setStatusMessage(null);
    try {
      let restored: RestoreMemoryResult | null = null;
      if (client?.restoreMemory) {
        restored = await client.restoreMemory(targetId);
      } else {
        const res = await fetch(`/v1/memory/${encodeURIComponent(targetId)}/restore`, {
          method: 'POST',
        });
        const body = (await res.json().catch(() => null)) as {
          status?: RestoreMemoryResult['status'];
          id?: string;
          valid_to?: string | null;
          detail?: string;
        } | null;
        if (!res.ok) {
          throw new Error(body?.detail || 'Failed to restore memory');
        }
        restored =
          body?.status && body.id
            ? { status: body.status, id: body.id, validTo: body.valid_to ?? null }
            : null;
      }
      const graph = await fetchGraph();
      setData(graph);
      setSelectedNode(graph.nodes.find((n) => n.id === targetId) ?? null);
      setStatusMessage(restoreMemoryMessage(restored));
    } catch (err) {
      alert(err instanceof Error ? err.message : 'Failed to restore memory');
    } finally {
      setRestoringId(null);
    }
  };

  // Connected neighbors of selected node
  const connectedLinks = selectedNode
    ? data.links.filter((l) => l.source === selectedNode.id || l.target === selectedNode.id)
    : [];

  const neighbors = selectedNode
    ? connectedLinks.map((link) => {
        const isOutgoing = link.source === selectedNode.id;
        const otherId = isOutgoing ? link.target : link.source;
        const otherNode = data.nodes.find((n) => n.id === otherId);
        return {
          id: otherId,
          title: otherNode?.title || otherId,
          type: otherNode?.type || 'reference',
          kind: link.kind,
          direction: isOutgoing ? 'outgoing' : 'incoming',
        };
      })
    : [];

  // Filtered nodes summary
  const visibleNodes = data.nodes.filter((n) => {
    if (selectedTypeFilter !== 'all' && n.type !== selectedTypeFilter) return false;
    if (searchQuery) {
      const q = searchQuery.toLowerCase();
      return n.title.toLowerCase().includes(q) || n.id.toLowerCase().includes(q);
    }
    return true;
  });

  // A DOM list gives phones (and screen readers) a selection path that does
  // not depend on hitting a tiny 3D sphere with a fingertip.
  const listNodes = [...visibleNodes]
    .sort((a, b) => b.importance - a.importance)
    .slice(0, 120);

  const retractedCount = data.nodes.filter(isRetracted).length;
  const selectedIsRetracted = selectedNode ? isRetracted(selectedNode) : false;

  return (
    <div className="relative w-full rounded-2xl border border-[var(--card-border)] bg-[#0a0f1d] overflow-hidden text-slate-200">
      {/* Control Bar */}
      <div
        data-testid="graph-header"
        className="flex flex-col flex-wrap items-stretch justify-between gap-3 px-4 py-3 bg-[#0d1424] border-b border-slate-800/80 sm:flex-row sm:items-center"
      >
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          <span className="text-sm font-semibold tracking-wide text-potato-400">
            3D Knowledge Graph
          </span>
          <span className="text-xs px-2 py-0.5 rounded-full bg-slate-800 text-slate-400">
            {data.nodes.length} nodes &middot; {data.links.length} links
            {retractedCount > 0 ? ` · ${retractedCount} not in use` : ''}
          </span>
        </div>

        <div className="flex w-full min-w-0 flex-wrap items-center gap-2 sm:w-auto">
          {/* Search input */}
          <input
            type="text"
            placeholder="Search nodes or IDs..."
            value={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
            className="text-xs px-3 py-1.5 rounded-lg bg-slate-900 border border-slate-700/70 focus:outline-none focus:border-potato-500 w-full min-w-0 sm:w-56"
          />

          {/* Mode Switcher */}
          <div className="flex shrink-0 items-center rounded-lg bg-slate-900 p-0.5 border border-slate-800">
            <button
              type="button"
              onClick={() => setMode('3d')}
              className={`shrink-0 px-2.5 py-1 text-xs rounded-md font-medium transition-colors ${
                mode === '3d' ? 'bg-potato-600 text-white shadow-sm' : 'text-slate-400 hover:text-slate-200'
              }`}
            >
              3D WebGL
            </button>
            <button
              type="button"
              onClick={() => setMode('2d')}
              className={`shrink-0 px-2.5 py-1 text-xs rounded-md font-medium transition-colors ${
                mode === '2d' ? 'bg-potato-600 text-white shadow-sm' : 'text-slate-400 hover:text-slate-200'
              }`}
            >
              2D Canvas
            </button>
          </div>

          <button
            type="button"
            data-testid="toggle-node-list"
            aria-expanded={nodeListOpen}
            aria-controls="graph-node-list"
            onClick={() => setNodeListOpen((open) => !open)}
            title="Browse and select nodes"
            className="shrink-0 px-2 py-1.5 text-xs rounded-lg bg-slate-900 border border-slate-800 text-slate-300 hover:text-slate-100 transition-colors"
          >
            ☰ Nodes
          </button>

          <button
            type="button"
            data-testid="graph-reload"
            aria-label="Reload graph"
            title="Reload graph"
            onClick={loadGraph}
            className="shrink-0 p-1.5 rounded-lg bg-slate-900 border border-slate-800 text-slate-400 hover:text-slate-200 transition-colors"
          >
            ↻
          </button>
        </div>
      </div>

      {/* Main Canvas / Viewport Area */}
      {omittedNodeCount > 0 && (
        <div
          data-testid="graph-phone-cap-notice"
          role="status"
          className="border-b border-slate-800/80 bg-slate-900/80 px-4 py-1.5 text-[11px] text-slate-400"
        >
          3D view: showing top {sceneNodes.length} of {data.nodes.length} for phone memory.
          <span className="text-slate-500"> All {data.nodes.length} stay searchable in ☰ Nodes.</span>
        </div>
      )}

      <div className="relative h-[550px] w-full select-none">
        {statusMessage && (
          <div
            role="status"
            className="absolute top-3 left-3 right-3 sm:right-auto z-30 flex items-center justify-between gap-3 rounded-xl border border-slate-700/80 bg-slate-900/95 px-3 py-2 text-xs text-slate-200 shadow-lg backdrop-blur-md"
          >
            <span>{statusMessage}</span>
            <button
              type="button"
              onClick={() => setStatusMessage(null)}
              className="p-0.5 rounded text-slate-400 hover:text-slate-100"
              aria-label="Dismiss status"
            >
              ✕
            </button>
          </div>
        )}

        {loading && (
          <div className="absolute inset-0 z-20 flex flex-col items-center justify-center bg-[#0a0f1d]/80 backdrop-blur-sm">
            <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-potato-500" />
            <p className="mt-3 text-xs text-slate-400">Synthesizing knowledge graph...</p>
          </div>
        )}

        {error && (
          <div className="absolute inset-0 z-20 flex flex-col items-center justify-center p-6 text-center">
            <span className="text-2xl mb-2">⚠️</span>
            <p className="text-sm text-rose-400 font-medium">{error}</p>
            <button onClick={loadGraph} className="mt-3 btn-secondary text-xs px-3 py-1.5">
              Retry
            </button>
          </div>
        )}

        {/* 3D WebGL Container */}
        {mode === '3d' && (
          <div
            ref={container3dRef}
            className="w-full h-full cursor-grab active:cursor-grabbing"
            data-testid="webgl-container"
          />
        )}

        {/* 2D Canvas Fallback */}
        {mode === '2d' && (
          <canvas
            ref={canvas2dRef}
            width={900}
            height={550}
            onMouseDown={handle2DMouseDown}
            onMouseMove={handle2DMouseMove}
            onMouseUp={handle2DMouseUp}
            onClick={handle2DClick}
            onWheel={handle2DWheel}
            className="w-full h-full cursor-grab active:cursor-grabbing block"
            data-testid="canvas-2d"
          />
        )}

        {/* Mobile-friendly node list: a reliable selection path on touch. */}
        {nodeListOpen && (
          <div
            id="graph-node-list"
            data-testid="graph-node-list"
            className="absolute inset-x-2 top-2 bottom-2 sm:inset-x-auto sm:bottom-auto sm:left-3 sm:top-3 sm:w-72 z-20 flex flex-col overflow-hidden rounded-xl border border-slate-700/80 bg-slate-900/95 shadow-2xl backdrop-blur-md"
          >
            <div className="flex items-center justify-between gap-2 border-b border-slate-800 px-3 py-2">
              <div className="min-w-0">
                <p className="text-xs font-semibold text-slate-100">Select a memory</p>
                <p className="text-[10px] text-slate-400">
                  {listNodes.length} of {visibleNodes.length}
                  {visibleNodes.length > listNodes.length ? ' · top by importance' : ''}
                </p>
              </div>
              <button
                type="button"
                onClick={() => setNodeListOpen(false)}
                className="p-1 rounded-lg text-slate-400 hover:bg-slate-800 hover:text-slate-200"
                aria-label="Close node list"
              >
                ✕
              </button>
            </div>
            <div className="min-h-0 flex-1 overflow-y-auto p-1">
              {listNodes.length === 0 ? (
                <p className="px-2 py-3 text-xs text-slate-400">
                  No nodes match the current filter.
                </p>
              ) : (
                listNodes.map((node) => {
                  const cfg = TYPE_CONFIG[node.type] || TYPE_CONFIG.observation;
                  const active = selectedNode?.id === node.id;
                  return (
                    <button
                      key={node.id}
                      type="button"
                      data-testid={`graph-node-option-${node.id}`}
                      aria-current={active ? 'true' : undefined}
                      onClick={() => selectNode(node)}
                      className={`flex w-full items-center gap-2 rounded-lg px-2 py-1.5 text-left transition-colors ${
                        active ? 'bg-potato-600/20' : 'hover:bg-slate-800/70'
                      }`}
                    >
                      <span
                        className="h-2 w-2 shrink-0 rounded-full"
                        style={{
                          backgroundColor:
                            node.status === 'retracted' ? '#64748b' : cfg.hex,
                        }}
                      />
                      <span className="min-w-0 flex-1">
                        <span className="block truncate text-xs text-slate-200">
                          {node.title}
                        </span>
                        <span className="block truncate text-[10px] text-slate-400">
                          {cfg.label}
                          {node.status === 'retracted' ? ' · not in use' : ''}
                        </span>
                      </span>
                    </button>
                  );
                })
              )}
            </div>
          </div>
        )}

        {/* Category Legend Overlay */}
        <div
          data-testid="graph-legend"
          className="absolute bottom-2 left-2 right-2 sm:right-auto sm:bottom-3 sm:left-3 z-10 flex max-h-28 flex-wrap items-center gap-1 overflow-y-auto rounded-xl border border-slate-800/80 bg-slate-900/90 p-1.5 text-[10px] backdrop-blur-md sm:gap-1.5 sm:p-2 sm:text-[11px]"
        >
          {Object.entries(TYPE_CONFIG).map(([typeKey, cfg]) => {
            const count = data.nodes.filter((n) => n.type === typeKey).length;
            return (
              <button
                key={typeKey}
                onClick={() =>
                  setSelectedTypeFilter(selectedTypeFilter === typeKey ? 'all' : typeKey)
                }
                className={`flex items-center gap-1.5 px-2 py-0.5 rounded-md border transition-colors ${
                  selectedTypeFilter === typeKey
                    ? 'border-white text-white font-semibold'
                    : 'border-transparent text-slate-400 hover:text-slate-200'
                }`}
              >
                <span
                  className="w-2 h-2 rounded-full"
                  style={{ backgroundColor: cfg.hex }}
                />
                <span>{cfg.label}</span>
                <span className="text-[10px] opacity-70">({count})</span>
              </button>
            );
          })}
        </div>

        {/* Slide-Over Node Inspector Drawer */}
        {selectedNode && (
          <div
            data-testid="node-inspector-drawer"
            className="absolute top-0 right-0 bottom-0 w-80 sm:w-96 z-30 bg-[#0d1424]/95 backdrop-blur-xl border-l border-slate-800 p-5 overflow-y-auto shadow-2xl flex flex-col justify-between"
          >
            <div>
              {/* Header */}
              <div className="flex items-start justify-between gap-3 pb-3 border-b border-slate-800">
                <div>
                  <h3 className="text-base font-bold text-slate-100 leading-snug">
                    {selectedNode.title}
                  </h3>
                  <p className="text-[11px] font-mono text-slate-400 mt-1 truncate">
                    {selectedNode.id}
                  </p>
                </div>
                <button
                  onClick={() => setSelectedNode(null)}
                  className="p-1 rounded-lg hover:bg-slate-800 text-slate-400 hover:text-slate-200 transition-colors"
                  aria-label="Close drawer"
                >
                  ✕
                </button>
              </div>

              {/* Badges */}
              <div className="flex flex-wrap gap-1.5 mt-4">
                <span
                  className={`text-[11px] font-medium px-2 py-0.5 rounded-full border ${
                    TYPE_CONFIG[selectedNode.type]?.bg || 'bg-slate-800 text-slate-300'
                  }`}
                >
                  {TYPE_CONFIG[selectedNode.type]?.label || selectedNode.type}
                </span>

                <span className="text-[11px] px-2 py-0.5 rounded-full bg-slate-800 border border-slate-700/50 text-amber-400 font-medium">
                  ★ {selectedNode.importance.toFixed(2)}
                </span>

                <span className="text-[11px] px-2 py-0.5 rounded-full bg-slate-800 border border-slate-700/50 text-cyan-400 font-medium">
                  Conf: {Math.round(selectedNode.confidence * 100)}%
                </span>

                <span className="text-[11px] px-2 py-0.5 rounded-full bg-slate-800 border border-slate-700/50 text-slate-300 font-medium">
                  Degree: {selectedNode.degree}
                </span>

                {selectedIsRetracted && (
                  <span className="text-[11px] px-2 py-0.5 rounded-full border border-dashed border-rose-400/60 bg-rose-500/10 text-rose-300 font-medium">
                    Retracted · Not in use
                  </span>
                )}
              </div>

              {/* Project Scope */}
              <div className="mt-4 p-2.5 rounded-lg bg-slate-900/90 border border-slate-800">
                <span className="text-[10px] text-slate-500 uppercase tracking-wider block font-semibold">
                  Project Scope
                </span>
                <span className="text-xs font-mono text-slate-300">{selectedNode.project}</span>
              </div>

              {/* Connected Neighbors */}
              <div className="mt-5">
                <h4 className="text-xs font-semibold uppercase tracking-wider text-slate-400 mb-2">
                  Connected Relationships ({neighbors.length})
                </h4>
                {neighbors.length === 0 ? (
                  <p className="text-xs text-slate-500 italic">No direct links connected to this node.</p>
                ) : (
                  <div className="space-y-1.5 max-h-48 overflow-y-auto pr-1">
                    {neighbors.map((nb, idx) => (
                      <div
                        key={idx}
                        className="flex items-center justify-between gap-2 p-2 rounded-lg bg-slate-900/60 border border-slate-800/80 hover:border-slate-700 transition-colors"
                      >
                        <div className="truncate flex-1">
                          <span className="text-xs font-medium text-slate-200 block truncate">
                            {nb.title}
                          </span>
                          <span className="text-[10px] text-slate-400 font-mono">
                            {nb.direction === 'outgoing' ? '→' : '←'} {nb.kind}
                          </span>
                        </div>
                        <button
                          onClick={() => {
                            const target = data.nodes.find((n) => n.id === nb.id);
                            if (target) {
                              selectNode(target);
                            }
                          }}
                          className="px-2 py-1 text-[10px] rounded bg-potato-600/30 hover:bg-potato-600 text-potato-300 hover:text-white transition-colors"
                        >
                          Focus
                        </button>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            </div>

            {/* Actions Footer */}
            <div className="pt-4 border-t border-slate-800 mt-4">
              <p className="text-[11px] text-slate-400 mb-2">
                {selectedIsRetracted
                  ? 'This memory is saved but not in use. Put it back to let the agent use it again.'
                  : 'It stays saved — you can put it back later. The agent just stops using it.'}
              </p>
              <div className="flex items-center justify-between gap-2">
                <button
                  onClick={() => flyToNode(selectedNode)}
                  className="btn-secondary text-xs px-3 py-1.5 flex-1"
                >
                  Fly To Node
                </button>

                {selectedIsRetracted ? (
                  <button
                    onClick={handleRestoreSelected}
                    disabled={restoringId === selectedNode.id}
                    className="px-3 py-1.5 text-xs rounded-lg bg-emerald-500/20 text-emerald-300 hover:bg-emerald-500 hover:text-white border border-emerald-500/30 transition-colors disabled:opacity-50"
                  >
                    {restoringId === selectedNode.id ? 'Putting back...' : 'Put back'}
                  </button>
                ) : (
                  <button
                    onClick={handleRetractSelected}
                    disabled={retractingId === selectedNode.id}
                    className="px-3 py-1.5 text-xs rounded-lg bg-rose-500/20 text-rose-400 hover:bg-rose-500 hover:text-white border border-rose-500/30 transition-colors disabled:opacity-50"
                  >
                    {retractingId === selectedNode.id ? 'Hiding...' : 'Stop using this memory'}
                  </button>
                )}
              </div>
            </div>
          </div>
        )}
      </div>
    </div>
  );
}

export default MemoryGraphView;
