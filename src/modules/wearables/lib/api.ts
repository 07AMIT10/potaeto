import type {
  AnalyzeResult,
  PutDeviceConfigOptions,
  WearableAnalysisPending,
  WearableCommand,
  WearableConfigHistoryResponse,
  WearableConfigOverrides,
  WearableConfigSpecResponse,
  WearableDailyResponse,
  WearableDeviceConfig,
  WearableSeriesResponse,
  WearableSeriesStream,
  WearableSessionAnalysis,
  WearableTrendMetric,
  WearableTrendResponse,
  WearablesOverview,
} from './types';

export type { AnalyzeResult, WearableAnalysisPending };

/**
 * True only for the 202 pending stub (no `series`). A full analysis may also
 * carry `pending: true` while its cached payload is stale (GET /analysis),
 * so the presence of a series payload is what distinguishes the stub.
 */
export function isAnalysisPending(result: AnalyzeResult): result is WearableAnalysisPending {
  if (!result || result.pending !== true) return false;
  const full = result as WearableSessionAnalysis;
  return !full.series;
}

export interface WearablesApi {
  getOverview(): Promise<WearablesOverview>;
  getSessionAnalysis(
    sessionId: string,
    opts?: { signal?: AbortSignal },
  ): Promise<WearableSessionAnalysis>;
  analyzeSession(sessionId: string, opts?: { signal?: AbortSignal }): Promise<AnalyzeResult>;
  mintPairCode(): Promise<{ code: string; expires_sec: number }>;
  sendCommand(input: {
    device_id?: string;
    action: WearableCommand['action'];
    parameters: Record<string, unknown>;
    ttl_sec?: number;
  }): Promise<WearableCommand>;
  fetchAudioBlob(clipId: string): Promise<Blob>;
  getDeviceConfig(deviceId: string): Promise<WearableDeviceConfig>;
  putDeviceConfig(
    deviceId: string,
    overrides: WearableConfigOverrides,
    opts?: PutDeviceConfigOptions,
  ): Promise<WearableDeviceConfig>;
  getConfigHistory(deviceId: string, limit?: number): Promise<WearableConfigHistoryResponse>;
  rollbackConfig(
    deviceId: string,
    revision: number,
    opts?: { note?: string },
  ): Promise<WearableDeviceConfig>;
  getConfigSpec(): Promise<WearableConfigSpecResponse>;
  getDaily(
    params?: { from?: string; to?: string; tz?: string },
    opts?: { signal?: AbortSignal },
  ): Promise<WearableDailyResponse>;
  getTrends(
    params?: { metric?: WearableTrendMetric; weeks?: number; tz?: string },
    opts?: { signal?: AbortSignal },
  ): Promise<WearableTrendResponse>;
  getSeries(
    params: {
      stream: WearableSeriesStream;
      from: string;
      to: string;
      bucket_s?: number;
      max_points?: number;
    },
    opts?: { signal?: AbortSignal },
  ): Promise<WearableSeriesResponse>;
}

/** API error carrying the HTTP status so callers can branch (e.g. 409 retry). */
export class WearablesApiError extends Error {
  readonly status?: number;

  constructor(message: string, status?: number) {
    super(message);
    this.name = 'WearablesApiError';
    this.status = status;
  }
}

function authHeaders(): Record<string, string> {
  const headers: Record<string, string> = {};
  if (typeof window !== 'undefined') {
    const token = localStorage.getItem('potaeto_device_token');
    if (token) headers['Authorization'] = `Bearer ${token}`;
  }
  return headers;
}

/**
 * FastAPI returns `detail` as a string for HTTPException but as a list of
 * validation objects for 422 responses. Normalize both into one readable line.
 */
function detailToMessage(detail: unknown): string | null {
  if (typeof detail === 'string') return detail.trim() || null;
  if (Array.isArray(detail)) {
    const parts = detail
      .map((item) => {
        if (typeof item === 'string') return item;
        if (item && typeof item === 'object') {
          const record = item as Record<string, unknown>;
          const loc = Array.isArray(record.loc) ? record.loc.join('.') : '';
          const msg = typeof record.msg === 'string' ? record.msg : JSON.stringify(record);
          return loc ? `${loc}: ${msg}` : msg;
        }
        return String(item);
      })
      .filter(Boolean);
    return parts.length > 0 ? parts.join('; ') : null;
  }
  if (detail && typeof detail === 'object') return JSON.stringify(detail);
  return null;
}

function buildQuery(params: Record<string, string | number | undefined>): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== '') search.set(key, String(value));
  }
  const query = search.toString();
  return query ? `?${query}` : '';
}

