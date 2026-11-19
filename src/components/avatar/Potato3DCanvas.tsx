'use client';

import React, { useEffect, useRef, useState, useImperativeHandle, forwardRef } from 'react';
import * as THREE from 'three';
import { createPotatoAvatar, type PotatoAvatar3D, type VisemeName } from '@/lib/avatar/potato-mesh';
import { PotatoPhysicsController, triggerHapticPoke } from '@/lib/avatar/potato-physics';
import { AvatarFace } from '@/components/AvatarFace';
import type { ExpressionState } from '@/lib/expressions/types';
import { CoreClient } from '@/lib/core/client';
import { coreBaseUrl, useCore } from '@/components/providers/CoreProvider';
import { useAppVisibility } from '@/lib/platform/useAppVisibility';
import { memMark } from '@/lib/perf/mem-markers';

export interface Potato3DCanvasHandle {
  nod: (durationMs?: number) => void;
  reactBargeIn: (durationMs?: number) => void;
  wave: (durationMs?: number) => void;
  getAvatar: () => PotatoAvatar3D | null;
}

export interface Potato3DCanvasProps {
  expression?: ExpressionState;
  mouthOpenOverride?: number;
  isTalking?: boolean;
  className?: string;
  width?: number | string;
  height?: number | string;
  interactive?: boolean;
  onPoke?: () => void;
  duplexNodTrigger?: number;
  duplexBargeInTrigger?: number;
  duplexWaveTrigger?: number;
  robotPan?: number;
  robotTilt?: number;
  isRobotWaving?: boolean;
  targetGaze?: { x: number; y: number } | null;
  onAvatarReady?: (avatar: PotatoAvatar3D) => void;
  client?: CoreClient;
}

function checkWebGLSupport(): boolean {
  if (typeof window === 'undefined') return false;
  if (typeof process !== 'undefined' && process.env?.NODE_ENV === 'test') return false;
  try {
    const canvas = document.createElement('canvas');
    return Boolean(
      typeof window !== 'undefined' &&
        'WebGLRenderingContext' in window &&
        (canvas.getContext('webgl') || canvas.getContext('experimental-webgl') || canvas.getContext('webgl2'))
    );
  } catch {
    return false;
  }
}

function createContactShadowTexture(): THREE.CanvasTexture | null {
  if (typeof document === 'undefined') return null;
  if (typeof process !== 'undefined' && process.env?.NODE_ENV === 'test') return null;
  try {
    const c = document.createElement('canvas');
    c.width = 64;
    c.height = 64;
    const ctx = c.getContext('2d');
    if (!ctx) return null;
    const grad = ctx.createRadialGradient(32, 32, 0, 32, 32, 32);
    grad.addColorStop(0, 'rgba(45, 28, 16, 0.4)');
    grad.addColorStop(0.55, 'rgba(45, 28, 16, 0.14)');
    grad.addColorStop(1, 'rgba(45, 28, 16, 0)');
    ctx.fillStyle = grad;
    ctx.fillRect(0, 0, 64, 64);

    return new THREE.CanvasTexture(c);
  } catch {
    return null;
  }
}

