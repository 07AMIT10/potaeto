import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

/**
 * The Tauri core module is mocked but recorded: the "outside Tauri" test
 * asserts that `loadMovementBridge` rejects without ever importing it.
 */
const core = vi.hoisted(() => ({
  imported: 0,
  invoke: vi.fn(),
  addPluginListener: vi.fn(),
}));

vi.mock('@tauri-apps/api/core', () => {
  core.imported += 1;
  return { invoke: core.invoke, addPluginListener: core.addPluginListener };
});

import {
  MOVEMENT_COMMANDS,
  MOVEMENT_STATE_EVENT,
  MovementConfigurationError,
  MovementUnavailableError,
  emptyMovementState,
  isMovementNativeAvailable,
  loadMovementBridge,
  normalizeMovementPermissions,
  normalizeMovementState,
  readMovementConfig,
  subscribeMovementState,
  type MovementState,
} from './movement';

const ANDROID_UA =
  'Mozilla/5.0 (Linux; Android 16) AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/140.0 Mobile Safari/537.36';
const DESKTOP_UA =
  'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0 Safari/537.36';

const RECORDED_STATE = {
  armed: true,
  recording: false,
  sessionId: 'act_example',
  startedAt: 1_700_000_000_000,
  points: 7,
  error: null,
};

function enterTauri(userAgent: string): void {
  (window as unknown as Record<string, unknown>).__TAURI_INTERNALS__ = {};
  vi.spyOn(window.navigator, 'userAgent', 'get').mockReturnValue(userAgent);
}

function leaveTauri(): void {
  delete (window as unknown as Record<string, unknown>).__TAURI_INTERNALS__;
  delete (window as unknown as Record<string, unknown>).__TAURI__;
}

/** Awaits a rejected promise and returns the reason as the bridge error type. */
async function rejection(promise: Promise<unknown>): Promise<MovementUnavailableError> {
  try {
    await promise;
  } catch (error) {
    return error as MovementUnavailableError;
  }
  throw new Error('expected the promise to reject');
}

beforeEach(() => {
  leaveTauri();
  window.localStorage.clear();
  core.invoke.mockReset();
  core.invoke.mockResolvedValue(RECORDED_STATE);
  core.addPluginListener.mockReset();
  core.addPluginListener.mockResolvedValue({ unregister: vi.fn() });
});

afterEach(() => {
  vi.restoreAllMocks();
  leaveTauri();
  window.localStorage.clear();
});

describe('movement command names', () => {
  it('matches the Rust plugin command names one-for-one', () => {
    expect(MOVEMENT_COMMANDS).toEqual({
      configure: 'plugin:movement|configure',
      arm: 'plugin:movement|arm',
      disarm: 'plugin:movement|disarm',
      syncArmed: 'plugin:movement|sync_armed',
      start: 'plugin:movement|start',
      stop: 'plugin:movement|stop',
      pause: 'plugin:movement|pause',
      resume: 'plugin:movement|resume',
      getState: 'plugin:movement|get_state',
      requestPermissions: 'plugin:movement|request_permissions',
      requestForegroundPermissions: 'plugin:movement|request_foreground_permissions',
      openSystemSettings: 'plugin:movement|open_system_settings',
    });
    expect(MOVEMENT_STATE_EVENT).toBe('state');
  });
});

describe('availability', () => {
  it('is available only inside the Android Tauri WebView', () => {
    expect(isMovementNativeAvailable()).toBe(false);

    enterTauri(DESKTOP_UA);
    expect(isMovementNativeAvailable()).toBe(false);

    vi.restoreAllMocks();
    enterTauri(ANDROID_UA);
    expect(isMovementNativeAvailable()).toBe(true);
  });

  it('returns unavailable without importing Tauri core on the web', async () => {
    const importsBefore = core.imported;

    const error = await rejection(loadMovementBridge());

    expect(error).toBeInstanceOf(MovementUnavailableError);
    expect(error).toMatchObject({ name: 'MovementUnavailableError', code: 'unavailable' });
    expect(error.message).toContain('unavailable');
    expect(core.imported).toBe(importsBefore);
    expect(core.invoke).not.toHaveBeenCalled();
    expect(core.addPluginListener).not.toHaveBeenCalled();
  });

  it('returns unavailable on desktop Tauri', async () => {
    enterTauri(DESKTOP_UA);

    const error = await rejection(loadMovementBridge());

    expect(error).toBeInstanceOf(MovementUnavailableError);
    expect(error.code).toBe('unavailable');
    expect(core.invoke).not.toHaveBeenCalled();
  });

  it('returns unavailable when subscribing outside the Android app', async () => {
    const error = await rejection(subscribeMovementState(() => {}));

    expect(error).toBeInstanceOf(MovementUnavailableError);
    expect(error.code).toBe('unavailable');
    expect(core.addPluginListener).not.toHaveBeenCalled();
  });
});

