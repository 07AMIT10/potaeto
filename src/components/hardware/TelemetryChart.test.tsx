import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { TelemetryChart } from './TelemetryChart';

afterEach(cleanup);

const points = [
  { t: 1760000000, values: { temp: 20.1, hum: 40 } },
  { t: 1760000010, values: { temp: 20.6, hum: 41 } },
  { t: 1760000020, values: { temp: 24.9, hum: 42 } },
];

describe('TelemetryChart', () => {
  it('renders a line and an empty state', () => {
    const { rerender } = render(
      <TelemetryChart
        points={[{ t: 1, values: { temp: 20 } }]}
        fields={['temp']}
        window="1h"
        onWindowChange={vi.fn()}
      />,
    );
    expect(screen.getByTestId('telemetry-chart-line-temp')).toBeInTheDocument();

    rerender(
      <TelemetryChart points={[]} fields={['temp']} window="1h" onWindowChange={vi.fn()} />,
    );
    expect(screen.getByText(/no telemetry/i)).toBeInTheDocument();
  });

  it('renders one line per field and a legend', () => {
    render(
      <TelemetryChart points={points} fields={['temp', 'hum']} window="1h" onWindowChange={vi.fn()} />,
    );

    expect(screen.getByTestId('telemetry-chart-line-temp')).toBeInTheDocument();
    expect(screen.getByTestId('telemetry-chart-line-hum')).toBeInTheDocument();
    expect(screen.getByTestId('telemetry-legend-temp')).toBeInTheDocument();
    expect(screen.getByTestId('telemetry-legend-hum')).toBeInTheDocument();
  });

  it('switches the time window through the selector', () => {
    const onWindowChange = vi.fn();
    render(
      <TelemetryChart
        points={points}
        fields={['temp']}
        window="1h"
        onWindowChange={onWindowChange}
      />,
    );

    fireEvent.click(screen.getByTestId('telemetry-window-24h'));
    expect(onWindowChange).toHaveBeenCalledWith('24h');
    expect(screen.getByTestId('telemetry-window-1h')).toHaveAttribute('aria-pressed', 'true');
  });

  it('shows loading and error states without drawing a fake line', () => {
    const { rerender } = render(
      <TelemetryChart
        points={[]}
        fields={['temp']}
        window="5m"
        onWindowChange={vi.fn()}
        loading
      />,
    );
    expect(screen.getByText(/loading telemetry/i)).toBeInTheDocument();
    expect(screen.queryByTestId('telemetry-chart-line-temp')).not.toBeInTheDocument();

    rerender(
      <TelemetryChart
        points={[]}
        fields={['temp']}
        window="5m"
        onWindowChange={vi.fn()}
        error="history failed"
      />,
    );
    expect(screen.getByRole('alert')).toHaveTextContent(/history failed/i);
    expect(screen.queryByTestId('telemetry-chart-line-temp')).not.toBeInTheDocument();
  });

  it('marks anomalies on the shared time axis', () => {
    render(
      <TelemetryChart
        points={points}
        fields={['temp']}
        window="1h"
        onWindowChange={vi.fn()}
        alerts={[{ field: 'temp', t: 1760000020, message: 'High temperature' }]}
      />,
    );

    expect(screen.getByTestId('telemetry-alert-marker-temp-0')).toBeInTheDocument();
  });

  it('maps raw alert metrics onto canonical chart fields', () => {
    render(
      <TelemetryChart
        points={points}
        fields={['temp']}
        window="1h"
        onWindowChange={vi.fn()}
        alerts={[
          { field: 'temperature', t: 1760000020, message: 'High ambient temperature' },
          { field: 'cpu_temp', t: 1760000010, message: 'Critical host CPU temperature' },
        ]}
      />,
    );

    expect(screen.getByTestId('telemetry-alert-marker-temp-0')).toBeInTheDocument();
    expect(screen.getByTestId('telemetry-alert-marker-temp-1')).toBeInTheDocument();
  });

  it('drops alerts outside the visible window instead of clamping them to an edge', () => {
    render(
      <TelemetryChart
        points={points}
        fields={['temp']}
        window="1h"
        onWindowChange={vi.fn()}
        alerts={[
          { field: 'temp', t: 1760000020, message: 'Inside window' },
          { field: 'temperature', t: 1, message: 'Ancient alert' },
          { field: 'temp', t: 1760099999, message: 'Future alert' },
        ]}
      />,
    );

    expect(screen.getByTestId('telemetry-alert-marker-temp-0')).toBeInTheDocument();
    expect(screen.queryByTestId('telemetry-alert-marker-temp-1')).toBeNull();
    expect(screen.queryByTestId('telemetry-alert-marker-temp-2')).toBeNull();
  });

  it('exposes an accessible summary', () => {
    render(
      <TelemetryChart points={points} fields={['temp']} window="1h" onWindowChange={vi.fn()} />,
    );

    const svg = screen.getByRole('img');
    expect(svg).toHaveAttribute('aria-label', expect.stringMatching(/telemetry/i));
    expect(screen.getByTestId('telemetry-chart-summary')).toHaveTextContent(/3 points/i);
  });
});
