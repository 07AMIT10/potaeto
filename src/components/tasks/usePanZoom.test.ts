import { describe, expect, it } from 'vitest';
import type { WorkflowNode } from '@/lib/workflow/types';
import { fitView, panBy, zoomAt } from './usePanZoom';

describe('usePanZoom transforms', () => {
  it('fits an 870px-wide graph into a 360px viewport', () => {
    const view = fitView(
      [{ id: 'a', position: { x: 690, y: 80 } } as WorkflowNode],
      360,
      520
    );
    expect(view.scale).toBeLessThan(1);
    expect(view.x + (690 + 180) * view.scale).toBeLessThanOrEqual(360);
  });

  it('never zooms past 100% when the graph already fits', () => {
    const view = fitView(
      [{ id: 'a', position: { x: 10, y: 10 } } as WorkflowNode],
      1200,
      800
    );
    expect(view.scale).toBe(1);
  });

  it('centers the fitted graph in the viewport', () => {
    const view = fitView(
      [
        { id: 'a', position: { x: 0, y: 0 } } as WorkflowNode,
        { id: 'b', position: { x: 690, y: 0 } } as WorkflowNode,
      ],
      360,
      520
    );
    const graphWidth = 690 + 180;
    expect(view.x).toBeGreaterThan(0);
    expect(view.x * 2 + graphWidth * view.scale).toBeCloseTo(360, 5);
  });

  it('keeps the zoom anchor point fixed', () => {
    const view = { x: 10, y: 20, scale: 1 };
    const point = { x: 200, y: 150 };
    const zoomed = zoomAt(view, 0.5, point);

    const before = (point.x - view.x) / view.scale;
    const after = (point.x - zoomed.x) / zoomed.scale;
    expect(after).toBeCloseTo(before, 5);
    expect(zoomed.scale).toBeCloseTo(1.5, 5);
  });

  it('pans by a pointer delta without changing scale', () => {
    expect(panBy({ x: 10, y: 20, scale: 0.8 }, 5, -7)).toEqual({
      x: 15,
      y: 13,
      scale: 0.8,
    });
  });

  it('ignores nodes without a finite position instead of producing NaN', () => {
    const apiNodes = [
      { id: 'a' },
      { id: 'b', position: { x: Number.NaN, y: 10 } },
    ] as unknown as WorkflowNode[];

    const view = fitView(apiNodes, 360, 520);

    expect(Number.isFinite(view.x)).toBe(true);
    expect(Number.isFinite(view.y)).toBe(true);
    expect(Number.isFinite(view.scale)).toBe(true);

    const positioned = fitView(
      [{ id: 'a', position: { x: 10, y: 10 } } as WorkflowNode, ...apiNodes],
      1200,
      800
    );
    expect(positioned).toEqual(fitView([{ id: 'a', position: { x: 10, y: 10 } } as WorkflowNode], 1200, 800));
  });
});
