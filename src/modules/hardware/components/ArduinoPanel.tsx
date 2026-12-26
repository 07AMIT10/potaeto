'use client';

import { useCallback, useEffect, useState } from 'react';
import { CoreClient } from '@/lib/core/client';
import type {
  HardwareStatus,
  TelemetryAlert,
  TelemetryData,
  TelemetryHistory,
  TelemetryWindow,
} from '@/lib/core/types';
import { coreBaseUrl, useCore } from '@/components/providers/CoreProvider';
import { ColorPicker } from './ColorPicker';
import { TelemetryChart } from './TelemetryChart';

export interface ArduinoPanelProps {
  client?: CoreClient;
  pollIntervalMs?: number;
  className?: string;
}

const HISTORY_FIELDS = ['temp', 'hum', 'press', 'light', 'sound', 'prox'];

const WINDOW_SECONDS: Record<TelemetryWindow, number> = {
  '5m': 5 * 60,
  '1h': 60 * 60,
  '24h': 24 * 60 * 60,
  '7d': 7 * 24 * 60 * 60,
};

const WINDOW_BUCKETS: Record<TelemetryWindow, number> = {
  '5m': 5,
  '1h': 10,
  '24h': 60,
  '7d': 600,
};

type ConnectionPhase = 'connected' | 'handshaking' | 'error' | 'disconnected';

function formatLastSeen(timestamp: number | null | undefined): string {
  if (!timestamp) return 'never';
  const seconds = Math.max(0, Math.round(Date.now() / 1000 - timestamp));
  if (seconds < 60) return `${seconds}s ago`;
  if (seconds < 3600) return `${Math.round(seconds / 60)}m ago`;
  if (seconds < 86400) return `${Math.round(seconds / 3600)}h ago`;
  return `${Math.round(seconds / 86400)}d ago`;
}

/** Sensor frames this recent prove the firmware link is still alive. */
const TELEMETRY_FRESH_SECONDS = 15;

function connectionPhase(
  status: HardwareStatus | null,
  telemetry: TelemetryData | null,
): ConnectionPhase {
  const connected = status?.connected ?? telemetry?.connected ?? false;
  if (!connected) return 'disconnected';
  const lastTelemetryAt = status?.last_telemetry_at ?? telemetry?.last_telemetry_at ?? null;
  // Recent telemetry is proof of a live firmware even before the first ACK
  // (BLE starts with keepalive pings and may only stream sensor frames) and
  // after a failed LED/handshake command, whose error is still shown apart
  // from the connection badge.
  if (
    lastTelemetryAt != null &&
    Date.now() / 1000 - lastTelemetryAt <= TELEMETRY_FRESH_SECONDS
  ) {
    return 'connected';
  }
  // A port that opened but never ACKed a command is not a working link.
  if (status?.last_error) return 'error';
  // No ACK, no protocol, and no telemetry yet: the link is still handshaking.
  if (
    status &&
    status.last_command_at == null &&
    status.protocol_version == null &&
    lastTelemetryAt == null
  ) {
    return 'handshaking';
  }
  return 'connected';
}

const PHASE_LABEL: Record<ConnectionPhase, string> = {
  connected: 'Connected',
  handshaking: 'Handshaking',
  error: 'Firmware not responding',
  disconnected: 'Disconnected',
};

const PHASE_CLASS: Record<ConnectionPhase, string> = {
  connected:
    'bg-emerald-100 text-emerald-800 dark:bg-emerald-950/60 dark:text-emerald-300 border-emerald-300 dark:border-emerald-800',
  handshaking:
    'bg-sky-100 text-sky-800 dark:bg-sky-950/60 dark:text-sky-300 border-sky-300 dark:border-sky-800',
  error:
    'bg-red-100 text-red-800 dark:bg-red-950/60 dark:text-red-300 border-red-300 dark:border-red-800',
  disconnected:
    'bg-amber-100 text-amber-800 dark:bg-amber-950/60 dark:text-amber-300 border-amber-300 dark:border-amber-800',
};

const PHASE_DOT: Record<ConnectionPhase, string> = {
  connected: 'bg-emerald-500 animate-pulse',
  handshaking: 'bg-sky-500 animate-pulse',
  error: 'bg-red-500',
  disconnected: 'bg-amber-500',
};

