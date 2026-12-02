import { describe, expect, it } from 'vitest';
import {
  bearingDeg,
  chevronFeatures,
  cumulativeDistancesM,
  haversineM,
  instructionText,
  nearestOnPath,
  pathLengthM,
  progressPercent,
  slicePath,
  straightLineRoute,
  type LngLat,
} from './geo';

const EARTH_RADIUS_M = 6_371_008.8;
const METRES_PER_DEGREE = (EARTH_RADIUS_M * Math.PI) / 180;

function eastLon(metres: number): number {
  return metres / METRES_PER_DEGREE;
}

function northLat(metres: number): number {
  return metres / METRES_PER_DEGREE;
}

function eastWestPath(metres: number): LngLat[] {
  return [[0, 0], [eastLon(metres), 0]];
}

describe('distance and cumulative path math', () => {
  it('measures one degree of longitude and latitude at the equator', () => {
    expect(haversineM([0, 0], [1, 0])).toBeCloseTo(111_195.08, 1);
    expect(haversineM([0, 0], [0, 1])).toBeCloseTo(111_195.08, 1);
    expect(haversineM([0, 0], [0, 0])).toBe(0);
  });

  it('takes the short great-circle path across the dateline', () => {
    expect(haversineM([179, 0], [-179, 0])).toBeCloseTo(222_390.16, 1);
  });

  it('sums path length and returns cumulative distances starting at zero', () => {
    const path: LngLat[] = [
      [0, 0],
      [eastLon(100), 0],
      [eastLon(100), northLat(100)],
      [eastLon(100), northLat(250)],
    ];

    expect(pathLengthM(path)).toBeCloseTo(350, 6);
    const cumulative = cumulativeDistancesM(path);
    expect(cumulative).toHaveLength(path.length);
    expect(cumulative[0]).toBe(0);
    expect(cumulative[1]).toBeCloseTo(100, 6);
    expect(cumulative[2]).toBeCloseTo(200, 6);
    expect(cumulative[3]).toBeCloseTo(350, 6);
  });

  it('handles empty, single-point, and duplicate-point paths', () => {
    expect(pathLengthM([])).toBe(0);
    expect(pathLengthM([[12, 34]])).toBe(0);
    expect(cumulativeDistancesM([])).toEqual([]);
    expect(cumulativeDistancesM([[12, 34]])).toEqual([0]);

    const path: LngLat[] = [[0, 0], [0, 0], [eastLon(100), 0], [eastLon(100), 0]];
    const cumulative = cumulativeDistancesM(path);
    expect(cumulative[0]).toBe(0);
    expect(cumulative[1]).toBe(0);
    expect(cumulative[2]).toBeCloseTo(100, 6);
    expect(cumulative[3]).toBeCloseTo(100, 6);
    expect(pathLengthM(path)).toBeCloseTo(100, 6);
  });
});

describe('nearestOnPath', () => {
  it('snaps to an east-west segment with along- and off-route distances', () => {
    const path = eastWestPath(400);
    const point: LngLat = [eastLon(150), northLat(100)];
    const result = nearestOnPath(path, point);

    expect(result).not.toBeNull();
    expect(result?.segmentIndex).toBe(0);
    expect(result?.alongM).toBeCloseTo(150, 6);
    expect(result?.offRouteM).toBeCloseTo(100, 6);
    expect(result?.snapped[0]).toBeCloseTo(point[0], 9);
    expect(result?.snapped[1]).toBeCloseTo(0, 9);
  });

  it('clamps projection to either end of a segment', () => {
    const path = eastWestPath(400);
    const before = nearestOnPath(path, [eastLon(-50), 0]);
    const after = nearestOnPath(path, [eastLon(450), 0]);

    expect(before?.alongM).toBe(0);
    expect(before?.snapped).toEqual(path[0]);
    expect(before?.offRouteM).toBeCloseTo(50, 6);
    expect(after?.alongM).toBeCloseTo(400, 6);
    expect(after?.snapped).toEqual(path[1]);
    expect(after?.offRouteM).toBeCloseTo(50, 6);
  });

  it('skips duplicate segments and can snap an entirely duplicate path', () => {
    const path: LngLat[] = [[0, 0], [0, 0], [eastLon(100), 0]];
    const result = nearestOnPath(path, [eastLon(40), northLat(10)]);

    expect(result?.segmentIndex).toBe(1);
    expect(result?.alongM).toBeCloseTo(40, 6);
    expect(result?.offRouteM).toBeCloseTo(10, 6);
    expect(result?.snapped[0]).toBeCloseTo(eastLon(40), 9);

    const duplicateOnly = nearestOnPath([[0, 0], [0, 0]], [0, 1]);
    expect(duplicateOnly?.segmentIndex).toBe(0);
    expect(duplicateOnly?.alongM).toBe(0);
    expect(duplicateOnly?.offRouteM).toBeCloseTo(111_195.08, 1);
  });

  it('returns null when there are fewer than two path points', () => {
    expect(nearestOnPath([], [0, 0])).toBeNull();
    expect(nearestOnPath([[0, 0]], [0, 0])).toBeNull();
  });
});

