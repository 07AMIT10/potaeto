import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type {
  MovementBridge,
  MovementPermissions,
  MovementState,
} from '@/lib/native/movement';
import { MovementUnavailableError, emptyMovementState } from '@/lib/native/movement';
import {
  CaptureSetup,
  SAMSUNG_GUIDANCE,
  buildCaptureSetup,
  buildCaptureSteps,
  isFullyConfigured,
  notificationWarning,
  tapToStartReady,
} from './CaptureSetup';

afterEach(cleanup);

const allGranted: MovementPermissions = {
  activityRecognition: true,
  notifications: true,
  fineLocation: true,
  coarseLocation: true,
  backgroundLocation: true,
  batteryOptimizationsIgnored: true,
};

const none: MovementPermissions = {
  activityRecognition: false,
  notifications: false,
  fineLocation: false,
  coarseLocation: false,
  backgroundLocation: false,
  batteryOptimizationsIgnored: false,
};

function perms(overrides: Partial<MovementPermissions>): MovementPermissions {
  return { ...none, ...overrides };
}

function state(overrides: Partial<MovementState> = {}): MovementState {
  return { ...emptyMovementState(), ...overrides };
}

/**
 * Minimal bridge double. Tests override only what they assert; everything else
 * resolves to an idle snapshot so the component never leaves a promise hanging.
 */
function makeBridge(overrides: Partial<MovementBridge> = {}): MovementBridge {
  return {
    configure: vi.fn(async () => state()),
    arm: vi.fn(async () => state({ armed: true })),
    disarm: vi.fn(async () => state()),
    start: vi.fn(async () => state({ recording: true, sessionId: 'act_test' })),
    stop: vi.fn(async () => state()),
    pause: vi.fn(async () => state({ recording: false, sessionId: 'act_test' })),
    resume: vi.fn(async () => state({ recording: true, sessionId: 'act_test' })),
    getState: vi.fn(async () => state()),
    requestPermissions: vi.fn(async () => allGranted),
    requestForegroundPermissions: vi.fn(async () => allGranted),
    openSystemSettings: vi.fn(async () => allGranted),
    onState: vi.fn(async () => ({ unregister: vi.fn() })),
    ...overrides,
  };
}

describe('capture step rules', () => {
  it('lists the four steps and shows the sensor step when activity recognition is missing', () => {
    const steps = buildCaptureSteps(perms({ fineLocation: true, coarseLocation: true }));

    expect(steps.map((step) => step.id)).toEqual([
      'sensor',
      'location',
      'background',
      'battery',
    ]);
    expect(steps[0]).toMatchObject({
      id: 'sensor',
      done: false,
      action: 'grant',
    });
    expect(steps[1].done).toBe(true);
  });

  it('shows the location step when fine location is missing, even with coarse granted', () => {
    const steps = buildCaptureSteps(perms({ coarseLocation: true }));
    const location = steps.find((step) => step.id === 'location');

    expect(location).toMatchObject({ done: false, action: 'grant' });
    expect(location?.detail.toLowerCase()).toContain('approximate');
  });

  it('keeps tap-to-start available without background location and explains the settings-page grant', () => {
    const grants = perms({ fineLocation: true, coarseLocation: true });
    const steps = buildCaptureSteps(grants);
    const background = steps.find((step) => step.id === 'background');

    expect(background).toMatchObject({ done: false, action: 'settings' });
    expect(background?.detail).toContain('Allow all the time');
    expect(background?.detail).toContain('tap-to-start still records');
    expect(tapToStartReady(grants)).toBe(true);
    expect(isFullyConfigured(grants)).toBe(false);
  });

  it('reports the Samsung battery setting from isIgnoringBatteryOptimizations', () => {
    const blocked = buildCaptureSteps(perms({ fineLocation: true, coarseLocation: true }));
    const battery = blocked.find((step) => step.id === 'battery');

    expect(battery).toMatchObject({ done: false, action: 'settings' });
    expect(battery?.detail).toContain(SAMSUNG_GUIDANCE);
    expect(SAMSUNG_GUIDANCE).toContain('Unrestricted');
    expect(SAMSUNG_GUIDANCE).toContain('Sleeping apps');

    const unrestricted = buildCaptureSteps(allGranted).find((step) => step.id === 'battery');
    expect(unrestricted).toMatchObject({ done: true, action: null });
  });

  it('warns about denied notifications without blocking recording', () => {
    const denied = perms({ fineLocation: true, coarseLocation: true });

    expect(notificationWarning(denied)).toContain('Recording still works');
    expect(tapToStartReady(denied)).toBe(true);
    expect(notificationWarning(allGranted)).toBeNull();
  });

  it('is fully configured only when every step is done', () => {
    expect(isFullyConfigured(allGranted)).toBe(true);
    expect(isFullyConfigured(perms({ ...allGranted, backgroundLocation: false }))).toBe(false);
    expect(buildCaptureSetup(allGranted)).toMatchObject({
      tapReady: true,
      autoReady: true,
      notificationWarning: null,
    });
  });
});