describe('bridge commands', () => {
  beforeEach(() => {
    enterTauri(ANDROID_UA);
    window.localStorage.setItem('potaeto_core_url', 'https://core.example');
    window.localStorage.setItem('potaeto_device_token', 'device-token');
  });

  it('sends configure with camelCase args and normalizes the reply', async () => {
    core.invoke.mockResolvedValueOnce({ ...RECORDED_STATE, sessionId: null });
    const bridge = await loadMovementBridge();

    const state = await bridge.configure('https://core.example', 'device-token');

    expect(core.invoke).toHaveBeenCalledWith(MOVEMENT_COMMANDS.configure, {
      baseUrl: 'https://core.example',
      token: 'device-token',
    });
    expect(state).toEqual({ ...RECORDED_STATE, sessionId: null });
  });

  it('configures from localStorage before arm and start', async () => {
    const bridge = await loadMovementBridge();

    await bridge.arm();
    expect(core.invoke.mock.calls.slice(0, 2)).toEqual([
      [
        MOVEMENT_COMMANDS.configure,
        { baseUrl: 'https://core.example', token: 'device-token' },
      ],
      [MOVEMENT_COMMANDS.arm, undefined],
    ]);

    core.invoke.mockClear();
    await bridge.start();
    expect(core.invoke.mock.calls.slice(0, 2)).toEqual([
      [
        MOVEMENT_COMMANDS.configure,
        { baseUrl: 'https://core.example', token: 'device-token' },
      ],
      [MOVEMENT_COMMANDS.start, undefined],
    ]);
  });

  it('refuses to arm or start without a core URL and paired token', async () => {
    window.localStorage.clear();
    const bridge = await loadMovementBridge();

    await expect(bridge.arm()).rejects.toBeInstanceOf(MovementConfigurationError);
    await expect(bridge.start()).rejects.toBeInstanceOf(MovementConfigurationError);
    expect(core.invoke).not.toHaveBeenCalled();
    expect(readMovementConfig()).toBeNull();
  });

  it('maps each lifecycle method to its command', async () => {
    const bridge = await loadMovementBridge();

    await bridge.disarm();
    expect(core.invoke).toHaveBeenLastCalledWith(MOVEMENT_COMMANDS.disarm, undefined);

    await bridge.pause();
    expect(core.invoke).toHaveBeenLastCalledWith(MOVEMENT_COMMANDS.pause, undefined);

    await bridge.resume();
    expect(core.invoke).toHaveBeenLastCalledWith(MOVEMENT_COMMANDS.resume, undefined);

    await bridge.stop();
    expect(core.invoke).toHaveBeenLastCalledWith(MOVEMENT_COMMANDS.stop, undefined);

    await bridge.getState();
    expect(core.invoke).toHaveBeenLastCalledWith(MOVEMENT_COMMANDS.getState, undefined);

    await bridge.syncArmed(true);
    expect(core.invoke).toHaveBeenLastCalledWith(MOVEMENT_COMMANDS.syncArmed, {
      armed: true,
    });

    expect(core.invoke).toHaveBeenCalledTimes(6);
  });

  it('normalizes a partial state reply instead of trusting it', async () => {
    core.invoke.mockResolvedValueOnce({ recording: true, points: -3 });
    const bridge = await loadMovementBridge();

    await expect(bridge.getState()).resolves.toEqual({
      ...emptyMovementState(),
      recording: true,
    });
  });

  it('sends request_permissions and normalizes the grants', async () => {
    core.invoke.mockResolvedValueOnce({
      activityRecognition: true,
      notifications: false,
      fineLocation: true,
      coarseLocation: true,
      backgroundLocation: false,
      batteryOptimizationsIgnored: true,
    });
    const bridge = await loadMovementBridge();

    const permissions = await bridge.requestPermissions();

    expect(core.invoke).toHaveBeenCalledWith(
      MOVEMENT_COMMANDS.requestPermissions,
      undefined,
    );
    expect(permissions).toEqual({
      activityRecognition: true,
      notifications: false,
      fineLocation: true,
      coarseLocation: true,
      backgroundLocation: false,
      batteryOptimizationsIgnored: true,
    });
  });

  it('opens the foreground permission dialog through its command', async () => {
    core.invoke.mockResolvedValueOnce({ fineLocation: true, coarseLocation: true });
    const bridge = await loadMovementBridge();

    await expect(bridge.requestForegroundPermissions()).resolves.toMatchObject({
      fineLocation: true,
    });
    expect(core.invoke).toHaveBeenCalledWith(
      MOVEMENT_COMMANDS.requestForegroundPermissions,
      undefined,
    );
  });

  it('opens a system settings page with the requested target', async () => {
    const bridge = await loadMovementBridge();

    await bridge.openSystemSettings('background_location');
    expect(core.invoke).toHaveBeenLastCalledWith(
      MOVEMENT_COMMANDS.openSystemSettings,
      { target: 'background_location' },
    );

    await bridge.openSystemSettings('battery');
    expect(core.invoke).toHaveBeenLastCalledWith(
      MOVEMENT_COMMANDS.openSystemSettings,
      { target: 'battery' },
    );
  });
});

