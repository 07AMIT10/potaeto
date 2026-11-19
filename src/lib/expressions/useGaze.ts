'use client';

import { useRef, useCallback, useEffect, useState, type RefObject } from 'react';

// ---------------------------------------------------------------------------
// Constants
// ---------------------------------------------------------------------------

/** Max pixel offset for the pupil. */
const MAX_OFFSET = 1;

/** Smoothing factor — lower = more lag (0..1). */
const SMOOTHING = 0.08;

/** Ignore sub-pixel target movement; a stationary cursor must not re-render. */
const MIN_GAZE_DELTA = 0.01;

/** ~15 fps is enough for gaze and far cheaper than a permanent 60 fps loop. */
export const FRAME_BUDGET_MS = 1000 / 15;

// ---------------------------------------------------------------------------
// Hook
// ---------------------------------------------------------------------------

/**
 * Tracks the user's cursor position or a specified target override (such as the Vision Companion HUD)
 * relative to an avatar element and returns normalized gaze direction values.
 *
 * - `gazeX`: –1 (target far left) → 0 (centered) → 1 (target far right)
 * - `gazeY`: –1 (target above) → 0 (centered) → 1 (target below)
 *
 * Uses requestAnimationFrame-throttled interpolation at ~15 fps with idle
 * skipping, and stops entirely while the app is hidden.
 * When `targetOverride` is supplied, pupils smoothly interpolate towards that screen coordinate.
 */
export function useGaze(
  avatarRef: RefObject<HTMLElement | SVGElement | null>,
  targetOverride?: { x: number; y: number } | null,
): { gazeX: number; gazeY: number } {
  const [gaze, setGaze] = useState({ gazeX: 0, gazeY: 0 });

  // Mutable state for smooth interpolation (no re-renders).
  const targetRef = useRef({ x: 0, y: 0 });
  const currentRef = useRef({ x: 0, y: 0 });
  const rafRef = useRef<number>(0);
  const isRunningRef = useRef(false);
  const lastEmitRef = useRef({ x: 0, y: 0 });
  const lastFrameAtRef = useRef(0);

  // -----------------------------------------------------------------------
  // Interpolation loop.
  // -----------------------------------------------------------------------
  const tick = useCallback((now: number) => {
    if (document.visibilityState === 'hidden') {
      isRunningRef.current = false;
      return;
    }

    rafRef.current = requestAnimationFrame(tick);

    if (now - lastFrameAtRef.current < FRAME_BUDGET_MS) return;
    lastFrameAtRef.current = now;

    const cur = currentRef.current;
    const tgt = targetRef.current;

    cur.x += (tgt.x - cur.x) * SMOOTHING;
    cur.y += (tgt.y - cur.y) * SMOOTHING;

    // Clamp.
    cur.x = Math.max(-MAX_OFFSET, Math.min(MAX_OFFSET, cur.x));
    cur.y = Math.max(-MAX_OFFSET, Math.min(MAX_OFFSET, cur.y));

    // Nothing moved enough to justify a React render.
    if (
      Math.abs(cur.x - lastEmitRef.current.x) < MIN_GAZE_DELTA &&
      Math.abs(cur.y - lastEmitRef.current.y) < MIN_GAZE_DELTA
    ) {
      return;
    }

    lastEmitRef.current = { x: cur.x, y: cur.y };
    setGaze({ gazeX: cur.x, gazeY: cur.y });
  }, []);

  // -----------------------------------------------------------------------
  // Visibility: never burn frames on a hidden WebView.
  // -----------------------------------------------------------------------
  useEffect(() => {
    const start = () => {
      if (isRunningRef.current) return;
      if (document.visibilityState === 'hidden') return;
      isRunningRef.current = true;
      lastFrameAtRef.current = 0;
      rafRef.current = requestAnimationFrame(tick);
    };
    const stop = () => {
      if (rafRef.current) cancelAnimationFrame(rafRef.current);
      rafRef.current = 0;
      isRunningRef.current = false;
    };
    const onVisibilityChange = () => {
      if (document.visibilityState === 'hidden') stop();
      else start();
    };

    document.addEventListener('visibilitychange', onVisibilityChange);
    window.addEventListener('pagehide', stop);
    window.addEventListener('pageshow', start);

    return () => {
      document.removeEventListener('visibilitychange', onVisibilityChange);
      window.removeEventListener('pagehide', stop);
      window.removeEventListener('pageshow', start);
      stop();
    };
  }, [tick]);

  // -----------------------------------------------------------------------
  // Target position tracking (override or mouse event).
  // -----------------------------------------------------------------------
  useEffect(() => {
    // If targetOverride is provided (e.g. Vision Companion HUD screen position),
    // point gaze directly towards the target.
    if (targetOverride) {
      const el = avatarRef.current;
      if (el) {
        const rect = el.getBoundingClientRect();
        const centerX = rect.left + rect.width / 2;
        const centerY = rect.top + rect.height / 2;

        const dx = targetOverride.x - centerX;
        const dy = targetOverride.y - centerY;

        const range = 300;
        targetRef.current = {
          x: Math.max(-1, Math.min(1, dx / range)),
          y: Math.max(-1, Math.min(1, dy / range)),
        };
      }
    }

    const handleMouseMove = (e: MouseEvent) => {
      // If target override is active, ignore general mouse cursor
      if (targetOverride) return;

      const el = avatarRef.current;
      if (!el) return;

      const rect = el.getBoundingClientRect();
      const centerX = rect.left + rect.width / 2;
      const centerY = rect.top + rect.height / 2;

      // Direction vector, normalized to viewport-relative scale.
      const dx = e.clientX - centerX;
      const dy = e.clientY - centerY;

      // Normalize: clamp to ±1 over a "range" of 300px.
      const range = 300;
      targetRef.current = {
        x: Math.max(-1, Math.min(1, dx / range)),
        y: Math.max(-1, Math.min(1, dy / range)),
      };
    };

    // Use passive listener for performance.
    window.addEventListener('mousemove', handleMouseMove, { passive: true });

    // Start RAF loop only while visible and not already running.
    if (!isRunningRef.current && document.visibilityState !== 'hidden') {
      isRunningRef.current = true;
      lastFrameAtRef.current = 0;
      rafRef.current = requestAnimationFrame(tick);
    }

    return () => {
      window.removeEventListener('mousemove', handleMouseMove);
      if (rafRef.current) cancelAnimationFrame(rafRef.current);
      isRunningRef.current = false;
    };
  }, [avatarRef, targetOverride, tick]);

  return gaze;
}