describe('slicePath', () => {
  const path: LngLat[] = [
    [0, 0],
    [eastLon(100), 0],
    [eastLon(250), 0],
    [eastLon(400), 0],
  ];

  it('interpolates endpoints and preserves intermediate vertices', () => {
    const result = slicePath(path, 50, 300, [0, 100, 250, 400]);

    expect(result).toHaveLength(4);
    expect(result[0][0]).toBeCloseTo(eastLon(50), 9);
    expect(result[1]).toEqual(path[1]);
    expect(result[2]).toEqual(path[2]);
    expect(result[3][0]).toBeCloseTo(eastLon(300), 9);
    expect(result[0][1]).toBe(0);
    expect(result[3][1]).toBe(0);
  });

  it('clamps to the route and returns exact vertices without duplicates', () => {
    expect(slicePath(path, -50, 500)).toEqual(path);
    expect(slicePath(path, 100, 250)).toEqual([path[1], path[2]]);
    expect(slicePath(path, 300, 50)).toEqual(slicePath(path, 50, 300));
  });

  it('handles empty, single-point, and zero-length slices', () => {
    expect(slicePath([], 0, 10)).toEqual([]);
    expect(slicePath([[12, 34]], -10, 10)).toEqual([[12, 34]]);
    expect(slicePath(path, 100, 100)).toEqual([path[1]]);
  });
});

describe('bearingDeg', () => {
  it('reports compass bearings with zero pointing north', () => {
    expect(bearingDeg([0, 0], [0, 1])).toBeCloseTo(0, 6);
    expect(bearingDeg([0, 0], [1, 0])).toBeCloseTo(90, 6);
    expect(bearingDeg([0, 0], [0, -1])).toBeCloseTo(180, 6);
    expect(bearingDeg([0, 0], [-1, 0])).toBeCloseTo(270, 6);
  });
});

describe('chevronFeatures', () => {
  it('spaces chevrons at 150 m by default and skips route ends', () => {
    const collection = chevronFeatures(eastWestPath(1_000));

    expect(collection.type).toBe('FeatureCollection');
    expect(collection.features).toHaveLength(6);
    expect(chevronFeatures(eastWestPath(40))).toEqual({
      type: 'FeatureCollection',
      features: [],
    });

    const custom = chevronFeatures(eastWestPath(60), { everyM: 10, sizeM: 2 });
    expect(custom.features).toHaveLength(1);
  });

  it('creates closed, counter-clockwise polygons pointing along the bearing', () => {
    const collection = chevronFeatures(eastWestPath(400), { everyM: 150, sizeM: 8 });
    const feature = collection.features[0];
    const ring = feature.geometry.coordinates[0];

    expect(feature.type).toBe('Feature');
    expect(feature.geometry.type).toBe('Polygon');
    expect(feature.properties).toEqual({ bearing: 90 });
    expect(ring).toHaveLength(4);
    expect(ring[3]).toEqual(ring[0]);

    const tip = ring[0];
    const baseMidLon = (ring[1][0] + ring[2][0]) / 2;
    const baseMidLat = (ring[1][1] + ring[2][1]) / 2;
    expect(tip[0]).toBeGreaterThan(baseMidLon);
    expect(tip[1]).toBeCloseTo(baseMidLat, 9);

    const signedArea = ring.slice(0, 3).reduce((area, coordinate, index) => {
      const next = ring[index + 1];
      return area + coordinate[0] * next[1] - next[0] * coordinate[1];
    }, 0) / 2;
    expect(signedArea).toBeGreaterThan(0);
  });

  it('orients a northbound triangle toward increasing latitude', () => {
    const path: LngLat[] = [[0, 0], [0, northLat(300)]];
    const ring = chevronFeatures(path).features[0].geometry.coordinates[0];
    const baseMidLat = (ring[1][1] + ring[2][1]) / 2;

    expect(ring[0][1]).toBeGreaterThan(baseMidLat);
  });

  it('returns no features for invalid spacing or short paths', () => {
    expect(chevronFeatures([]).features).toEqual([]);
    expect(chevronFeatures([[0, 0]]).features).toEqual([]);
    expect(chevronFeatures(eastWestPath(500), { everyM: 0 }).features).toEqual([]);
    expect(chevronFeatures(eastWestPath(500), { sizeM: -1 }).features).toEqual([]);
  });
});