describe('core config from storage', () => {
  it('trims the URL and requires both values', () => {
    window.localStorage.setItem('potaeto_core_url', ' https://core.example/ ');
    expect(readMovementConfig()).toBeNull();

    window.localStorage.setItem('potaeto_device_token', ' device-token ');
    expect(readMovementConfig()).toEqual({
      baseUrl: 'https://core.example',
      token: 'device-token',
    });
  });

  it('returns null outside a browser storage context', () => {
    const original = Object.getOwnPropertyDescriptor(window, 'localStorage');
    Object.defineProperty(window, 'localStorage', {
      configurable: true,
      get() {
        throw new Error('blocked');
      },
    });

    expect(readMovementConfig()).toBeNull();

    if (original) Object.defineProperty(window, 'localStorage', original);
  });
});

describe('state event subscription', () => {
  beforeEach(() => {
    enterTauri(ANDROID_UA);
  });

  it('registers addPluginListener and forwards normalized snapshots', async () => {
    const unregister = vi.fn();
    core.addPluginListener.mockResolvedValueOnce({ unregister });
    const received: MovementState[] = [];

    const handle = await subscribeMovementState((state) => received.push(state));

    expect(core.addPluginListener).toHaveBeenCalledTimes(1);
    const [plugin, event, listener] = core.addPluginListener.mock.calls[0];
    expect(plugin).toBe('movement');
    expect(event).toBe(MOVEMENT_STATE_EVENT);
    expect(core.invoke).not.toHaveBeenCalled();

    listener({
      recording: true,
      sessionId: 'act_example',
      startedAt: 1_700_000_000_000,
      points: 42,
    });

    expect(received).toEqual([
      {
        armed: false,
        recording: true,
        sessionId: 'act_example',
        startedAt: 1_700_000_000_000,
        points: 42,
        error: null,
      },
    ]);

    await handle.unregister();
    expect(unregister).toHaveBeenCalledTimes(1);
  });

  it('surfaces a listener payload error string without throwing', async () => {
    const received: MovementState[] = [];
    await subscribeMovementState((state) => received.push(state));
    const listener = core.addPluginListener.mock.calls[0][2];

    listener({ error: 'permission revoked' });

    expect(received).toEqual([
      { ...emptyMovementState(), error: 'permission revoked' },
    ]);
  });
});

describe('normalization', () => {
  it('falls back to the idle state for missing or malformed fields', () => {
    expect(normalizeMovementState(undefined)).toEqual(emptyMovementState());
    expect(normalizeMovementState(null)).toEqual(emptyMovementState());
    expect(
      normalizeMovementState({
        armed: 'yes',
        recording: 1,
        sessionId: '',
        startedAt: 'yesterday',
        points: Number.NaN,
        error: '',
      }),
    ).toEqual(emptyMovementState());
  });

  it('defaults every permission to false when absent or not boolean', () => {
    expect(normalizeMovementPermissions(undefined)).toEqual({
      activityRecognition: false,
      notifications: false,
      fineLocation: false,
      coarseLocation: false,
      backgroundLocation: false,
      batteryOptimizationsIgnored: false,
    });
    expect(
      normalizeMovementPermissions({
        fineLocation: 'granted',
        backgroundLocation: true,
      }),
    ).toEqual({
      activityRecognition: false,
      notifications: false,
      fineLocation: false,
      coarseLocation: false,
      backgroundLocation: true,
      batteryOptimizationsIgnored: false,
    });
  });
});