export function ArduinoPanel({
  client: propClient,
  pollIntervalMs = 3000,
  className = '',
}: ArduinoPanelProps) {
  let fallbackClient: CoreClient | null = null;
  try {
    const core = useCore();
    fallbackClient = core.client;
  } catch {
    fallbackClient = null;
  }
  const client = propClient || fallbackClient || new CoreClient({ baseUrl: coreBaseUrl() });

  const [telemetry, setTelemetry] = useState<TelemetryData | null>(null);
  const [status, setStatus] = useState<HardwareStatus | null>(null);
  const [history, setHistory] = useState<TelemetryHistory | null>(null);
  const [alerts, setAlerts] = useState<TelemetryAlert[]>([]);
  const [window, setWindow] = useState<TelemetryWindow>('1h');
  const [historyLoading, setHistoryLoading] = useState<boolean>(true);
  const [historyError, setHistoryError] = useState<string | null>(null);
  const [loading, setLoading] = useState<boolean>(true);
  const [error, setError] = useState<string | null>(null);
  const [lastRefreshed, setLastRefreshed] = useState<Date | null>(null);

  const fetchTelemetry = useCallback(async () => {
    try {
      const data = await client.getTelemetry();
      setTelemetry(data);
      setError(null);
      setLastRefreshed(new Date());
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to fetch telemetry');
      // If error occurs, preserve last known or fall back to disconnected state
      setTelemetry((prev) => prev ? { ...prev, connected: false } : {
        connected: false,
        temperature: null,
        humidity: null,
        pressure: null,
        light: null,
        accelerometer: null,
      });
    }

    try {
      const hardware = await client.getHardwareStatus();
      setStatus(hardware);
    } catch {
      // Older cores without /v1/hardware/status fall back to telemetry.connected.
      setStatus(null);
    } finally {
      setLoading(false);
    }
  }, [client]);

  useEffect(() => {
    void fetchTelemetry();
    const interval = setInterval(() => {
      void fetchTelemetry();
    }, pollIntervalMs);
    return () => clearInterval(interval);
  }, [fetchTelemetry, pollIntervalMs]);

  const fetchHistory = useCallback(async () => {
    if (typeof client.getTelemetryHistory !== 'function') {
      setHistoryLoading(false);
      return;
    }
    setHistoryLoading(true);
    try {
      const until = Math.floor(Date.now() / 1000);
      const next = await client.getTelemetryHistory({
        since: until - WINDOW_SECONDS[window],
        until,
        fields: HISTORY_FIELDS,
        bucket: WINDOW_BUCKETS[window],
      });
      setHistory(next);
      setHistoryError(null);
    } catch (err) {
      setHistoryError(err instanceof Error ? err.message : 'Failed to fetch telemetry history');
    } finally {
      setHistoryLoading(false);
    }

    if (typeof client.getAlertHistory === 'function') {
      try {
        setAlerts(await client.getAlertHistory());
      } catch {
        // Alerts are supplementary; never fail the chart because of them.
      }
    }
  }, [client, window]);

  useEffect(() => {
    void fetchHistory();
    const interval = setInterval(() => {
      void fetchHistory();
    }, 30000);
    return () => clearInterval(interval);
  }, [fetchHistory]);

  const isConnected = status?.connected ?? telemetry?.connected ?? false;
  const phase = connectionPhase(status, telemetry);
  const transport = status?.transport ?? telemetry?.transport ?? 'none';
  // BLE has no serial device node; never show the inactive USB path as if it
  // were the live link.
  const isBle = transport === 'ble';
  const port = isBle ? '— / BLE' : (status?.port ?? '/dev/potaeto-arduino');
  const lastTelemetryAt = status?.last_telemetry_at ?? telemetry?.last_telemetry_at ?? null;
  const lastError = status?.last_error ?? telemetry?.last_error ?? null;
  const protocolVersion = status?.protocol_version ?? telemetry?.protocol_version ?? null;

  return (
    <div className={`space-y-6 max-w-4xl mx-auto w-full ${className}`} data-testid="arduino-panel">
      {/* Top Header Card: Status & Refresh */}
      <div className="card p-5 flex flex-col sm:flex-row items-start sm:items-center justify-between gap-4">
        <div className="space-y-1">
          <div className="flex items-center gap-3">
            <h2 className="text-xl font-bold text-[var(--foreground)] tracking-tight">
              Arduino Nano 33 BLE Sense Rev2
            </h2>
            {/* Connection status badge */}
            <span
              data-testid="connection-status-badge"
              className={`inline-flex items-center gap-1.5 px-3 py-1 rounded-full text-xs font-semibold border ${PHASE_CLASS[phase]}`}
            >
              <span className={`w-2 h-2 rounded-full ${PHASE_DOT[phase]}`} />
              {PHASE_LABEL[phase]}
            </span>
          </div>
          <p className="text-xs text-[var(--muted)]">
            {isBle ? 'Link' : 'Serial port'}: <code data-testid="hardware-port" className="font-mono text-potato-600 dark:text-potato-400">{port}</code>
            <span className="ml-2" data-testid="hardware-transport">
              • Transport: <strong className="uppercase">{transport}</strong>
            </span>
            <span className="ml-2" data-testid="hardware-protocol">
              • {protocolVersion != null ? `Protocol v${protocolVersion}` : 'Protocol unknown'}
            </span>
            <span className="ml-2" data-testid="hardware-last-seen">
              • Last seen: {formatLastSeen(lastTelemetryAt)}
            </span>
            {lastRefreshed && (
              <span className="ml-2">
                • Updated: {lastRefreshed.toLocaleTimeString()}
              </span>
            )}
          </p>
          {lastError && (
            <p
              data-testid="hardware-last-error"
              className="text-xs text-amber-700 dark:text-amber-300"
            >
              ⚠️ {lastError}
            </p>
          )}
        </div>

        <button
          type="button"
          data-testid="refresh-telemetry-btn"
          onClick={() => void fetchTelemetry()}
          disabled={loading}
          className="btn-secondary text-xs px-3.5 py-2 flex items-center gap-1.5"
        >
          <span className={loading ? 'animate-spin' : ''}>🔄</span>
          <span>Refresh</span>
        </button>
      </div>

      {error && (
        <div
          role="alert"
          className="p-3 rounded-xl text-xs bg-amber-50 dark:bg-amber-950/40 text-amber-800 dark:text-amber-200 border border-amber-200 dark:border-amber-800"
        >
          ⚠️ {error}
        </div>
      )}

      <TelemetryChart
        points={history?.points ?? []}
        fields={history?.fields?.length ? history.fields : HISTORY_FIELDS}
        window={window}
        onWindowChange={setWindow}
        alerts={alerts}
        loading={historyLoading}
        error={historyError}
      />

      {/* Telemetry Sensor Cards Grid */}
      <div>
        <h3 className="section-title text-base mb-3 text-[var(--foreground)]">
          Live Sensor Telemetry
        </h3>
        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-4">
          {/* Temperature */}
          <div
            className="card p-4 space-y-2 hover:border-potato-300 transition-colors"
            data-testid="telemetry-card-temperature"
          >
            <div className="flex items-center justify-between text-[var(--muted)]">
              <span className="text-xs font-medium uppercase tracking-wider">Temperature</span>
              <span className="text-lg" aria-hidden>🌡️</span>
            </div>
            <div className="text-2xl font-bold text-[var(--foreground)]">
              {telemetry?.temperature != null ? `${telemetry.temperature.toFixed(1)} °C` : '--'}
            </div>
            <p className="text-xs text-[var(--muted)]">HTS221 onboard environmental sensor</p>
          </div>

          {/* Relative Humidity */}
          <div
            className="card p-4 space-y-2 hover:border-potato-300 transition-colors"
            data-testid="telemetry-card-humidity"
          >
            <div className="flex items-center justify-between text-[var(--muted)]">
              <span className="text-xs font-medium uppercase tracking-wider">Relative Humidity</span>
              <span className="text-lg" aria-hidden>💧</span>
            </div>
            <div className="text-2xl font-bold text-[var(--foreground)]">
              {telemetry?.humidity != null ? `${telemetry.humidity.toFixed(1)} %` : '--'}
            </div>
            <p className="text-xs text-[var(--muted)]">Relative humidity measurement</p>
          </div>

          {/* Atmospheric Pressure */}
          <div
            className="card p-4 space-y-2 hover:border-potato-300 transition-colors"
            data-testid="telemetry-card-pressure"
          >
            <div className="flex items-center justify-between text-[var(--muted)]">
              <span className="text-xs font-medium uppercase tracking-wider">Atmospheric Pressure</span>
              <span className="text-lg" aria-hidden>📊</span>
            </div>
            <div className="text-2xl font-bold text-[var(--foreground)]">
              {telemetry?.pressure != null ? `${telemetry.pressure.toFixed(1)} hPa` : '--'}
            </div>
            <p className="text-xs text-[var(--muted)]">LPS22HB barometric pressure sensor</p>
          </div>

          {/* Ambient Light & Detected Color */}
          <div
            className="card p-4 space-y-2 hover:border-potato-300 transition-colors"
            data-testid="telemetry-card-light"
          >
            <div className="flex items-center justify-between text-[var(--muted)]">
              <span className="text-xs font-medium uppercase tracking-wider">Light & Color</span>
              <span className="text-lg" aria-hidden>☀️</span>
            </div>
            <div className="flex items-center justify-between">
              <div className="text-2xl font-bold text-[var(--foreground)]">
                {telemetry?.light != null ? `${telemetry.light} lux` : '--'}
              </div>
              {telemetry?.color_hex && (
                <div className="flex items-center gap-2">
                  <span
                    className="w-6 h-6 rounded-lg border border-black/20 dark:border-white/20 shadow-sm"
                    style={{ backgroundColor: telemetry.color_hex }}
                    title={telemetry.color_name || telemetry.color_hex}
                  />
                  <span className="font-mono text-xs font-semibold text-[var(--foreground)]">
                    {telemetry.color_hex}
                  </span>
                </div>
              )}
            </div>
            <p className="text-xs text-[var(--muted)]">
              {telemetry?.color_name ? `${telemetry.color_name} • ` : ''}APDS9960 RGBA optical sensor
            </p>
          </div>

          {/* Sound Level (RMS) */}
          <div
            className="card p-4 space-y-2 hover:border-potato-300 transition-colors"
            data-testid="telemetry-card-sound"
          >
            <div className="flex items-center justify-between text-[var(--muted)]">
              <span className="text-xs font-medium uppercase tracking-wider">Acoustic Sound Level</span>
              <span className="text-lg" aria-hidden>🎙️</span>
            </div>
            <div className="text-2xl font-bold text-[var(--foreground)]">
              {telemetry?.sound != null ? `${telemetry.sound} RMS` : '--'}
            </div>
            <p className="text-xs text-[var(--muted)]">MP34DT06J PDM digital microphone</p>
          </div>

          {/* Proximity & Robot State */}
          <div
            className="card p-4 space-y-2 hover:border-potato-300 transition-colors"
            data-testid="telemetry-card-proximity"
          >
            <div className="flex items-center justify-between text-[var(--muted)]">
              <span className="text-xs font-medium uppercase tracking-wider">Proximity & State</span>
              <span className="text-lg" aria-hidden>🤖</span>
            </div>
            <div className="flex items-center justify-between">
              <div className="text-xl font-bold text-[var(--foreground)]">
                {telemetry?.proximity != null ? `${telemetry.proximity}` : '--'}
                <span className="text-xs font-normal text-[var(--muted)] ml-1">prox</span>
              </div>
              {telemetry?.robot_state && (
                <span className="px-2 py-0.5 rounded text-xs font-bold uppercase bg-potato-100 text-potato-800 dark:bg-potato-950 dark:text-potato-300">
                  {telemetry.robot_state}
                </span>
              )}
            </div>
            <p className="text-xs text-[var(--muted)]">APDS9960 IR sensor & Robot FSM state</p>
          </div>

          {/* Accelerometer */}
          <div
            className="card p-4 space-y-2 hover:border-potato-300 transition-colors sm:col-span-2 lg:col-span-2"
            data-testid="telemetry-card-accelerometer"
          >
            <div className="flex items-center justify-between text-[var(--muted)]">
              <span className="text-xs font-medium uppercase tracking-wider">3-Axis Accelerometer</span>
              <span className="text-lg" aria-hidden>🧭</span>
            </div>
            <div className="text-lg font-bold text-[var(--foreground)]">
              {telemetry?.accelerometer && Array.isArray(telemetry.accelerometer) ? (
                <div className="grid grid-cols-3 gap-3 font-mono text-sm py-1">
                  <div className="bg-black/5 dark:bg-white/5 rounded-lg p-2 text-center">
                    <span className="text-xs text-[var(--muted)] block">X axis</span>
                    <span className="text-potato-600 dark:text-potato-400 font-semibold">
                      {telemetry.accelerometer[0]?.toFixed(2) ?? '0.00'} g
                    </span>
                  </div>
                  <div className="bg-black/5 dark:bg-white/5 rounded-lg p-2 text-center">
                    <span className="text-xs text-[var(--muted)] block">Y axis</span>
                    <span className="text-potato-600 dark:text-potato-400 font-semibold">
                      {telemetry.accelerometer[1]?.toFixed(2) ?? '0.00'} g
                    </span>
                  </div>
                  <div className="bg-black/5 dark:bg-white/5 rounded-lg p-2 text-center">
                    <span className="text-xs text-[var(--muted)] block">Z axis</span>
                    <span className="text-potato-600 dark:text-potato-400 font-semibold">
                      {telemetry.accelerometer[2]?.toFixed(2) ?? '0.00'} g
                    </span>
                  </div>
                </div>
              ) : (
                <div className="text-2xl font-bold">--</div>
              )}
            </div>
            <p className="text-xs text-[var(--muted)]">BMI270 6-axis IMU accelerometer vector</p>
          </div>
        </div>
      </div>

      {/* Embedded LED Control Section */}
      <div>
        <ColorPicker client={client} disabled={!isConnected} />
      </div>
    </div>
  );
}
