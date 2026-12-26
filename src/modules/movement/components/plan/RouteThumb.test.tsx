import { cleanup, render } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import type { PlannedRouteGeometry } from '@/modules/movement/lib/types';
import { RouteThumb } from './RouteThumb';

afterEach(cleanup);

describe('RouteThumb', () => {
  it('projects lon/lat into an aspect-correct, decorative SVG trace', () => {
    const geometry: PlannedRouteGeometry = {
      type: 'LineString',
      coordinates: [[0, 60], [2, 60], [2, 61]],
    };
    const { container } = render(<RouteThumb geometry={geometry} />);
    const svg = container.querySelector('svg');

    expect(svg).toHaveAttribute('aria-hidden', 'true');
    expect(svg).toHaveAttribute('viewBox', '0 0 120 72');
    expect(container.querySelector('polyline')).toHaveAttribute(
      'points',
      '30.45,66.00 89.55,66.00 89.55,6.00',
    );
    expect(container.querySelectorAll('circle')).toHaveLength(2);
  });

  it('keeps an empty thumbnail harmless and ignores invalid coordinates', () => {
    const { container, rerender } = render(
      <RouteThumb geometry={{ type: 'LineString', coordinates: [] }} />,
    );
    expect(container.querySelector('svg')).toHaveAttribute('aria-hidden', 'true');
    expect(container.querySelector('polyline')).not.toBeInTheDocument();

    rerender(
      <RouteThumb
        geometry={{
          type: 'LineString',
          coordinates: [[0, 0], [Number.NaN, 1], [1, 1]],
        }}
      />,
    );
    expect(container.querySelector('polyline')).toHaveAttribute(
      'points',
      '30.00,66.00 90.00,6.00',
    );
  });
});
