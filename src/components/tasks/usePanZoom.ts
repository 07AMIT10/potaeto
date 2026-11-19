/**
 * Pure pan/zoom transforms for the visual DAG canvas.
 *
 * The canvas is one world coordinate space; a `ViewTransform` maps world units
 * to screen pixels (`screen = world * scale + translate`). These helpers are
 * intentionally React-free so they can be unit-tested and reused by the
 * pointer handlers in `WorkflowCanvas`.
 */

import type { WorkflowNode } from '@/lib/workflow/types';
import { isFinitePosition } from '@/lib/workflow/layout';

export interface ViewTransform {
  x: number;
  y: number;
  scale: number;
}

export const NODE_WIDTH = 180;
export const NODE_HEIGHT = 80;

/** Smallest useful scale; fit-to-view can go below the old fixed 50% limit. */
export const MIN_SCALE = 0.1;
export const MAX_SCALE = 2;

function clampScale(scale: number): number {
  return Math.min(MAX_SCALE, Math.max(MIN_SCALE, scale));
}

/**
 * Compute a centered transform that shows every node.
 *
 * The world origin is included in the bounds so a graph laid out away from
 * `(0, 0)` is still fully visible instead of being cropped at the top-left.
 * Never zooms past 100%.
 */
export function fitView(
  nodes: WorkflowNode[],
  width: number,
  height: number,
  padding = 24
): ViewTransform {
  if (nodes.length === 0 || width <= 0 || height <= 0) {
    return { x: 0, y: 0, scale: 1 };
  }

  let minX = 0;
  let minY = 0;
  let maxX = 0;
  let maxY = 0;
  for (const node of nodes) {
    // A raw API-shaped node may have no position at all; skip it rather than
    // poisoning the bounds (and the resulting transform) with NaN.
    if (!isFinitePosition(node?.position)) continue;
    const { x, y } = node.position;
    minX = Math.min(minX, x);
    minY = Math.min(minY, y);
    maxX = Math.max(maxX, x + NODE_WIDTH);
    maxY = Math.max(maxY, y + NODE_HEIGHT);
  }

  const graphWidth = Math.max(NODE_WIDTH, maxX - minX);
  const graphHeight = Math.max(NODE_HEIGHT, maxY - minY);
  const availableWidth = Math.max(1, width - padding * 2);
  const availableHeight = Math.max(1, height - padding * 2);

  const scale = clampScale(
    Math.min(1, availableWidth / graphWidth, availableHeight / graphHeight)
  );

  return {
    x: (width - graphWidth * scale) / 2 - minX * scale,
    y: (height - graphHeight * scale) / 2 - minY * scale,
    scale,
  };
}

/** Translate the view by a screen-space delta. */
export function panBy(view: ViewTransform, dx: number, dy: number): ViewTransform {
  return { x: view.x + dx, y: view.y + dy, scale: view.scale };
}

/**
 * Change the zoom by `delta` while keeping the world point under `point`
 * pinned to that screen position.
 */
export function zoomAt(
  view: ViewTransform,
  delta: number,
  point: { x: number; y: number }
): ViewTransform {
  const scale = clampScale(view.scale + delta);
  if (view.scale <= 0) {
    return { x: point.x, y: point.y, scale };
  }
  const ratio = scale / view.scale;
  return {
    x: point.x - (point.x - view.x) * ratio,
    y: point.y - (point.y - view.y) * ratio,
    scale,
  };
}