export const Potato3DCanvas = forwardRef<Potato3DCanvasHandle, Potato3DCanvasProps>(
  function Potato3DCanvas(
    {
      expression = 'idle',
      mouthOpenOverride,
      isTalking = false,
      className = '',
      width = '100%',
      height = 240,
      interactive = true,
      onPoke,
      duplexNodTrigger,
      duplexBargeInTrigger,
      duplexWaveTrigger,
      robotPan,
      robotTilt,
      isRobotWaving,
      targetGaze,
      onAvatarReady,
      client: propClient,
    }: Potato3DCanvasProps,
    ref
  ) {
    let fallbackClient: CoreClient | null = null;
    try {
      fallbackClient = useCore().client;
    } catch {
      // Rendered outside CoreProvider (e.g. testing or standalone)
      fallbackClient = null;
    }
    const clientRef = useRef<CoreClient | null>(null);
    if (!clientRef.current) {
      clientRef.current = propClient || fallbackClient || new CoreClient({ baseUrl: coreBaseUrl() });
    }

    const containerRef = useRef<HTMLDivElement>(null);
    const canvasRef = useRef<HTMLCanvasElement>(null);
    const avatarRef = useRef<PotatoAvatar3D | null>(null);
    const totalTimeRef = useRef<number>(0);
    const waveEndTimeRef = useRef<number>(0);
    const loopControlRef = useRef<{ start: () => void; stop: () => void } | null>(null);
    const [hasWebGL, setHasWebGL] = useState(() => checkWebGLSupport());

    // A hidden WebView must not keep rendering the mascot. The GL effect
    // installs start/stop controls; this callback only flips them.
    useAppVisibility((isHidden) => {
      if (isHidden) loopControlRef.current?.stop();
      else loopControlRef.current?.start();
    });

    useImperativeHandle(
      ref,
      () => ({
        nod: (durationMs?: number) => {
          avatarRef.current?.nod(durationMs);
        },
        reactBargeIn: (durationMs?: number) => {
          avatarRef.current?.reactBargeIn(durationMs);
        },
        wave: (durationMs?: number) => {
          waveEndTimeRef.current = totalTimeRef.current + (durationMs ? durationMs / 1000 : 1.2);
        },
        getAvatar: () => avatarRef.current,
      }),
      []
    );

    // Watch prop triggers
    const prevNodRef = useRef(duplexNodTrigger);
    useEffect(() => {
      if (duplexNodTrigger !== undefined && duplexNodTrigger !== prevNodRef.current) {
        avatarRef.current?.nod();
        prevNodRef.current = duplexNodTrigger;
      }
    }, [duplexNodTrigger]);

    const prevBargeInRef = useRef(duplexBargeInTrigger);
    useEffect(() => {
      if (duplexBargeInTrigger !== undefined && duplexBargeInTrigger !== prevBargeInRef.current) {
        avatarRef.current?.reactBargeIn();
        prevBargeInRef.current = duplexBargeInTrigger;
      }
    }, [duplexBargeInTrigger]);

    const prevWaveRef = useRef(duplexWaveTrigger);
    useEffect(() => {
      if (duplexWaveTrigger !== undefined && duplexWaveTrigger !== prevWaveRef.current) {
        waveEndTimeRef.current = totalTimeRef.current + 1.2;
        prevWaveRef.current = duplexWaveTrigger;
      }
    }, [duplexWaveTrigger]);

    // References for live props inside the render loop
    const propsRef = useRef({
      expression,
      mouthOpenOverride,
      isTalking,
      onPoke,
      robotPan,
      robotTilt,
      isRobotWaving,
      targetGaze,
    });
    propsRef.current = {
      expression,
      mouthOpenOverride,
      isTalking,
      onPoke,
      robotPan,
      robotTilt,
      isRobotWaving,
      targetGaze,
    };

  useEffect(() => {
    if (!checkWebGLSupport()) {
      setHasWebGL(false);
    }
  }, []);

  useEffect(() => {
    if (!hasWebGL) return;
    const canvas = canvasRef.current;
    const container = containerRef.current;
    if (!canvas || !container) return;

    let renderer: THREE.WebGLRenderer;
    try {
      renderer = new THREE.WebGLRenderer({
        canvas,
        alpha: true,
        antialias: true,
        powerPreference: 'high-performance',
      });
    } catch {
      setHasWebGL(false);
      return;
    }

    renderer.setPixelRatio(Math.min(typeof window !== 'undefined' ? window.devicePixelRatio || 1 : 1, 2));
    renderer.toneMapping = THREE.ACESFilmicToneMapping;
    renderer.toneMappingExposure = 1.05;
    memMark('gl', 'create');

    const scene = new THREE.Scene();
    const camera = new THREE.PerspectiveCamera(36, 1, 0.1, 100);
    camera.position.set(0, 0.04, 2.75);

    // Studio Lighting
    const ambientLight = new THREE.AmbientLight(0xfff5ea, 0.95);
    scene.add(ambientLight);

    const keyLight = new THREE.DirectionalLight(0xfffaee, 1.45);
    keyLight.position.set(2.4, 3.2, 3.0);
    scene.add(keyLight);

    const rimLight = new THREE.DirectionalLight(0x98c6ff, 0.65);
    rimLight.position.set(-2.4, 1.6, -2.2);
    scene.add(rimLight);

    // Warm golden halo back light for living 3D character glow (subsurface look)
    const backHaloLight = new THREE.PointLight(0xffbe76, 1.35, 6);
    backHaloLight.position.set(0, 0.6, -1.8);
    scene.add(backHaloLight);

    const underBounceLight = new THREE.PointLight(0xffdfb8, 0.50, 5);
    underBounceLight.position.set(0, -1.4, 1.0);
    scene.add(underBounceLight);

    // Contact shadow plane
    const shadowTex = createContactShadowTexture();
    const shadowGeo = new THREE.PlaneGeometry(1.8, 1.8);
    const shadowMat = new THREE.MeshBasicMaterial({
      map: shadowTex,
      transparent: true,
      opacity: 0.85,
      depthWrite: false,
    });
    const shadowMesh = new THREE.Mesh(shadowGeo, shadowMat);
    shadowMesh.rotation.x = -Math.PI / 2;
    shadowMesh.position.y = -0.84;
    scene.add(shadowMesh);

    // 3D Potato Avatar
    let avatar: PotatoAvatar3D;
    try {
      avatar = createPotatoAvatar();
      avatarRef.current = avatar;
      onAvatarReady?.(avatar);
      scene.add(avatar.group);
    } catch {
      setHasWebGL(false);
      memMark('gl', 'dispose');
      renderer.dispose();
      return;
    }

    // Physics Simulation Engine
    const physics = new PotatoPhysicsController();

    // Resize handling
    const updateSize = () => {
      const rect = container.getBoundingClientRect();
      const w = Math.max(rect.width, 100);
      const h = Math.max(rect.height || (typeof height === 'number' ? height : 360), 100);
      camera.aspect = w / h;
      camera.updateProjectionMatrix();
      renderer.setSize(w, h, false);
    };
    updateSize();

    const resizeObserver = new ResizeObserver(() => {
      updateSize();
    });
    resizeObserver.observe(container);

    // Pointer interaction variables
    let isPointerDown = false;
    let startX = 0;
    let startY = 0;

    const onPointerDown = (e: PointerEvent) => {
      if (!interactive) return;
      isPointerDown = true;
      startX = e.clientX;
      startY = e.clientY;
      physics.startDrag();
      physics.poke(-2.5);
      triggerHapticPoke();
      propsRef.current.onPoke?.();
      void clientRef.current?.robotExpress('curious').catch(() => {});
      try {
        canvas.setPointerCapture(e.pointerId);
      } catch {
        // Pointer capture fallback
      }
    };

    const onPointerMove = (e: PointerEvent) => {
      const rect = container.getBoundingClientRect();
      // Gaze coordinates (-1 to 1)
      const gx = ((e.clientX - rect.left) / rect.width) * 2 - 1;
      const gy = -(((e.clientY - rect.top) / rect.height) * 2 - 1);
      physics.setTargetGaze(gx, gy);

      if (isPointerDown) {
        const dx = e.clientX - startX;
        const dy = e.clientY - startY;
        physics.drag(dx, dy);
      }
    };

    const onPointerUp = (e: PointerEvent) => {
      if (isPointerDown) {
        isPointerDown = false;
        physics.releaseDrag();
        try {
          canvas.releasePointerCapture(e.pointerId);
        } catch {
          // Fallback
        }
      }
    };

    // Global window gaze tracking when pointer hovers anywhere
    const onWindowPointerMove = (e: MouseEvent) => {
      if (isPointerDown) return;
      const rect = container.getBoundingClientRect();
      const gx = ((e.clientX - rect.left) / rect.width) * 2 - 1;
      const gy = -(((e.clientY - rect.top) / rect.height) * 2 - 1);
      physics.setTargetGaze(gx, gy);
    };

    canvas.addEventListener('pointerdown', onPointerDown);
    canvas.addEventListener('pointermove', onPointerMove);
    canvas.addEventListener('pointerup', onPointerUp);
    canvas.addEventListener('pointercancel', onPointerUp);
    if (typeof window !== 'undefined') {
      window.addEventListener('mousemove', onWindowPointerMove, { passive: true });
    }

    // Animation Render Loop
    let animId = 0;
    let running = false;
    const clock = new THREE.Clock();
    let totalTime = 0;

    const stopLoop = () => {
      running = false;
      if (animId) {
        cancelAnimationFrame(animId);
        animId = 0;
      }
    };

    const animate = () => {
      if (!running) return;
      animId = requestAnimationFrame(animate);
      const dt = clock.getDelta();
      totalTime += dt;
      totalTimeRef.current = totalTime;
      const state = physics.update(dt);

      if (propsRef.current.targetGaze && !isPointerDown) {
        physics.setTargetGaze(propsRef.current.targetGaze.x, propsRef.current.targetGaze.y);
      }

      const {
        expression: expr,
        mouthOpenOverride: mouthOpen,
        isTalking: talking,
        robotPan,
        robotTilt,
        isRobotWaving,
      } = propsRef.current;
      const reactions = avatar.updateReactions(dt);

      // Talking bounce & expressive head tilts
      let talkingBounceY = 0;
      let talkingTiltZ = 0;
      let talkingTiltX = 0;

      if (talking && !reactions.bargeInActive) {
        talkingBounceY = Math.sin(totalTime * 11) * 0.025;
        talkingTiltZ = Math.sin(totalTime * 5.5) * 0.035;
        talkingTiltX = Math.sin(totalTime * 11) * 0.018;
      }

      // Mascot orientation mirrors physical robot telemetry yaw/pitch (s_pan, s_tilt)
      let panRad = 0;
      let tiltRad = 0;
      if (robotPan !== undefined && robotPan !== null) {
        panRad = THREE.MathUtils.degToRad(robotPan - 90);
      }
      if (robotTilt !== undefined && robotTilt !== null) {
        tiltRad = THREE.MathUtils.degToRad(robotTilt - 90);
      }

      // Apply physics state + talking offsets + duplex reactions + physical robot orientation
      avatar.group.position.y = talkingBounceY;
      avatar.group.scale.set(state.scale.x, state.scale.y, state.scale.z);
      avatar.group.rotation.set(
        state.rotation.x + talkingTiltX + reactions.nodPitchX + tiltRad,
        state.rotation.y + panRad,
        state.rotation.z + talkingTiltZ + reactions.bargeInTiltZ
      );
      avatar.setBlink(state.blinkFactor);
      avatar.setGaze(state.gaze.x, state.gaze.y);

      // Sprout springiness secondary animation with inertia
      avatar.updateSprout(dt, state.rotation.z + talkingTiltZ + reactions.bargeInTiltZ);

      // Cute arm gestures (physical wave gesture triggers on-screen wave gesture)
      const isWaving = Boolean(isRobotWaving || totalTime < waveEndTimeRef.current);
      if (isWaving) {
        avatar.setArmGesture('wave', totalTime);
      } else if (talking && !reactions.bargeInActive) {
        avatar.setArmGesture('talking', totalTime);
      } else {
        avatar.setArmGesture('idle', totalTime);
      }

      if (reactions.bargeInActive) {
        // Barge-in instant reaction: eyebrows high, mouth snaps shut to rest immediately
        avatar.setEyebrows('surprised');
        avatar.resetVisemes();
        avatar.setViseme('rest', 1.0);
      } else {
        // Expressive eyebrow shapes
        avatar.setEyebrows(expr);

        // Determine active viseme
        avatar.resetVisemes();

        if (talking || (mouthOpen !== undefined && mouthOpen > 0.15)) {
          const openAperture = mouthOpen ?? (0.65 + Math.sin(totalTime * 13) * 0.25);
          avatar.setViseme('open', openAperture);
        } else {
          let viseme: VisemeName = 'rest';
          let influence = 0.8;

          switch (expr) {
            case 'happy':
            case 'amused':
            case 'excited':
              viseme = 'happy';
              influence = 0.95;
              break;
            case 'thoughtful':
            case 'sleepy':
              viseme = 'pursed';
              influence = 0.85;
              break;
            case 'mischievous':
            case 'surprised':
            case 'confused':
              viseme = 'smirk';
              influence = 0.85;
              break;
            default:
              viseme = 'rest';
              influence = 0.8;
              break;
          }
          avatar.setViseme(viseme, influence);
        }
      }

      renderer.render(scene, camera);
    };

    const startLoop = () => {
      if (running) return;
      running = true;
      // Discard time spent hidden so physics does not jump on resume.
      clock.getDelta();
      animate();
    };

    loopControlRef.current = { start: startLoop, stop: stopLoop };
    if (typeof document === 'undefined' || document.visibilityState !== 'hidden') {
      startLoop();
    }

    return () => {
      stopLoop();
      loopControlRef.current = null;
      resizeObserver.disconnect();
      canvas.removeEventListener('pointerdown', onPointerDown);
      canvas.removeEventListener('pointermove', onPointerMove);
      canvas.removeEventListener('pointerup', onPointerUp);
      canvas.removeEventListener('pointercancel', onPointerUp);
      if (typeof window !== 'undefined') {
        window.removeEventListener('mousemove', onWindowPointerMove);
      }

      avatarRef.current = null;
      avatar.dispose();
      shadowGeo.dispose();
      shadowMat.dispose();
      if (shadowTex) shadowTex.dispose();
      memMark('gl', 'dispose');
      renderer.dispose();
    };
  }, [hasWebGL, height, interactive]);

  if (!hasWebGL) {
    const avatarPx = typeof height === 'number' ? Math.min(height, 240) : 220;
    return (
      <div
        className={`flex items-center justify-center p-4 cursor-pointer select-none ${className}`}
        style={{ width, height }}
        data-testid="potato-2d-fallback"
        onClick={() => {
          if (!interactive) return;
          triggerHapticPoke();
          onPoke?.();
          void clientRef.current?.robotExpress('curious').catch(() => {});
        }}
      >
        <AvatarFace
          template="potato"
          expression={expression}
          mouthOpenOverride={mouthOpenOverride}
          size={avatarPx}
        />
      </div>
    );
  }

  return (
    <div
      ref={containerRef}
      className={`relative flex items-center justify-center select-none touch-none overflow-hidden ${className}`}
      style={{ width, height }}
      data-testid="potato-3d-canvas-container"
    >
      <canvas
        ref={canvasRef}
        className="w-full h-full cursor-grab active:cursor-grabbing outline-none"
        aria-label="Interactive 3D Potato Avatar. Drag to wobble, click to poke."
        role="img"
      />
    </div>
  );
});