export function createWearablesApi(baseUrl: string): WearablesApi {
  const normalizedBase = baseUrl.replace(/\/+$/, '');

  // In-flight GET dedup: overlapping overview/daily/series polls share one
  // request instead of stamping the server. Entries are dropped on settle,
  // so sequential calls always refetch fresh data.
  const inflight = new Map<string, Promise<unknown>>();
  function dedupedGet<T>(path: string, run: () => Promise<T>): Promise<T> {
    const existing = inflight.get(path);
    if (existing) return existing as Promise<T>;
    const promise = run().finally(() => {
      if (inflight.get(path) === promise) inflight.delete(path);
    });
    inflight.set(path, promise);
    return promise;
  }

  async function reqJson<T>(path: string, init?: RequestInit): Promise<T> {
    const res = await fetch(`${normalizedBase}${path}`, {
      ...init,
      credentials: 'include',
      headers: {
        'Content-Type': 'application/json',
        ...authHeaders(),
        ...((init?.headers as Record<string, string>) ?? {}),
      },
    });
    if (!res.ok) {
      let detail = `HTTP ${res.status}`;
      try {
        const body = (await res.json()) as { detail?: unknown };
        const message = detailToMessage(body?.detail);
        if (message) detail = message;
      } catch {
        // Keep HTTP status fallback
      }
      throw new WearablesApiError(detail, res.status);
    }
    return (await res.json()) as T;
  }

  const deviceConfigPath = (deviceId: string) =>
    `/v1/wearables/devices/${encodeURIComponent(deviceId)}/config`;

  return {
    getOverview: () =>
      dedupedGet('/v1/wearables/overview', () =>
        reqJson<WearablesOverview>('/v1/wearables/overview'),
      ),
    getDaily: (params, opts) => {
      const path = `/v1/wearables/daily${buildQuery({
        from: params?.from,
        to: params?.to,
        tz: params?.tz,
      })}`;
      if (opts?.signal) return reqJson<WearableDailyResponse>(path, { signal: opts.signal });
      return dedupedGet(path, () => reqJson<WearableDailyResponse>(path));
    },
    getTrends: (params, opts) => {
      const path = `/v1/wearables/trends${buildQuery({
        metric: params?.metric,
        weeks: params?.weeks,
        tz: params?.tz,
      })}`;
      if (opts?.signal) return reqJson<WearableTrendResponse>(path, { signal: opts.signal });
      return dedupedGet(path, () => reqJson<WearableTrendResponse>(path));
    },
    getSeries: (params, opts) => {
      const path = `/v1/wearables/series${buildQuery({
        stream: params.stream,
        from: params.from,
        to: params.to,
        bucket_s: params.bucket_s,
        max_points: params.max_points,
      })}`;
      if (opts?.signal) return reqJson<WearableSeriesResponse>(path, { signal: opts.signal });
      return dedupedGet(path, () => reqJson<WearableSeriesResponse>(path));
    },
    getSessionAnalysis: (sessionId, opts) =>
      reqJson<WearableSessionAnalysis>(
        `/v1/wearables/sessions/${encodeURIComponent(sessionId)}/analysis`,
        opts?.signal ? { signal: opts.signal } : undefined,
      ),
    analyzeSession: (sessionId, opts) =>
      reqJson<AnalyzeResult>(
        `/v1/wearables/sessions/${encodeURIComponent(sessionId)}/analyze`,
        { method: 'POST', body: '{}', ...(opts?.signal ? { signal: opts.signal } : {}) },
      ),
    mintPairCode: () =>
      reqJson<{ code: string; expires_sec: number }>('/v1/wearables/pair-code', {
        method: 'POST',
        body: '{}',
      }),
    sendCommand: (input) =>
      reqJson<WearableCommand>('/v1/wearables/commands', {
        method: 'POST',
        body: JSON.stringify(input),
      }),
    getDeviceConfig: (deviceId) => reqJson<WearableDeviceConfig>(deviceConfigPath(deviceId)),
    putDeviceConfig: (deviceId, overrides, opts) => {
      const body: Record<string, unknown> = { overrides };
      if (opts?.base_revision !== undefined) body.base_revision = opts.base_revision;
      if (opts?.note !== undefined) body.note = opts.note;
      if (opts?.force_aggressive !== undefined) body.force_aggressive = opts.force_aggressive;
      return reqJson<WearableDeviceConfig>(deviceConfigPath(deviceId), {
        method: 'PUT',
        body: JSON.stringify(body),
      });
    },
    getConfigHistory: (deviceId, limit) => {
      const query = limit !== undefined ? `?limit=${limit}` : '';
      return reqJson<WearableConfigHistoryResponse>(
        `${deviceConfigPath(deviceId)}/history${query}`,
      );
    },
    rollbackConfig: (deviceId, revision, opts) => {
      const body: Record<string, unknown> = { revision };
      if (opts?.note !== undefined) body.note = opts.note;
      return reqJson<WearableDeviceConfig>(`${deviceConfigPath(deviceId)}/rollback`, {
        method: 'POST',
        body: JSON.stringify(body),
      });
    },
    getConfigSpec: () =>
      reqJson<WearableConfigSpecResponse>('/v1/wearables/config/spec'),
    fetchAudioBlob: async (clipId) => {
      const res = await fetch(
        `${normalizedBase}/v1/wearables/audio/${encodeURIComponent(clipId)}.wav`,
        {
          credentials: 'include',
          headers: authHeaders(),
        },
      );
      if (!res.ok) throw new Error(`Audio fetch failed (${res.status})`);
      return await res.blob();
    },
  };
}
