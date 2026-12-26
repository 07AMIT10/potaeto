/**
 * MapLibre style loading for the Movement detail page.
 *
 * The style is self-hosted by the core, not by the app bundle. In a Tauri
 * WebView the document origin is `tauri.localhost`, so a relative
 * `/map/style.json` (and the relative `pmtiles:///map/...`, `glyphs`, and
 * `sprite` values inside it) would resolve against the app bundle instead of
 * the core. This module fetches the JSON from the core origin and rewrites
 * every relative asset URL to an absolute one before MapLibre sees it.
 *
 * No host is ever hardcoded here: the origin is always the resolver's value,
 * or the origin of an absolute style override.
 */

export type MapStyleSpec = Record<string, unknown>;

const PMTILES_PREFIX = 'pmtiles://';

/** True for URLs that already name their own scheme/host and need no rewrite. */
function isAbsoluteUrl(url: string): boolean {
  return (
    /^[a-z][a-z0-9+.-]*:\/\//i.test(url) ||
    url.startsWith('//') ||
    url.startsWith('data:') ||
    url.startsWith('blob:')
  );
}

/** Origin of an absolute http(s) URL, or null for relative/data URLs. */
function absoluteOrigin(url: string): string | null {
  if (!/^https?:\/\//i.test(url)) return null;
  try {
    return new URL(url).origin;
  } catch {
    return null;
  }
}

/** Join a root path onto an origin without doubling or dropping slashes. */
function underOrigin(origin: string, path: string): string {
  return `${origin.replace(/\/+$/, '')}/${path.replace(/^\/+/, '')}`;
}

/**
 * Make one style asset URL absolute against the core origin.
 *
 * - `pmtiles:///map/x.pmtiles` becomes `pmtiles://<origin>/map/x.pmtiles`
 *   (the PMTiles protocol expects the archive URL after the scheme).
 * - A relative glyph/sprite path becomes `<origin>/map/...`.
 * - Anything already absolute is returned untouched.
 */
export function resolveMapAssetUrl(url: string, origin: string | null): string {
  const trimmed = url.trim();
  if (!trimmed || !origin) return url;

  if (trimmed.startsWith(PMTILES_PREFIX)) {
    const archive = trimmed.slice(PMTILES_PREFIX.length);
    if (isAbsoluteUrl(archive)) return url;
    return `${PMTILES_PREFIX}${underOrigin(origin, archive)}`;
  }

  if (isAbsoluteUrl(trimmed)) return url;
  return underOrigin(origin, trimmed);
}

/**
 * Resolve the style document URL itself. An absolute override is used as-is;
 * a relative one is anchored to the core origin so Tauri does not fetch it
 * from its own bundle.
 */
export function resolveMapStyleUrl(
  styleUrl: string,
  origin: string | null,
): string {
  const trimmed = styleUrl.trim();
  if (!trimmed) return '';
  if (isAbsoluteUrl(trimmed)) return trimmed;
  return origin ? underOrigin(origin, trimmed) : trimmed;
}

function rewriteSprite(sprite: unknown, origin: string): unknown {
  if (typeof sprite === 'string') return resolveMapAssetUrl(sprite, origin);
  if (Array.isArray(sprite)) {
    return sprite.map((entry) => {
      if (typeof entry === 'string') return resolveMapAssetUrl(entry, origin);
      if (
        entry &&
        typeof entry === 'object' &&
        typeof (entry as { url?: unknown }).url === 'string'
      ) {
        return {
          ...(entry as Record<string, unknown>),
          url: resolveMapAssetUrl((entry as { url: string }).url, origin),
        };
      }
      return entry;
    });
  }
  return sprite;
}

function rewriteSources(
  sources: unknown,
  origin: string,
): Record<string, unknown> | undefined {
  if (!sources || typeof sources !== 'object' || Array.isArray(sources)) {
    return undefined;
  }
  const next: Record<string, unknown> = {};
  for (const [id, source] of Object.entries(sources as Record<string, unknown>)) {
    if (source && typeof source === 'object') {
      const record = source as Record<string, unknown>;
      const hasUrl = typeof record.url === 'string';
      const hasTiles = Array.isArray(record.tiles);
      if (hasUrl || hasTiles) {
        const rewritten: Record<string, unknown> = { ...record };
        if (hasUrl) {
          rewritten.url = resolveMapAssetUrl(record.url as string, origin);
        }
        if (hasTiles) {
          rewritten.tiles = (record.tiles as unknown[]).map((entry) =>
            typeof entry === 'string'
              ? resolveMapAssetUrl(entry, origin)
              : entry,
          );
        }
        next[id] = rewritten;
      } else {
        next[id] = source;
      }
    } else {
      next[id] = source;
    }
  }
  return next;
}

/**
 * Return a copy of the style with relative `pmtiles://` source URLs and
 * `tiles` arrays, `glyphs`, and `sprite` values anchored to the core origin.
 * The fetched object is not mutated, and an absent origin leaves the style
 * untouched (same-origin web).
 */
export function rewriteMapStyle(
  style: MapStyleSpec,
  origin: string | null,
): MapStyleSpec {
  if (!origin) return style;

  const next: MapStyleSpec = { ...style };
  if (typeof style.glyphs === 'string') {
    next.glyphs = resolveMapAssetUrl(style.glyphs, origin);
  }
  if (style.sprite !== undefined) {
    next.sprite = rewriteSprite(style.sprite, origin);
  }
  const sources = rewriteSources(style.sources, origin);
  if (sources) next.sources = sources;
  return next;
}

export interface LoadedMapStyle {
  /** The fetched style with every relative asset URL made absolute. */
  style: MapStyleSpec;
  /** The exact URL the JSON came from. */
  url: string;
}

/**
 * Fetch and normalize the map style.
 *
 * Throws on network errors, a non-2xx status, an HTML response (a SPA catch-all
 * 200 instead of JSON), or unparseable JSON so the caller can keep its plain
 * grid and "Basemap unavailable" note instead of rendering a broken map.
 */
export async function loadMapStyle(
  styleUrl: string,
  origin: string | null,
  fetchImpl?: typeof fetch,
): Promise<LoadedMapStyle> {
  const url = resolveMapStyleUrl(styleUrl, origin);
  if (!url) throw new Error('No map style URL is configured.');

  const doFetch =
    fetchImpl ?? (typeof fetch === 'function' ? fetch : undefined);
  if (!doFetch) throw new Error('Map style fetch is unavailable.');

  const response = await doFetch(url, {
    headers: { accept: 'application/json' },
  });
  if (!response.ok) {
    throw new Error(`Map style request failed with ${response.status}.`);
  }
  const contentType = response.headers?.get?.('content-type') ?? '';
  if (/text\/html/i.test(contentType)) {
    throw new Error('Map style request returned HTML.');
  }

  const body = await response.text();
  let parsed: unknown;
  try {
    parsed = JSON.parse(body);
  } catch {
    throw new Error('Map style is not valid JSON.');
  }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    throw new Error('Map style is not a JSON object.');
  }

  // A relative style URL means the document and the core share an origin, so
  // there is nothing to rewrite. An absolute override supplies its own origin.
  const assetOrigin = origin ?? absoluteOrigin(url);
  return {
    style: rewriteMapStyle(parsed as MapStyleSpec, assetOrigin),
    url,
  };
}