describe('CaptureSetup panel', () => {
  it('renders the checklist and re-reads grants on Verify', async () => {
    const requestPermissions = vi
      .fn()
      .mockResolvedValueOnce(perms({ notifications: true }))
      .mockResolvedValueOnce(allGranted);
    const bridge = makeBridge({ requestPermissions });

    render(
      <CaptureSetup
        native
        defaultOpen
        loadBridge={async () => bridge}
      />,
    );

    expect(await screen.findByLabelText('Activity recognition')).toBeInTheDocument();
    expect(screen.getByLabelText('Location while using the app')).toBeInTheDocument();
    expect(screen.getByLabelText('Location all the time')).toBeInTheDocument();
    expect(screen.getByLabelText('Battery unrestricted')).toBeInTheDocument();
    expect(screen.getByText(SAMSUNG_GUIDANCE, { exact: false })).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Verify' }));

    await waitFor(() => expect(requestPermissions).toHaveBeenCalledTimes(2));
    await waitFor(() =>
      expect(within(screen.getByLabelText('Activity recognition')).getByText('Done')).toBeInTheDocument(),
    );
  });

  it('offers Allow for missing foreground grants and Open settings for background/battery', async () => {
    const base = perms({ activityRecognition: true, fineLocation: true, coarseLocation: true });
    const requestForegroundPermissions = vi.fn(async () => base);
    const openSystemSettings = vi
      .fn()
      .mockResolvedValueOnce({ ...base, backgroundLocation: true })
      .mockResolvedValueOnce(allGranted);
    const bridge = makeBridge({
      requestPermissions: vi.fn(async () => perms({ fineLocation: true, coarseLocation: true })),
      requestForegroundPermissions,
      openSystemSettings,
    });

    render(<CaptureSetup native defaultOpen loadBridge={async () => bridge} />);

    const sensor = await screen.findByLabelText('Activity recognition');
    fireEvent.click(within(sensor).getByRole('button', { name: 'Allow' }));
    await waitFor(() => expect(requestForegroundPermissions).toHaveBeenCalledTimes(1));

    const background = screen.getByLabelText('Location all the time');
    fireEvent.click(within(background).getByRole('button', { name: 'Open settings' }));
    await waitFor(() =>
      expect(openSystemSettings).toHaveBeenCalledWith('background_location'),
    );

    const battery = screen.getByLabelText('Battery unrestricted');
    fireEvent.click(within(battery).getByRole('button', { name: 'Open settings' }));
    await waitFor(() => expect(openSystemSettings).toHaveBeenCalledWith('battery'));
  });

  it('shows the notification warning and keeps Record a walk enabled', async () => {
    const bridge = makeBridge({
      requestPermissions: vi.fn(async () =>
        perms({ fineLocation: true, coarseLocation: true }),
      ),
    });

    render(<CaptureSetup native defaultOpen loadBridge={async () => bridge} />);

    expect(await screen.findByText(/Notifications are off/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Record a walk' })).toBeEnabled();
  });

  it('re-checks grants when the window regains focus', async () => {
    const requestPermissions = vi.fn(async () =>
      perms({ fineLocation: true, coarseLocation: true }),
    );
    const bridge = makeBridge({ requestPermissions });

    render(<CaptureSetup native defaultOpen loadBridge={async () => bridge} />);

    await waitFor(() => expect(requestPermissions).toHaveBeenCalledTimes(1));

    fireEvent(window, new Event('focus'));

    await waitFor(() => expect(requestPermissions).toHaveBeenCalledTimes(2));
  });

  it('re-checks grants when the document becomes visible again', async () => {
    const requestPermissions = vi.fn(async () =>
      perms({ fineLocation: true, coarseLocation: true }),
    );
    const bridge = makeBridge({ requestPermissions });

    render(<CaptureSetup native defaultOpen loadBridge={async () => bridge} />);

    await waitFor(() => expect(requestPermissions).toHaveBeenCalledTimes(1));

    const descriptor = Object.getOwnPropertyDescriptor(Document.prototype, 'visibilityState');
    Object.defineProperty(document, 'visibilityState', {
      configurable: true,
      get: () => 'visible',
    });
    fireEvent(document, new Event('visibilitychange'));

    await waitFor(() => expect(requestPermissions).toHaveBeenCalledTimes(2));

    if (descriptor) {
      Object.defineProperty(Document.prototype, 'visibilityState', descriptor);
    } else {
      delete (document as unknown as Record<string, unknown>).visibilityState;
    }
  });

  it('disables Record a walk until location is granted, then starts and stops', async () => {
    const requestPermissions = vi
      .fn()
      .mockResolvedValueOnce(none)
      .mockResolvedValueOnce(perms({ fineLocation: true, coarseLocation: true }));
    const start = vi.fn(async () => state({ recording: true, sessionId: 'act_test' }));
    const stop = vi.fn(async () => state());
    const bridge = makeBridge({ requestPermissions, start, stop });

    render(<CaptureSetup native defaultOpen loadBridge={async () => bridge} />);

    const button = await screen.findByRole('button', { name: 'Record a walk' });
    expect(button).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: 'Verify' }));
    await waitFor(() => expect(button).toBeEnabled());

    fireEvent.click(button);
    await waitFor(() => expect(start).toHaveBeenCalledTimes(1));
    expect(await screen.findByRole('button', { name: 'Stop recording' })).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Stop recording' }));
    await waitFor(() => expect(stop).toHaveBeenCalledTimes(1));
  });

  it('does not block the archive when the bridge is unavailable', async () => {
    render(
      <CaptureSetup
        native
        defaultOpen
        loadBridge={async () => {
          throw new MovementUnavailableError();
        }}
      />,
    );

    expect(
      await screen.findByText(/Tap-to-start recording runs inside the Potaeto Android app/),
    ).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Verify' })).not.toBeInTheDocument();
  });

  it('renders a short note, not a checklist, outside the Android app', () => {
    render(<CaptureSetup native={false} defaultOpen />);

    expect(screen.getByText(/inside the Potaeto Android app/)).toBeInTheDocument();
    expect(screen.queryByLabelText('Activity recognition')).not.toBeInTheDocument();
    expect(screen.getByText('Android app only')).toBeInTheDocument();
  });
});
