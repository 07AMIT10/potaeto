import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { MonitorStatus } from '@/lib/core/types';

vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
}));

vi.mock('@/components/providers/CoreProvider', () => ({
  CoreProvider: ({ children }: { children: React.ReactNode }) => children,
}));

vi.mock('@/modules/hardware/components/ArduinoPanel', () => ({
  ArduinoPanel: () => <div data-testid="arduino-panel" />,
}));

import HomePage from '@/app/page';
import HardwarePage from '@/app/hardware/page';
import { VitalsTab } from '@/components/tasks/tabs/VitalsTab';

const monitor: MonitorStatus = {
  status: 'healthy',
  cpu_pct: 12,
  memory_rss_mb: 256,
  temperature_c: 44,
  load_1m: 0.2,
  active_tasks: [],
  scheduled_timers: [],
  pending_approvals: [],
};

beforeEach(() => {
  localStorage.clear();
});

afterEach(cleanup);

describe('Patterns navigation', () => {
  it('links to patterns from the home page', () => {
    render(<HomePage />);

    expect(screen.getByRole('link', { name: /patterns/i })).toHaveAttribute('href', '/patterns');
  });

  it('links to patterns from the hardware page', () => {
    render(<HardwarePage />);

    expect(screen.getByRole('link', { name: /patterns/i })).toHaveAttribute('href', '/patterns');
  });

  it('links to patterns from the chat drawer vitals tab', () => {
    render(
      <VitalsTab
        monitorStatus={monitor}
        tasks={[]}
        tasksLoading={false}
        tasksError={null}
        telemetry={null}
        loading={false}
        error={null}
        approvalsResolving={{}}
        onRefresh={vi.fn()}
        onResolveApproval={vi.fn()}
        onOpenTask={vi.fn()}
      />,
    );

    expect(screen.getByRole('link', { name: /patterns/i })).toHaveAttribute('href', '/patterns');
  });
});
