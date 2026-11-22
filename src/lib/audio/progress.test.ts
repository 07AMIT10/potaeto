import { describe, expect, it, vi } from 'vitest';
import { buildProgressBody, createProgressSink, progressPath, putProgress } from './progress';

describe('progress', () => {
  it('builds the snake_case wire body with client_updated_at', () => {
    const body = buildProgressBody(
      { assetId: 'asset-1', positionMs: 1234.6, durationMs: 600_000, completed: true },
      new Date('2026-11-22T10:00:00.000Z'),
    );

    expect(body).toEqual({
      position_seconds: 1.235,
      duration_seconds: 600,
      finished: true,
      client_updated_at: '2026-11-22T10:00:00.000Z',
    });
  });

  it('omits optional fields it does not know', () => {
    const body = buildProgressBody(
      { assetId: 'asset-1', positionMs: -10 },
      new Date('2026-11-22T10:00:00.000Z'),
    );
    expect(body.position_seconds).toBe(0);
    expect(body).not.toHaveProperty('duration_seconds');
    expect(body).not.toHaveProperty('finished');
    expect(body.client_updated_at).toBe('2026-11-22T10:00:00.000Z');
  });

  it('encodes the asset id in the path', () => {
    expect(progressPath('a/b c')).toBe('/v1/library/progress/a%2Fb%20c');
  });

  it('PUTs progress and reports success', async () => {
    const transport = {
      fetch: vi.fn(async () => ({ ok: true }) as Response),
    };

    const ok = await putProgress(transport, { assetId: 'asset-1', positionMs: 9000 });

    expect(ok).toBe(true);
    expect(transport.fetch).toHaveBeenCalledWith(
      '/v1/library/progress/asset-1',
      expect.objectContaining({ method: 'PUT' }),
    );
  });

  it('passes keepalive through for unload flushes', async () => {
    const transport = {
      fetch: vi.fn(async (_path: string, _init?: RequestInit) => ({ ok: true }) as Response),
    };

    await putProgress(
      transport,
      { assetId: 'asset-1', positionMs: 9000 },
      { keepalive: true },
    );

    expect(transport.fetch.mock.calls[0][1]).toMatchObject({ keepalive: true });
  });

  it('never throws when offline or rejected by the server', async () => {
    const offline = {
      fetch: vi.fn(async () => {
        throw new Error('offline');
      }),
    };
    const rejected = {
      fetch: vi.fn(async () => ({ ok: false, status: 403 }) as Response),
    };

    await expect(
      putProgress(offline, { assetId: 'asset-1', positionMs: 1000 }),
    ).resolves.toBe(false);
    await expect(
      putProgress(rejected, { assetId: 'asset-1', positionMs: 1000 }),
    ).resolves.toBe(false);
  });

  it('wraps any transport in a sink', async () => {
    const fetch = vi.fn(async () => ({ ok: true }) as Response);
    const sink = createProgressSink({ fetch });

    await expect(sink.save({ assetId: 'asset-2', positionMs: 5000 })).resolves.toBe(true);
    expect(fetch).toHaveBeenCalledWith(
      '/v1/library/progress/asset-2',
      expect.objectContaining({ method: 'PUT' }),
    );
  });
});
