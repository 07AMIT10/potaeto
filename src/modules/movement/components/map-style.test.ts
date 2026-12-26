import { readFileSync } from 'node:fs';
import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  loadMapStyle,
  resolveMapAssetUrl,
  resolveMapStyleUrl,
  rewriteMapStyle,
  type MapStyleSpec,
} from './mapStyle';

const CORE = 'http://192.0.2.10:8010';
const OTHER = 'http://198.51.100.7:9000';

function styleFixture(): MapStyleSpec {
  return {
    version: 8,
    glyphs: '/map/glyphs/{fontstack}/{range}.pbf',
    sprite: '/map/sprites/light',
    sources: {
      movement: {
        type: 'vector',
        url: 'pmtiles:///map/region-20261123.pmtiles',
      },
      world: {
        type: 'vector',
        url: 'https://tiles.example.com/world.pmtiles',
      },
    },
    layers: [{ id: 'background', type: 'background' }],
  };
}

function fakeResponse(
  body: string,
  init: { status?: number; contentType?: string } = {},
) {
  const status = init.status ?? 200;
  const contentType = init.contentType ?? 'application/json';
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: { get: (name: string) => (name === 'content-type' ? contentType : null) },
    text: async () => body,
  } as unknown as Response;
}

const sourceUrl = (style: MapStyleSpec, id: string): string | undefined => {
  const sources = style.sources as Record<string, { url?: string }> | undefined;
  return sources?.[id]?.url;
};

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('resolveMapAssetUrl', () => {
  it('anchors a relative pmtiles source to the core origin and keeps its path', () => {
    expect(resolveMapAssetUrl('pmtiles:///map/region.pmtiles', CORE)).toBe(
      `pmtiles://${CORE}/map/region.pmtiles`,
    );
  });

  it('anchors relative glyph and sprite paths to the core origin', () => {
    expect(resolveMapAssetUrl('/map/glyphs/{fontstack}/{range}.pbf', CORE)).toBe(
      `${CORE}/map/glyphs/{fontstack}/{range}.pbf`,
    );
    expect(resolveMapAssetUrl('/map/sprites/light', CORE)).toBe(
      `${CORE}/map/sprites/light`,
    );
  });

  it('leaves absolute URLs and same-origin web paths untouched', () => {
    expect(
      resolveMapAssetUrl('pmtiles://https://tiles.example.com/world.pmtiles', CORE),
    ).toBe('pmtiles://https://tiles.example.com/world.pmtiles');
    expect(resolveMapAssetUrl('https://tiles.example.com/style.json', CORE)).toBe(
      'https://tiles.example.com/style.json',
    );
    expect(resolveMapAssetUrl('/map/style.json', null)).toBe('/map/style.json');
  });
});

describe('resolveMapStyleUrl', () => {
  it('resolves a relative style against the core origin', () => {
    expect(resolveMapStyleUrl('/map/style.json', CORE)).toBe(
      `${CORE}/map/style.json`,
    );
  });

  it('keeps an absolute override unchanged', () => {
    expect(resolveMapStyleUrl(`${OTHER}/map/style.json`, CORE)).toBe(
      `${OTHER}/map/style.json`,
    );
  });

  it('keeps the relative path when the core is same-origin', () => {
    expect(resolveMapStyleUrl('/map/style.json', null)).toBe('/map/style.json');
  });
});

describe('rewriteMapStyle', () => {
  it('rewrites relative pmtiles, glyphs, and sprite URLs without mutating the input', () => {
    const original = styleFixture();
    const rewritten = rewriteMapStyle(original, CORE);

    expect(sourceUrl(rewritten, 'movement')).toBe(
      `pmtiles://${CORE}/map/region-20261123.pmtiles`,
    );
    expect(rewritten.glyphs).toBe(`${CORE}/map/glyphs/{fontstack}/{range}.pbf`);
    expect(rewritten.sprite).toBe(`${CORE}/map/sprites/light`);
    // Already-absolute sources are untouched.
    expect(sourceUrl(rewritten, 'world')).toBe(
      'https://tiles.example.com/world.pmtiles',
    );
    // The fetched object is reused elsewhere, so it must stay as served.
    expect(sourceUrl(original, 'movement')).toBe(
      'pmtiles:///map/region-20261123.pmtiles',
    );
    expect(original.glyphs).toBe('/map/glyphs/{fontstack}/{range}.pbf');
  });

  it('rewrites a sprite array and object entries', () => {
    const rewritten = rewriteMapStyle(
      {
        version: 8,
        sprite: [
          '/map/sprites/light',
          { id: 'dark', url: '/map/sprites/dark' },
        ],
      },
      CORE,
    );
    expect(rewritten.sprite).toEqual([
      `${CORE}/map/sprites/light`,
      { id: 'dark', url: `${CORE}/map/sprites/dark` },
    ]);
  });

  it('rewrites raster-dem tiles URLs to the core origin, preserving placeholders', () => {
    const original: MapStyleSpec = {
      version: 8,
      sources: {
        terrain: {
          type: 'raster-dem',
          tiles: [
            'pmtiles:///map/terrain.pmtiles/{z}/{x}/{y}',
            '/map/dem2/{z}/{x}/{y}',
          ],
          encoding: 'mapbox',
        },
      },
    };
    const rewritten = rewriteMapStyle(original, 'https://core.example');
    const sources = rewritten.sources as Record<
      string,
      { tiles?: string[] }
    >;
    expect(sources.terrain.tiles).toEqual([
      'pmtiles://https://core.example/map/terrain.pmtiles/{z}/{x}/{y}',
      'https://core.example/map/dem2/{z}/{x}/{y}',
    ]);
    const originalSources = original.sources as Record<
      string,
      { tiles?: string[] }
    >;
    expect(originalSources.terrain.tiles).toEqual([
      'pmtiles:///map/terrain.pmtiles/{z}/{x}/{y}',
      '/map/dem2/{z}/{x}/{y}',
    ]);
  });
});

