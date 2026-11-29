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

/** Platform detection is controlled per test; no Tauri plugins are loaded. */
const platform = vi.hoisted(() => ({
  isTauri: vi.fn(() => false),
}));

vi.mock('@/lib/native/platform', () => ({
  isTauri: platform.isTauri,
}));

import {
  MOVEMENT_COMMANDS,
  MOVEMENT_POSITION_EVENT,
  MOVEMENT_STATE_EVENT,
  MovementConfigurationError,
  MovementUnavailableError,
  emptyMovementState,
  isMovementNativeAvailable,
  loadMovementBridge,
  normalizeMovementPermissions,
  normalizeMovementPosition,
  normalizeMovementState,
  readMovementConfig,
  subscribeMovementPosition,
  subscribeMovementState,
  type MovementPosition,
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
  platform.isTauri.mockReturnValue(true);
  vi.spyOn(window.navigator, 'userAgent', 'get').mockReturnValue(userAgent);
}

function leaveTauri(): void {
  platform.isTauri.mockReturnValue(false);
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

describe('live position events', () => {
  const validPosition: MovementPosition = {
    sessionId: 'act_example',
    seq: 7,
    tMs: 1_700_000_000_123,
    lat: 37.7749,
    lon: -122.4194,
    eleM: 12.5,
    speedMps: 1.4,
    headingDeg: 270.5,
    accuracyM: 6,
  };

  it('names the event "position"', () => {
    expect(MOVEMENT_POSITION_EVENT).toBe('position');
  });

  it('normalizes a complete payload unchanged', () => {
    expect(normalizeMovementPosition(validPosition)).toEqual(validPosition);
  });

  it('accepts exact coordinate bounds and null optionals', () => {
    expect(
      normalizeMovementPosition({
        sessionId: 'act_example',
        seq: 0,
        tMs: 0,
        lat: -90,
        lon: 180,
      }),
    ).toEqual({
      sessionId: 'act_example',
      seq: 0,
      tMs: 0,
      lat: -90,
      lon: 180,
      eleM: null,
      speedMps: null,
      headingDeg: null,
      accuracyM: null,
    });
  });

  it('rejects missing or blank session ids', () => {
    expect(normalizeMovementPosition(undefined)).toBeNull();
    expect(normalizeMovementPosition(null)).toBeNull();
    expect(normalizeMovementPosition({ ...validPosition, sessionId: '' })).toBeNull();
    expect(normalizeMovementPosition({ ...validPosition, sessionId: '  ' })).toBeNull();
    expect(normalizeMovementPosition({ ...validPosition, sessionId: 42 })).toBeNull();
  });

  it('rejects non-finite or out-of-range coordinates', () => {
    expect(normalizeMovementPosition({ ...validPosition, lat: 90.1 })).toBeNull();
    expect(normalizeMovementPosition({ ...validPosition, lat: -90.1 })).toBeNull();
    expect(normalizeMovementPosition({ ...validPosition, lat: Number.NaN })).toBeNull();
    expect(normalizeMovementPosition({ ...validPosition, lon: 180.1 })).toBeNull();
    expect(normalizeMovementPosition({ ...validPosition, lon: -180.1 })).toBeNull();
    expect(
      normalizeMovementPosition({ ...validPosition, lon: Number.POSITIVE_INFINITY }),
    ).toBeNull();
  });

  it('rejects non-finite time and negative or non-finite sequence', () => {
    expect(normalizeMovementPosition({ ...validPosition, tMs: Number.NaN })).toBeNull();
    expect(normalizeMovementPosition({ ...validPosition, seq: -1 })).toBeNull();
    expect(normalizeMovementPosition({ ...validPosition, seq: Number.NaN })).toBeNull();
  });

  it('nulls invalid optional numbers without dropping the fix', () => {
    expect(
      normalizeMovementPosition({
        ...validPosition,
        eleM: 'high',
        speedMps: Number.NaN,
        headingDeg: null,
        accuracyM: Number.POSITIVE_INFINITY,
      }),
    ).toEqual({
      ...validPosition,
      eleM: null,
      speedMps: null,
      headingDeg: null,
      accuracyM: null,
    });
  });

  it('subscribes to the position event and normalizes delivered fixes', async () => {
    enterTauri(ANDROID_UA);
    const unregister = vi.fn();
    core.addPluginListener.mockResolvedValueOnce({ unregister });
    const received: MovementPosition[] = [];

    const bridge = await loadMovementBridge();
    expect(typeof bridge.onPosition).toBe('function');

    const handle = await subscribeMovementPosition((position) => received.push(position));

    expect(core.addPluginListener).toHaveBeenCalledTimes(1);
    const [plugin, event, listener] = core.addPluginListener.mock.calls[0];
    expect(plugin).toBe('movement');
    expect(event).toBe(MOVEMENT_POSITION_EVENT);
    expect(core.invoke).not.toHaveBeenCalled();

    listener(validPosition);
    listener({ ...validPosition, sessionId: 'act_bad', lat: 120 });
    listener({ ...validPosition, seq: -3 });
    expect(received).toEqual([validPosition]);

    await handle.unregister();
    expect(unregister).toHaveBeenCalledTimes(1);
  });

  it('rejects position subscriptions outside the Android app', async () => {
    const web = await rejection(subscribeMovementPosition(() => {}));
    expect(web).toBeInstanceOf(MovementUnavailableError);
    expect(web.code).toBe('unavailable');

    enterTauri(DESKTOP_UA);
    const desktop = await rejection(subscribeMovementPosition(() => {}));
    expect(desktop).toBeInstanceOf(MovementUnavailableError);
    expect(desktop.code).toBe('unavailable');
    expect(core.addPluginListener).not.toHaveBeenCalled();
  });
});
