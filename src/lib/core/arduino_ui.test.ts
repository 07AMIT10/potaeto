import { afterEach, describe, expect, it, vi } from 'vitest';
import { CoreClient } from './client';

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('CoreClient Hardware & Telemetry API', () => {
  it('fetches telemetry data and parses sensor readings correctly', async () => {
    const mockTelemetry = {
      connected: true,
      temperature: 24.2,
      humidity: 52.8,
      pressure: 1013.25,
      light: 350,
      accelerometer: [0.02, -0.01, 9.8],
      ok: true,
    };
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse(mockTelemetry));
    vi.stubGlobal('fetch', fetchMock);

    const client = new CoreClient({ baseUrl: 'http://core' });
    const data = await client.getTelemetry();

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe('http://core/v1/hardware/telemetry');
    expect(init.credentials).toBe('include');

    expect(data).toMatchObject({
      connected: true,
      temperature: 24.2,
      humidity: 52.8,
      pressure: 1013.25,
      light: 350,
      accelerometer: [0.02, -0.01, 9.8],
      ok: true,
    });
  });

  it('handles disconnected telemetry gracefully with null readings', async () => {
    const mockTelemetry = {
      connected: false,
      temperature: null,
      humidity: null,
      pressure: null,
      light: null,
      accelerometer: null,
      ok: true,
    };
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse(mockTelemetry)));

    const client = new CoreClient({ baseUrl: 'http://core' });
    const data = await client.getTelemetry();

    expect(data.connected).toBe(false);
    expect(data.temperature).toBeNull();
    expect(data.humidity).toBeNull();
    expect(data.pressure).toBeNull();
    expect(data.light).toBeNull();
    expect(data.accelerometer).toBeNull();
  });

  it('sends setLedColor POST request with default solid pattern', async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({ ok: true }));
    vi.stubGlobal('fetch', fetchMock);

    const client = new CoreClient({ baseUrl: 'http://core' });
    const res = await client.setLedColor(0, 255, 0);

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe('http://core/v1/hardware/led');
    expect(init.method).toBe('POST');
    expect(init.credentials).toBe('include');
    expect(JSON.parse(init.body as string)).toEqual({
      r: 0,
      g: 255,
      b: 0,
      pattern: 'solid',
    });
    expect(res).toEqual({ ok: true });
  });

  it('sends setLedColor with custom pattern', async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({ ok: true }));
    vi.stubGlobal('fetch', fetchMock);

    const client = new CoreClient({ baseUrl: 'http://core' });
    const res = await client.setLedColor(255, 128, 0, 'breathe');

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe('http://core/v1/hardware/led');
    expect(JSON.parse(init.body as string)).toEqual({
      r: 255,
      g: 128,
      b: 0,
      pattern: 'breathe',
    });
    expect(res).toEqual({ ok: true });
  });

  it('surfaces HTTP errors in getTelemetry and setLedColor as CoreError', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse({ error: 'Server error' }, 500)));
    const client = new CoreClient({ baseUrl: 'http://core' });

    await expect(client.getTelemetry()).rejects.toMatchObject({
      name: 'CoreError',
      status: 500,
    });
    await expect(client.setLedColor(255, 0, 0)).rejects.toMatchObject({
      name: 'CoreError',
      status: 500,
    });
  });

  it('maps color, IMU, and last-seen telemetry fields', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(
        jsonResponse({
          connected: true,
          color_rgb: [255, 0, 0],
          color_hex: '#ff0000',
          color_name: 'Warm / Reddish',
          gyroscope: [0.1, -0.2, 0.3],
          magnetometer: [12, 34, 56],
          raw: { tempC: 24.5 },
          last_telemetry_at: 1760000000,
          last_error: 'stale',
          protocol_version: 1,
          ok: true,
        }),
      ),
    );

    const client = new CoreClient({ baseUrl: 'http://core' });
    const data = await client.getTelemetry();

    expect(data.color_rgb).toEqual([255, 0, 0]);
    expect(data.color_hex).toBe('#ff0000');
    expect(data.color_name).toBe('Warm / Reddish');
    expect(data.gyroscope).toEqual([0.1, -0.2, 0.3]);
    expect(data.magnetometer).toEqual([12, 34, 56]);
    expect(data.raw).toEqual({ tempC: 24.5 });
    expect(data.last_telemetry_at).toBe(1760000000);
    expect(data.last_error).toBe('stale');
    expect(data.protocol_version).toBe(1);
  });

  it('fetches hardware status from the core', async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      jsonResponse({
        connected: true,
        transport: 'usb',
        usb_connected: true,
        ble_connected: false,
        port: '/dev/ttyACM1',
        last_telemetry_at: 1760000000,
        last_command_at: 1760000001,
        last_error: null,
        protocol_version: 1,
        ok: true,
      }),
    );
    vi.stubGlobal('fetch', fetchMock);

    const client = new CoreClient({ baseUrl: 'http://core' });
    const status = await client.getHardwareStatus();

    const [url] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe('http://core/v1/hardware/status');
    expect(status.transport).toBe('usb');
    expect(status.port).toBe('/dev/ttyACM1');
    expect(status.protocol_version).toBe(1);
    expect(status.last_command_at).toBe(1760000001);
  });

  it('requests bucketed telemetry history', async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      jsonResponse({
        points: [{ t: 1760000000, values: { temp: 24.5 } }],
        fields: ['temp'],
        bucket: 10,
        since: 1759996400,
        until: 1760000000,
        ok: true,
      }),
    );
    vi.stubGlobal('fetch', fetchMock);

    const client = new CoreClient({ baseUrl: 'http://core' });
    const history = await client.getTelemetryHistory({
      since: 1759996400,
      until: 1760000000,
      fields: ['temp', 'hum'],
      bucket: 10,
    });

    const [url] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toContain('/v1/hardware/telemetry/history?');
    expect(url).toContain('since=1759996400');
    expect(url).toContain('until=1760000000');
    expect(url).toContain('fields=temp%2Chum');
    expect(url).toContain('bucket=10');
    expect(history.points[0].values.temp).toBe(24.5);
  });

  it('maps alert history metric and timestamp', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(
        jsonResponse({
          alerts: [
            {
              id: 'temp_high_1',
              metric: 'temperature',
              level: 'warning',
              message: 'High ambient temperature detected',
              triggered_at: '2026-01-01T00:00:00Z',
              active: true,
            },
          ],
          count: 1,
          ok: true,
        }),
      ),
    );

    const client = new CoreClient({ baseUrl: 'http://core' });
    const alerts = await client.getAlertHistory();

    expect(alerts[0].field).toBe('temperature');
    expect(alerts[0].t).toBe(Math.round(Date.parse('2026-01-01T00:00:00Z') / 1000));
    expect(alerts[0].message).toContain('High ambient');
  });
});