describe('loadMapStyle', () => {
  it('fetches the style from the core origin and passes rewritten assets on', async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValue(fakeResponse(JSON.stringify(styleFixture())));

    const loaded = await loadMapStyle(
      '/map/style.json',
      CORE,
      fetchMock as unknown as typeof fetch,
    );

    expect(fetchMock).toHaveBeenCalledWith(`${CORE}/map/style.json`, {
      headers: { accept: 'application/json' },
    });
    expect(loaded.url).toBe(`${CORE}/map/style.json`);
    expect(sourceUrl(loaded.style, 'movement')).toBe(
      `pmtiles://${CORE}/map/region-20261123.pmtiles`,
    );
    expect(loaded.style.glyphs).toBe(
      `${CORE}/map/glyphs/{fontstack}/{range}.pbf`,
    );
    expect(loaded.style.sprite).toBe(`${CORE}/map/sprites/light`);
  });

  it('uses the origin of an absolute style override for relative assets', async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValue(fakeResponse(JSON.stringify(styleFixture())));

    const loaded = await loadMapStyle(
      `${OTHER}/map/style.json`,
      null,
      fetchMock as unknown as typeof fetch,
    );

    expect(fetchMock.mock.calls[0][0]).toBe(`${OTHER}/map/style.json`);
    expect(sourceUrl(loaded.style, 'movement')).toBe(
      `pmtiles://${OTHER}/map/region-20261123.pmtiles`,
    );
  });

  it.each([
    ['a 404', fakeResponse('<html>missing</html>', { status: 404, contentType: 'text/html' })],
    ['an HTML SPA fallback', fakeResponse('<html>app</html>', { contentType: 'text/html' })],
    ['invalid JSON', fakeResponse('not json')],
    ['a non-object document', fakeResponse('[]')],
  ])('rejects %s so the caller can keep its fallback', async (_label, response) => {
    const fetchMock = vi.fn().mockResolvedValue(response);
    await expect(
      loadMapStyle('/map/style.json', CORE, fetchMock as unknown as typeof fetch),
    ).rejects.toThrow();
  });

  it('anchors assets to whichever core it is given, never a baked-in host', async () => {
    for (const origin of [CORE, OTHER]) {
      const fetchMock = vi
        .fn()
        .mockResolvedValue(fakeResponse(JSON.stringify(styleFixture())));
      const loaded = await loadMapStyle(
        '/map/style.json',
        origin,
        fetchMock as unknown as typeof fetch,
      );
      expect(sourceUrl(loaded.style, 'movement')).toBe(
        `pmtiles://${origin}/map/region-20261123.pmtiles`,
      );
      expect(loaded.style.glyphs).toBe(
        `${origin}/map/glyphs/{fontstack}/{range}.pbf`,
      );
    }
  });

  it('keeps no hardcoded core host in the map code', () => {
    const sources = ['MovementMap.tsx', 'MovementMapCanvas.tsx', 'mapStyle.ts'].map(
      (name) =>
        readFileSync(
          `${process.cwd()}/src/modules/movement/components/${name}`,
          'utf8',
        ),
    );
    for (const source of sources) {
      // The only allowed absolute URL is the visible OSM attribution link;
      // every core/map URL must come from the resolver at runtime.
      expect(source).not.toMatch(
        /https?:\/\/(?!www\.openstreetmap\.org)[^\s"'`)]+/,
      );
    }
  });
});

describe('deployed basemap style (deploy/map/style.json)', () => {
  const deployed = JSON.parse(
    readFileSync(`${process.cwd()}/deploy/map/style.json`, 'utf8'),
  ) as {
    sources?: Record<string, Record<string, unknown>>;
    layers?: Array<{
      id?: string;
      type?: string;
      source?: string;
      'source-layer'?: string;
    }>;
    terrain?: unknown;
  };

  it('declares the terrarium raster-dem source with id dem', () => {
    const dem = deployed.sources?.dem;
    expect(dem).toBeDefined();
    expect(dem).toMatchObject({
      type: 'raster-dem',
      encoding: 'terrarium',
      tileSize: 512,
      maxzoom: 12,
    });
    expect(dem?.tiles).toContain(
      'pmtiles:///map/terrain.pmtiles/{z}/{x}/{y}',
    );
    expect(dem?.attribution).toContain('Mapterhorn');
    expect(dem?.attribution).toContain('Copernicus');
  });

  it('has no root terrain property (terrain is toggled at runtime)', () => {
    expect(deployed).not.toHaveProperty('terrain');
  });

  it('shades relief with a hillshade layer over the dem source', () => {
    const hillshade = deployed.layers?.find(
      (layer) => layer.id === 'hillshade',
    );
    expect(hillshade).toMatchObject({ type: 'hillshade', source: 'dem' });
  });

  it('extrudes buildings and labels places, roads and waters', () => {
    const byId = new Map(
      (deployed.layers ?? []).map((layer) => [layer.id, layer]),
    );
    expect(byId.get('buildings-3d')).toMatchObject({
      type: 'fill-extrusion',
      'source-layer': 'buildings',
    });
    expect(byId.get('road-labels')).toMatchObject({
      type: 'symbol',
      'source-layer': 'roads',
    });
    expect(byId.get('place-labels')).toMatchObject({
      type: 'symbol',
      'source-layer': 'places',
    });
    expect(byId.get('water-labels')).toMatchObject({
      type: 'symbol',
      'source-layer': 'water',
    });
  });
});