describe('instructionText', () => {
  const cases: Array<[
    { type: string; modifier?: string | null; name?: string | null },
    string,
  ]> = [
    [{ type: 'depart', name: 'Park Lane' }, 'Depart on Park Lane'],
    [{ type: 'continue', name: 'the path' }, 'Continue on the path'],
    [{ type: 'continue' }, 'Continue'],
    [{ type: 'turn', modifier: 'left', name: 'Park Lane' }, 'Turn left onto Park Lane'],
    [{ type: 'turn', modifier: 'slight right' }, 'Bear right'],
    [{ type: 'turn', modifier: 'sharp left' }, 'Turn sharp left'],
    [{ type: 'turn', modifier: 'uturn' }, 'Make a U-turn'],
    [{ type: 'merge', modifier: 'left', name: 'Park Lane' }, 'Merge left onto Park Lane'],
    [{ type: 'fork', modifier: 'right' }, 'Keep right'],
    [{ type: 'end of road', modifier: 'left', name: 'Park Lane' }, 'Turn left onto Park Lane'],
    [{ type: 'roundabout' }, 'Enter the roundabout'],
    [{ type: 'ramp', modifier: 'left' }, 'Take the ramp on the left'],
    [{ type: 'exit', modifier: 'right', name: 'Park Lane' }, 'Take the exit on the right onto Park Lane'],
    [{ type: 'arrive' }, 'You have arrived'],
    [{ type: 'arrive', name: 'Park Lane' }, 'You have arrived at Park Lane'],
    [{ type: 'unknown', name: 'the path' }, 'Continue on the path'],
    [{ type: 'turn', modifier: 'left', name: '   ' }, 'Turn left'],
  ];

  it.each(cases)('renders %j as %s', (step, expected) => {
    expect(instructionText(step)).toBe(expected);
  });
});

describe('straightLineRoute', () => {
  it('builds a lon/lat LineString, collapses consecutive duplicates, and estimates walking time', () => {
    const route = straightLineRoute([
      { lat: 0, lon: 0 },
      { lat: 0, lon: 0 },
      { lat: 0, lon: 1 },
      { lat: 0, lon: 1 },
      { lat: 1, lon: 1 },
    ]);

    expect(route.geometry).toEqual({
      type: 'LineString',
      coordinates: [[0, 0], [1, 0], [1, 1]],
    });
    expect(route.distanceM).toBeCloseTo(222_390.16, 1);
    expect(route.durationS).toBeCloseTo(route.distanceM / 1.35, 6);
    expect(route.steps).toEqual([]);
  });

  it('handles empty, single-waypoint, and all-duplicate fallbacks', () => {
    expect(straightLineRoute([])).toEqual({
      geometry: { type: 'LineString', coordinates: [] },
      distanceM: 0,
      durationS: 0,
      steps: [],
    });
    expect(straightLineRoute([{ lat: 12, lon: 34 }]).geometry.coordinates).toEqual([[34, 12]]);
    expect(straightLineRoute([{ lat: 12, lon: 34 }, { lat: 12, lon: 34 }])).toEqual({
      geometry: { type: 'LineString', coordinates: [[34, 12]] },
      distanceM: 0,
      durationS: 0,
      steps: [],
    });
  });
});

describe('progressPercent', () => {
  it('clamps progress to 0..100 and handles a zero-length route', () => {
    expect(progressPercent(-10, 100)).toBe(0);
    expect(progressPercent(0, 100)).toBe(0);
    expect(progressPercent(25, 100)).toBe(25);
    expect(progressPercent(100, 100)).toBe(100);
    expect(progressPercent(150, 100)).toBe(100);
    expect(progressPercent(0, 0)).toBe(0);
    expect(progressPercent(50, 0)).toBe(0);
    expect(progressPercent(50, -1)).toBe(0);
  });
});
