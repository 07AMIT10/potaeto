import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ArduinoPanel } from './ArduinoPanel';
import { ColorPicker } from './ColorPicker';
import type { HardwareStatus, TelemetryData } from '@/lib/core/types';

const mockTelemetryConnected: TelemetryData = {
  connected: true,
  temperature: 24.5,
  humidity: 50.2,
  pressure: 1013.25,
  light: 320,
  accelerometer: [0.05, -0.02, 9.81],
  ok: true,
};

const mockTelemetryDisconnected: TelemetryData = {
  connected: false,
  temperature: null,
  humidity: null,
  pressure: null,
  light: null,
  accelerometer: null,
  ok: true,
};

const mockStatusConnected: HardwareStatus = {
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
};

const mockStatusDisconnected: HardwareStatus = {
  connected: false,
  transport: 'none',
  usb_connected: false,
  ble_connected: false,
  port: '/dev/ttyACM1',
  last_telemetry_at: null,
  last_command_at: null,
  last_error: null,
  protocol_version: null,
  ok: true,
};

const mockStatusFirmwareError: HardwareStatus = {
  ...mockStatusConnected,
  last_command_at: null,
  protocol_version: null,
  last_error: 'Handshake failed: command timed out after 1.0s',
};

const mockStatusBle: HardwareStatus = {
  connected: true,
  transport: 'ble',
  usb_connected: false,
  ble_connected: true,
  port: null,
  last_telemetry_at: 1760000000,
  last_command_at: null,
  last_error: null,
  protocol_version: null,
  ok: true,
};

const mocks = vi.hoisted(() => ({
  getTelemetry: vi.fn(),
  getHardwareStatus: vi.fn(),
  getTelemetryHistory: vi.fn(),
  getAlertHistory: vi.fn(),
  setLedColor: vi.fn(),
}));

vi.mock('@/components/providers/CoreProvider', () => ({
  useCore: () => ({
    client: {
      getTelemetry: mocks.getTelemetry,
      getHardwareStatus: mocks.getHardwareStatus,
      getTelemetryHistory: mocks.getTelemetryHistory,
      getAlertHistory: mocks.getAlertHistory,
      setLedColor: mocks.setLedColor,
    },
    online: true,
  }),
  coreBaseUrl: () => '',
}));

