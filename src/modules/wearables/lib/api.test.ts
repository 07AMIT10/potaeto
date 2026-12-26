import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createWearablesApi, isAnalysisPending } from './api';

function jsonResponse(body: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => body,
    blob: async () => new Blob([JSON.stringify(body)]),
  } as unknown as Response;
}

function blobResponse(blob: Blob, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => ({}),
    blob: async () => blob,
  } as unknown as Response;
}

describe('createWearablesApi', () => {
  const fetchMock = vi.fn();

  beforeEach(() => {
    localStorage.setItem('potaeto_device_token', 'tok_test');
    vi.stubGlobal('fetch', fetchMock);
  });

  afterEach(() => {
    fetchMock.mockReset();
    vi.unstubAllGlobals();
    localStorage.clear();
  });

  it('builds normalized URLs and attaches the device bearer token', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({ devices: [], inventories: [], sessions: [], commands: [], audio_clips: [] }),
    );
    const api = createWearablesApi('https://core.example.com///');

    await api.getOverview();
    expect(fetchMock).toHaveBeenLastCalledWith(
      'https://core.example.com/v1/wearables/overview',
      expect.objectContaining({
        credentials: 'include',
        headers: expect.objectContaining({
          Authorization: 'Bearer tok_test',
          'Content-Type': 'application/json',
        }),
      }),
    );

    fetchMock.mockResolvedValue(jsonResponse({}));
    await api.getSessionAnalysis('ws 1/2');
    expect(fetchMock).toHaveBeenLastCalledWith(
      'https://core.example.com/v1/wearables/sessions/ws%201%2F2/analysis',
      expect.any(Object),
    );
  });

  it('posts commands as JSON to the commands endpoint', async () => {
    fetchMock.mockResolvedValue(jsonResponse({ id: 'wcmd_1' }));
    const api = createWearablesApi('');

    await api.sendCommand({
      device_id: 'dev_w1',
      action: 'set_config',
      parameters: { sync_interval_min: 30 },
      ttl_sec: 300,
    });

    expect(fetchMock).toHaveBeenLastCalledWith(
      '/v1/wearables/commands',
      expect.objectContaining({
        method: 'POST',
        body: JSON.stringify({
          device_id: 'dev_w1',
          action: 'set_config',
          parameters: { sync_interval_min: 30 },
          ttl_sec: 300,
        }),
      }),
    );
  });

  it('normalizes FastAPI string details', async () => {
    fetchMock.mockResolvedValue(jsonResponse({ detail: 'wearable session not found' }, 404));
    const api = createWearablesApi('');

    await expect(api.getSessionAnalysis('missing')).rejects.toThrow('wearable session not found');
  });

  it('normalizes FastAPI 422 detail arrays into readable messages', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse(
        {
          detail: [
            {
              type: 'literal_error',
              loc: ['body', 'action'],
              msg: 'Input should be a valid command action',
              input: 'explode',
            },
            'secondary failure',
          ],
        },
        422,
      ),
    );
    const api = createWearablesApi('');

    await expect(
      api.sendCommand({ action: 'haptic_pattern', parameters: {} }),
    ).rejects.toThrow('body.action: Input should be a valid command action; secondary failure');
  });

  it('falls back to the HTTP status when the error body is not JSON', async () => {
    fetchMock.mockResolvedValue({
      ok: false,
      status: 500,
      json: async () => {
        throw new Error('not json');
      },
    } as unknown as Response);
    const api = createWearablesApi('');

    await expect(api.getOverview()).rejects.toThrow('HTTP 500');
  });

  it('fetches a device config and the config spec with encoded ids', async () => {
    fetchMock.mockResolvedValue(jsonResponse({ device_id: 'dev 1', desired_revision: 3 }));
    const api = createWearablesApi('https://core.example.com/');

    await api.getDeviceConfig('dev 1/2');
    expect(fetchMock).toHaveBeenLastCalledWith(
      'https://core.example.com/v1/wearables/devices/dev%201%2F2/config',
      expect.any(Object),
    );

    fetchMock.mockResolvedValue(jsonResponse({ config_schema: 1, spec: {} }));
    await api.getConfigSpec();
    expect(fetchMock).toHaveBeenLastCalledWith(
      'https://core.example.com/v1/wearables/config/spec',
      expect.any(Object),
    );
  });

  it('PUTs device config overrides with base_revision and omits it when absent', async () => {
    fetchMock.mockResolvedValue(jsonResponse({ device_id: 'dev_w1', desired_revision: 4 }));
    const api = createWearablesApi('');

    await api.putDeviceConfig('dev_w1', { sync_interval_min: 30 }, { base_revision: 3 });
    expect(fetchMock).toHaveBeenLastCalledWith(
      '/v1/wearables/devices/dev_w1/config',
      expect.objectContaining({
        method: 'PUT',
        body: JSON.stringify({ overrides: { sync_interval_min: 30 }, base_revision: 3 }),
      }),
    );

    await api.putDeviceConfig('dev_w1', { sync_interval_min: 0 });
    expect(fetchMock).toHaveBeenLastCalledWith(
      '/v1/wearables/devices/dev_w1/config',
      expect.objectContaining({
        method: 'PUT',
        body: JSON.stringify({ overrides: { sync_interval_min: 0 } }),
      }),
    );
  });

  it('fetches config history with limit and posts rollbacks', async () => {
    fetchMock.mockResolvedValue(jsonResponse({ device_id: 'dev_w1', history: [] }));
    const api = createWearablesApi('');

    await api.getConfigHistory('dev_w1', 10);
    expect(fetchMock).toHaveBeenLastCalledWith(
      '/v1/wearables/devices/dev_w1/config/history?limit=10',
      expect.any(Object),
    );

    fetchMock.mockResolvedValue(jsonResponse({ device_id: 'dev_w1', desired_revision: 5 }));
    await api.rollbackConfig('dev_w1', 2);
    expect(fetchMock).toHaveBeenLastCalledWith(
      '/v1/wearables/devices/dev_w1/config/rollback',
      expect.objectContaining({
        method: 'POST',
        body: JSON.stringify({ revision: 2 }),
      }),
    );
  });

  it('surfaces HTTP 409 conflicts with their status so callers can retry', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({ detail: 'config revision conflict: base_revision is stale' }, 409),
    );
    const api = createWearablesApi('');

    const err = await api
      .putDeviceConfig('dev_w1', { sync_interval_min: 30 }, { base_revision: 3 })
      .catch((e: unknown) => e);
    expect(err).toBeInstanceOf(Error);
    expect((err as Error).message).toContain('conflict');
    expect((err as { status?: number }).status).toBe(409);
  });

  it('fetches audio blobs from the clip endpoint and surfaces HTTP failures', async () => {
    const blob = new Blob(['RIFF'], { type: 'audio/wav' });
    fetchMock.mockResolvedValueOnce(blobResponse(blob));
    const api = createWearablesApi('https://core.example.com');

    await expect(api.fetchAudioBlob('clip 1')).resolves.toBe(blob);
    expect(fetchMock).toHaveBeenLastCalledWith(
      'https://core.example.com/v1/wearables/audio/clip%201.wav',
      expect.objectContaining({
        credentials: 'include',
        headers: expect.objectContaining({ Authorization: 'Bearer tok_test' }),
      }),
    );

    fetchMock.mockResolvedValueOnce(blobResponse(new Blob(), 404));
    await expect(api.fetchAudioBlob('missing')).rejects.toThrow('Audio fetch failed (404)');
  });

  it('builds daily, trends, and series query URLs', async () => {
    const api = createWearablesApi('https://core.example.com/');

    fetchMock.mockResolvedValue(
      jsonResponse({ from_date: '2026-12-04', to_date: '2026-12-10', tz: null, days: [] }),
    );
    await api.getDaily({ from: '2026-12-04', to: '2026-12-10', tz: 'America/New_York' });
    expect(fetchMock).toHaveBeenLastCalledWith(
      'https://core.example.com/v1/wearables/daily?from=2026-12-04&to=2026-12-10&tz=America%2FNew_York',
      expect.any(Object),
    );

    fetchMock.mockResolvedValue(jsonResponse({ metric: 'hrv_rmssd_ms', days: [] }));
    await api.getTrends({ metric: 'hrv_rmssd_ms', weeks: 12, tz: 'UTC' });
    expect(fetchMock).toHaveBeenLastCalledWith(
      'https://core.example.com/v1/wearables/trends?metric=hrv_rmssd_ms&weeks=12&tz=UTC',
      expect.any(Object),
    );

    fetchMock.mockResolvedValue(jsonResponse({ stream: 'acc_mag', points: [] }));
    await api.getSeries({
      stream: 'acc_mag',
      from: '2026-12-10T00:00:00+05:30',
      to: '2026-12-11T00:00:00+05:30',
      bucket_s: 3600,
      max_points: 24,
    });
    expect(fetchMock).toHaveBeenLastCalledWith(
      'https://core.example.com/v1/wearables/series?stream=acc_mag&from=2026-12-10T00%3A00%3A00%2B05%3A30&to=2026-12-11T00%3A00%3A00%2B05%3A30&bucket_s=3600&max_points=24',
      expect.any(Object),
    );
  });

  it('forwards an AbortSignal to daily fetches', async () => {
    fetchMock.mockResolvedValue(jsonResponse({ days: [] }));
    const api = createWearablesApi('');
    const controller = new AbortController();

    await api.getDaily({ from: '2026-12-10', to: '2026-12-10' }, { signal: controller.signal });
    expect(fetchMock).toHaveBeenLastCalledWith(
      '/v1/wearables/daily?from=2026-12-10&to=2026-12-10',
      expect.objectContaining({ signal: controller.signal }),
    );
  });

  it('returns the 202 pending stub from analyzeSession and the guard detects it', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({ session_id: 'ws_001', status: 'pending', pending: true, stale: true }, 202),
    );
    const api = createWearablesApi('');

    const result = await api.analyzeSession('ws_001');
    expect(isAnalysisPending(result)).toBe(true);
    if (isAnalysisPending(result)) {
      expect(result.pending).toBe(true);
      expect(result.status).toBe('pending');
    }
    expect(fetchMock).toHaveBeenLastCalledWith(
      '/v1/wearables/sessions/ws_001/analyze',
      expect.objectContaining({ method: 'POST', body: '{}' }),
    );
  });

  it('returns a full 200 analysis from analyzeSession that is not pending', async () => {
    const full = {
      session_id: 'ws_001',
      pending: false,
      stale: false,
      series: { ppg_filtered: [], hr_bpm: [], acc_mag: [], pressure: [], markers: [], location: [] },
    };
    fetchMock.mockResolvedValue(jsonResponse(full, 200));
    const api = createWearablesApi('');

    const result = await api.analyzeSession('ws_001');
    expect(isAnalysisPending(result)).toBe(false);
    expect(result).toEqual(full);
  });

  it('forwards an AbortSignal to analyze and session-analysis fetches', async () => {
    fetchMock.mockResolvedValue(jsonResponse({ session_id: 'ws_001' }));
    const api = createWearablesApi('');
    const controller = new AbortController();

    await api.analyzeSession('ws_001', { signal: controller.signal });
    expect(fetchMock).toHaveBeenLastCalledWith(
      '/v1/wearables/sessions/ws_001/analyze',
      expect.objectContaining({ signal: controller.signal }),
    );

    await api.getSessionAnalysis('ws_001', { signal: controller.signal });
    expect(fetchMock).toHaveBeenLastCalledWith(
      '/v1/wearables/sessions/ws_001/analysis',
      expect.objectContaining({ signal: controller.signal }),
    );
  });

  it('dedupes concurrent identical daily requests but refetches after settle', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({ from_date: '2026-12-10', to_date: '2026-12-10', tz: null, days: [] }),
    );
    const api = createWearablesApi('');

    const first = api.getDaily({ from: '2026-12-10', to: '2026-12-10' });
    const second = api.getDaily({ from: '2026-12-10', to: '2026-12-10' });
    await Promise.all([first, second]);
    expect(fetchMock).toHaveBeenCalledTimes(1);

    await api.getDaily({ from: '2026-12-10', to: '2026-12-10' });
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });
});