beforeEach(() => {
  mocks.getTelemetry.mockReset();
  mocks.getHardwareStatus.mockReset();
  mocks.getTelemetryHistory.mockReset();
  mocks.getAlertHistory.mockReset();
  mocks.setLedColor.mockReset();

  mocks.getTelemetry.mockResolvedValue(mockTelemetryConnected);
  mocks.getHardwareStatus.mockResolvedValue(mockStatusConnected);
  mocks.getTelemetryHistory.mockResolvedValue({
    points: [],
    fields: ['temp'],
    bucket: 10,
    since: 0,
    until: 0,
    ok: true,
  });
  mocks.getAlertHistory.mockResolvedValue([]);
  mocks.setLedColor.mockResolvedValue({ ok: true, acked: true });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe('ArduinoPanel', () => {
  it('renders live telemetry cards and connected status badge', async () => {
    render(<ArduinoPanel pollIntervalMs={60000} />);

    await waitFor(() => {
      expect(screen.getByTestId('connection-status-badge')).toHaveTextContent('Connected');
    });

    expect(screen.getByTestId('telemetry-card-temperature')).toHaveTextContent('24.5 °C');
    expect(screen.getByTestId('telemetry-card-humidity')).toHaveTextContent('50.2 %');
    expect(screen.getByTestId('telemetry-card-pressure')).toHaveTextContent('1013.3 hPa');
    expect(screen.getByTestId('telemetry-card-light')).toHaveTextContent('320 lux');
    expect(screen.getByTestId('telemetry-card-accelerometer')).toHaveTextContent('0.05 g');
    expect(screen.getByTestId('telemetry-card-accelerometer')).toHaveTextContent('-0.02 g');
    expect(screen.getByTestId('telemetry-card-accelerometer')).toHaveTextContent('9.81 g');
  });

  it('renders disconnected / mock badge when hardware is not connected', async () => {
    mocks.getTelemetry.mockResolvedValue(mockTelemetryDisconnected);
    mocks.getHardwareStatus.mockResolvedValue(mockStatusDisconnected);
    render(<ArduinoPanel pollIntervalMs={60000} />);

    await waitFor(() => {
      expect(screen.getByTestId('connection-status-badge')).toHaveTextContent('Disconnected');
    });

    expect(screen.getByTestId('telemetry-card-temperature')).toHaveTextContent('--');
    expect(screen.getByTestId('telemetry-card-humidity')).toHaveTextContent('--');
    expect(screen.getByTestId('telemetry-card-pressure')).toHaveTextContent('--');
  });

  it('shows transport, port, and last-seen status details', async () => {
    render(<ArduinoPanel pollIntervalMs={60000} />);

    await waitFor(() => {
      expect(screen.getByTestId('connection-status-badge')).toHaveTextContent('Connected');
    });

    expect(screen.getByTestId('hardware-transport')).toHaveTextContent(/usb/i);
    expect(screen.getByTestId('hardware-port')).toHaveTextContent('/dev/ttyACM1');
    expect(screen.getByTestId('hardware-last-seen')).toHaveTextContent(/last seen/i);
    expect(screen.getByTestId('hardware-protocol')).toHaveTextContent(/protocol v1/i);
  });

  it('shows a firmware-not-responding state when the handshake fails', async () => {
    mocks.getHardwareStatus.mockResolvedValue(mockStatusFirmwareError);
    render(<ArduinoPanel pollIntervalMs={60000} />);

    await waitFor(() => {
      expect(screen.getByTestId('connection-status-badge')).toHaveTextContent(
        /firmware not responding/i,
      );
    });
    expect(screen.getByTestId('hardware-last-error')).toHaveTextContent(/handshake failed/i);
  });

  it('renders BLE as the link, not the inactive USB serial path', async () => {
    mocks.getHardwareStatus.mockResolvedValue(mockStatusBle);
    render(<ArduinoPanel pollIntervalMs={60000} />);

    await waitFor(() => {
      expect(screen.getByTestId('connection-status-badge')).toHaveTextContent('Connected');
    });

    expect(screen.getByTestId('hardware-transport')).toHaveTextContent(/ble/i);
    expect(screen.getByTestId('hardware-port')).toHaveTextContent('— / BLE');
    expect(screen.getByTestId('hardware-port')).not.toHaveTextContent('/dev/');
  });

  it('keeps a live link connected when fresh telemetry outlives a command error', async () => {
    mocks.getHardwareStatus.mockResolvedValue({
      ...mockStatusConnected,
      last_telemetry_at: Math.floor(Date.now() / 1000) - 3,
      last_error: 'LED command timed out after 3.0s',
    });
    render(<ArduinoPanel pollIntervalMs={60000} />);

    // A command error (LED/handshake) must not mask sensor frames that are
    // still arriving; the error stays visible on its own line.
    await waitFor(() => {
      expect(screen.getByTestId('connection-status-badge')).toHaveTextContent('Connected');
    });
    expect(screen.getByTestId('hardware-last-error')).toHaveTextContent(/led command timed out/i);
  });

  it('treats recent telemetry as a responding firmware before the first ACK', async () => {
    mocks.getHardwareStatus.mockResolvedValue(mockStatusBle);
    render(<ArduinoPanel pollIntervalMs={60000} />);

    // last_command_at/protocol_version are null, but telemetry proves the link
    // works; BLE must not sit on "Handshaking" forever.
    await waitFor(() => {
      expect(screen.getByTestId('connection-status-badge')).toHaveTextContent('Connected');
    });
    expect(screen.getByTestId('connection-status-badge')).not.toHaveTextContent(
      /handshaking/i,
    );
  });

  it('renders telemetry history from the core', async () => {
    mocks.getTelemetryHistory.mockResolvedValue({
      points: [
        { t: 1760000000, values: { temp: 24.1 } },
        { t: 1760000010, values: { temp: 24.6 } },
      ],
      fields: ['temp'],
      bucket: 10,
      since: 1759996400,
      until: 1760000000,
      ok: true,
    });
    render(<ArduinoPanel pollIntervalMs={60000} />);

    await waitFor(() => {
      expect(screen.getByTestId('telemetry-chart-line-temp')).toBeInTheDocument();
    });
    expect(screen.getByTestId('telemetry-window-1h')).toHaveAttribute('aria-pressed', 'true');
  });

  it('disables LED apply when disconnected', async () => {
    mocks.getTelemetry.mockResolvedValue(mockTelemetryDisconnected);
    mocks.getHardwareStatus.mockResolvedValue(mockStatusDisconnected);
    render(<ArduinoPanel pollIntervalMs={60000} />);

    await waitFor(() => {
      expect(screen.getByTestId('connection-status-badge')).toHaveTextContent('Disconnected');
    });

    expect(screen.getByRole('button', { name: /apply/i })).toBeDisabled();
    expect(screen.getByTestId('led-disabled-notice')).toBeInTheDocument();
  });

  it('triggers manual refresh on refresh button click', async () => {
    render(<ArduinoPanel pollIntervalMs={60000} />);

    await waitFor(() => {
      expect(mocks.getTelemetry).toHaveBeenCalledTimes(1);
    });

    const refreshBtn = screen.getByTestId('refresh-telemetry-btn');
    fireEvent.click(refreshBtn);

    await waitFor(() => {
      expect(mocks.getTelemetry).toHaveBeenCalledTimes(2);
    });
  });
});

describe('ColorPicker', () => {
  it('renders presets, pattern modes, and sends color on preset click', async () => {
    render(<ColorPicker />);

    expect(screen.getByTestId('preset-green')).toBeInTheDocument();
    expect(screen.getByTestId('preset-red')).toBeInTheDocument();
    expect(screen.getByTestId('preset-blue')).toBeInTheDocument();
    expect(screen.getByTestId('preset-purple')).toBeInTheDocument();
    expect(screen.getByTestId('preset-orange')).toBeInTheDocument();
    expect(screen.getByTestId('preset-off')).toBeInTheDocument();

    // Click Red preset
    const redBtn = screen.getByTestId('preset-red');
    fireEvent.click(redBtn);

    await waitFor(() => {
      expect(mocks.setLedColor).toHaveBeenCalledWith(255, 0, 0, 'solid');
    });
  });

  it('switches pattern mode and sends update', async () => {
    render(<ColorPicker />);

    const breatheBtn = screen.getByTestId('pattern-breathe');
    fireEvent.click(breatheBtn);

    await waitFor(() => {
      expect(mocks.setLedColor).toHaveBeenCalledWith(0, 255, 0, 'breathe');
    });
  });

  it('sends custom color when Apply button is clicked', async () => {
    render(<ColorPicker />);

    const applyBtn = screen.getByTestId('apply-led-btn');
    fireEvent.click(applyBtn);

    await waitFor(() => {
      expect(mocks.setLedColor).toHaveBeenCalledWith(0, 255, 0, 'solid');
    });
  });

  it('disables controls when disabled is set', () => {
    render(<ColorPicker disabled />);

    expect(screen.getByRole('button', { name: /apply/i })).toBeDisabled();
    expect(screen.getByTestId('preset-red')).toBeDisabled();
    expect(screen.getByTestId('pattern-breathe')).toBeDisabled();
    expect(screen.getByTestId('led-disabled-notice')).toBeInTheDocument();
  });

  it('reports an acknowledged command without claiming physical verification', async () => {
    mocks.setLedColor.mockResolvedValue({ ok: true, acked: true });
    render(<ColorPicker />);

    fireEvent.click(screen.getByTestId('preset-red'));

    await waitFor(() => {
      expect(screen.getByTestId('led-status-message')).toHaveTextContent(/acknowledged/i);
    });
    expect(screen.getByTestId('led-status-message')).toHaveTextContent(
      /physical output not verified/i,
    );
  });

  it('shows a timeout error instead of a false success', async () => {
    mocks.setLedColor.mockResolvedValue({
      ok: false,
      error: 'Command cmd_123 timed out after 3.0s',
    });
    render(<ColorPicker />);

    fireEvent.click(screen.getByTestId('preset-red'));

    await waitFor(() => {
      expect(screen.getByTestId('led-status-message')).toHaveTextContent(/timed out/i);
    });
    expect(screen.queryByTestId('led-status-message')).not.toHaveTextContent(/success/i);
  });
});
