/**
 * Bridge to the local `tauri-plugin-movement` plugin.
 *
 * This module is the only place that knows the plugin's command names and
 * payload shape. It is safe to import on the web: nothing touches
 * `@tauri-apps/api/core` until `loadMovementBridge()` is awaited, and on
 * anything other than the Android Tauri WebView that call rejects with a
 * `MovementUnavailableError` (`code === 'unavailable'`).
 *
 * `arm` and `start` first hand the core URL and device token from
 * `localStorage` to the native side, so a background upload never depends on a
 * live WebView.
 */

import { resolveCoreBaseUrl } from '@/lib/core/config';
import { isTauri } from '@/lib/native/platform';

const PLUGIN = 'movement';

/** localStorage keys written during pairing / server settings. */
export const MOVEMENT_CORE_URL_KEY = 'potaeto_core_url';
export const MOVEMENT_DEVICE_TOKEN_KEY = 'potaeto_device_token';

/** Commands registered by the Rust bridge. */
export const MOVEMENT_COMMANDS = {
  configure: `plugin:${PLUGIN}|configure`,
  arm: `plugin:${PLUGIN}|arm`,
  disarm: `plugin:${PLUGIN}|disarm`,
  syncArmed: `plugin:${PLUGIN}|sync_armed`,
  start: `plugin:${PLUGIN}|start`,
  stop: `plugin:${PLUGIN}|stop`,
  pause: `plugin:${PLUGIN}|pause`,
  resume: `plugin:${PLUGIN}|resume`,
  getState: `plugin:${PLUGIN}|get_state`,
  requestPermissions: `plugin:${PLUGIN}|request_permissions`,
  requestForegroundPermissions: `plugin:${PLUGIN}|request_foreground_permissions`,
  openSystemSettings: `plugin:${PLUGIN}|open_system_settings`,
} as const;

/** System screens the setup checklist can open. */
export type MovementSettingsTarget = 'background_location' | 'battery' | 'app';

/** Event name for `addPluginListener('movement', 'state')`. */
export const MOVEMENT_STATE_EVENT = 'state';

/** Event name for `addPluginListener('movement', 'position')`. */
export const MOVEMENT_POSITION_EVENT = 'position';

/** Error code used when the native plugin cannot be reached. */
export const MOVEMENT_UNAVAILABLE_CODE = 'unavailable';

/** Error code used when the core URL / device token are missing. */
export const MOVEMENT_UNCONFIGURED_CODE = 'unconfigured';

/** Core URL + bearer token used by the background uploader. */
export interface MovementCoreConfig {
  baseUrl: string;
  token: string;
}

export interface PluginListenerHandle {
  unregister: () => Promise<void> | void;
}

/**
 * Recorder snapshot. Field names match the Rust `MovementState` and the
 * Kotlin `MovementState` (camelCase on the wire).
 */
export interface MovementState {
  /** Automatic capture (step watcher) is armed. */
  armed: boolean;
  /** A session is currently recording. */
  recording: boolean;
  /** Server-side `act_...` id once a session exists. */
  sessionId: string | null;
  /** Recording start, UTC epoch milliseconds. */
  startedAt: number | null;
  /** Locally persisted sample count for the open session. */
  points: number;
  /** Last error surfaced by the recorder, if any. */
  error: string | null;
}

/**
 * A live GPS fix pushed on the `position` event. Field names match the Kotlin
 * `MovementPosition`; optional values are null when the platform omits them.
 */
export interface MovementPosition {
  /** Server-side `act_...` id of the session that recorded the fix. */
  sessionId: string;
  /** Monotonic sample index within the session. */
  seq: number;
  /** Fix time, UTC epoch milliseconds. */
  tMs: number;
  /** Latitude in degrees, -90..90. */
  lat: number;
  /** Longitude in degrees, -180..180. */
  lon: number;
  /** Altitude in metres, or null. */
  eleM: number | null;
  /** Ground speed in metres per second, or null. */
  speedMps: number | null;
  /** GPS bearing in degrees, or null. */
  headingDeg: number | null;
  /** Horizontal accuracy in metres, or null. */
  accuracyM: number | null;
}

/** Runtime/background grants reported by `request_permissions`. */
export interface MovementPermissions {
  activityRecognition: boolean;
  notifications: boolean;
  fineLocation: boolean;
  coarseLocation: boolean;
  backgroundLocation: boolean;
  batteryOptimizationsIgnored: boolean;
}

/** The bridge surface, mirroring the command names one-for-one. */
export interface MovementBridge {
  configure: (baseUrl: string, token: string) => Promise<MovementState>;
  arm: () => Promise<MovementState>;
  disarm: () => Promise<MovementState>;
  /**
   * Mirrors the armed flag into the Tauri process so it can hold or release
   * `prevent_exit()`. Cheap and idempotent.
   */
  syncArmed: (armed: boolean) => Promise<void>;
  start: () => Promise<MovementState>;
  stop: () => Promise<MovementState>;
  pause: () => Promise<MovementState>;
  resume: () => Promise<MovementState>;
  getState: () => Promise<MovementState>;
  requestPermissions: () => Promise<MovementPermissions>;
  /** Opens the runtime dialog for the missing foreground grants. */
  requestForegroundPermissions: () => Promise<MovementPermissions>;
  /** Opens a system settings page the app cannot grant itself. */
  openSystemSettings: (target: MovementSettingsTarget) => Promise<MovementPermissions>;
  /** Subscribes to the `state` event; call `handle.unregister()` to stop. */
  onState: (callback: (state: MovementState) => void) => Promise<PluginListenerHandle>;
  /** Subscribes to the `position` event; call `handle.unregister()` to stop. */
  onPosition: (callback: (position: MovementPosition) => void) => Promise<PluginListenerHandle>;
}

/** Rejection type for callers outside the Android app. */
export class MovementUnavailableError extends Error {
  readonly code = MOVEMENT_UNAVAILABLE_CODE;

  constructor(message = 'movement plugin unavailable outside the Android app') {
    super(message);
    this.name = 'MovementUnavailableError';
  }
}

/**
 * Rejection type for `arm`/`start` before the core URL and device token are
 * configured. Recording could start, but nothing could ever upload it, so the
 * bridge refuses instead of filling the phone with orphaned rows.
 */
export class MovementConfigurationError extends Error {
  readonly code = MOVEMENT_UNCONFIGURED_CODE;

  constructor(
    message = 'movement: set the core URL and pair this device before recording',
  ) {
    super(message);
    this.name = 'MovementConfigurationError';
  }
}

/**
 * Reads the pairing values the rest of the app writes to `localStorage`.
 *
 * `potaeto_core_url` is the explicit server override; when it is absent the
 * Tauri companion default applies, exactly like `CoreProvider`. The device
 * token is required and never guessed.
 */
export function readMovementConfig(): MovementCoreConfig | null {
  if (typeof window === 'undefined') return null;
  try {
    const explicit = window.localStorage.getItem(MOVEMENT_CORE_URL_KEY)?.trim() ?? '';
    const baseUrl = (explicit || resolveCoreBaseUrl()).replace(/\/+$/, '');
    const token = window.localStorage.getItem(MOVEMENT_DEVICE_TOKEN_KEY)?.trim() ?? '';
    if (!baseUrl || !token) return null;
    return { baseUrl, token };
  } catch {
    // Storage can be blocked in a hardened WebView.
    return null;
  }
}

/** True when the app is running inside any Tauri WebView. */
export function isTauriRuntime(): boolean {
  return isTauri();
}

/** True when the WebView reports an Android user agent. */
export function isAndroidRuntime(): boolean {
  return (
    typeof navigator !== 'undefined' && /android/i.test(navigator.userAgent ?? '')
  );
}

/**
 * The native recorder only exists on Android; desktop Tauri and the browser
 * have no fallback capture path (imports cover them, not this plugin).
 */
export function isMovementNativeAvailable(): boolean {
  return isTauriRuntime() && isAndroidRuntime();
}

/** Default snapshot, used in tests and by callers that start from nothing. */
export function emptyMovementState(): MovementState {
  return {
    armed: false,
    recording: false,
    sessionId: null,
    startedAt: null,
    points: 0,
    error: null,
  };
}

/**
 * Coerces a native payload into [`MovementState`].
 *
 * Missing or wrongly typed fields fall back to the idle value instead of
 * throwing, so an older/newer plugin cannot break the UI.
 */
export function normalizeMovementState(raw: unknown): MovementState {
  const value = (raw ?? {}) as Record<string, unknown>;
  const sessionId = value.sessionId;
  const startedAt = value.startedAt;
  const points = value.points;
  const error = value.error;

  return {
    armed: value.armed === true,
    recording: value.recording === true,
    sessionId:
      typeof sessionId === 'string' && sessionId.length > 0 ? sessionId : null,
    startedAt:
      typeof startedAt === 'number' && Number.isFinite(startedAt)
        ? startedAt
        : null,
    points:
      typeof points === 'number' && Number.isFinite(points) && points >= 0
        ? points
        : 0,
    error: typeof error === 'string' && error.length > 0 ? error : null,
  };
}

/** A numeric field is only usable when it is an actual finite number. */
function finiteOrNull(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

/**
 * Coerces a native position payload into [`MovementPosition`].
 *
 * Returns `null` (rather than throwing or inventing coordinates) when the
 * identity, sequence, time, or coordinates are missing or invalid. Optional
 * measurements degrade to `null` independently so a fix is still usable.
 */
export function normalizeMovementPosition(raw: unknown): MovementPosition | null {
  const value = (raw ?? {}) as Record<string, unknown>;
  const sessionId = value.sessionId;
  if (typeof sessionId !== 'string' || sessionId.trim().length === 0) return null;

  const seq = value.seq;
  const tMs = value.tMs;
  if (
    typeof seq !== 'number' || !Number.isFinite(seq) || seq < 0 ||
    typeof tMs !== 'number' || !Number.isFinite(tMs)
  ) {
    return null;
  }

  const lat = value.lat;
  const lon = value.lon;
  if (
    typeof lat !== 'number' || !Number.isFinite(lat) || Math.abs(lat) > 90 ||
    typeof lon !== 'number' || !Number.isFinite(lon) || Math.abs(lon) > 180
  ) {
    return null;
  }

  return {
    sessionId,
    seq,
    tMs,
    lat,
    lon,
    eleM: finiteOrNull(value.eleM),
    speedMps: finiteOrNull(value.speedMps),
    headingDeg: finiteOrNull(value.headingDeg),
    accuracyM: finiteOrNull(value.accuracyM),
  };
}

/** Coerces a native permission payload; every field defaults to `false`. */
export function normalizeMovementPermissions(raw: unknown): MovementPermissions {
  const value = (raw ?? {}) as Record<string, unknown>;

  return {
    activityRecognition: value.activityRecognition === true,
    notifications: value.notifications === true,
    fineLocation: value.fineLocation === true,
    coarseLocation: value.coarseLocation === true,
    backgroundLocation: value.backgroundLocation === true,
    batteryOptimizationsIgnored: value.batteryOptimizationsIgnored === true,
  };
}

/**
 * Resolve the plugin bridge. The dynamic import keeps `@tauri-apps/api/core`
 * out of the web bundle path and lets Vitest run without Tauri present.
 */
export async function loadMovementBridge(): Promise<MovementBridge> {
  if (!isTauriRuntime()) {
    throw new MovementUnavailableError();
  }
  if (!isAndroidRuntime()) {
    throw new MovementUnavailableError('movement plugin is Android-only');
  }

  const core = await import('@tauri-apps/api/core');
  if (typeof core.invoke !== 'function') {
    throw new Error('tauri invoke is unavailable');
  }

  const invoke = <T>(command: string, args?: Record<string, unknown>) =>
    core.invoke<T>(command, args);

  /**
   * Hands the current pair to the native side before anything can record.
   * Re-reading on every arm/start keeps a server change effective immediately.
   */
  const ensureConfigured = async (): Promise<void> => {
    const config = readMovementConfig();
    if (!config) throw new MovementConfigurationError();
    await invoke(MOVEMENT_COMMANDS.configure, {
      baseUrl: config.baseUrl,
      token: config.token,
    });
  };

  return {
    configure: async (baseUrl, token) =>
      normalizeMovementState(
        await invoke(MOVEMENT_COMMANDS.configure, { baseUrl, token }),
      ),
    arm: async () => {
      await ensureConfigured();
      return normalizeMovementState(await invoke(MOVEMENT_COMMANDS.arm));
    },
    disarm: async () =>
      normalizeMovementState(await invoke(MOVEMENT_COMMANDS.disarm)),
    syncArmed: async (armed) => {
      await invoke(MOVEMENT_COMMANDS.syncArmed, { armed });
    },
    start: async () => {
      await ensureConfigured();
      return normalizeMovementState(await invoke(MOVEMENT_COMMANDS.start));
    },
    stop: async () =>
      normalizeMovementState(await invoke(MOVEMENT_COMMANDS.stop)),
    pause: async () =>
      normalizeMovementState(await invoke(MOVEMENT_COMMANDS.pause)),
    resume: async () =>
      normalizeMovementState(await invoke(MOVEMENT_COMMANDS.resume)),
    getState: async () =>
      normalizeMovementState(await invoke(MOVEMENT_COMMANDS.getState)),
    requestPermissions: async () =>
      normalizeMovementPermissions(
        await invoke(MOVEMENT_COMMANDS.requestPermissions),
      ),
    requestForegroundPermissions: async () =>
      normalizeMovementPermissions(
        await invoke(MOVEMENT_COMMANDS.requestForegroundPermissions),
      ),
    openSystemSettings: async (target) =>
      normalizeMovementPermissions(
        await invoke(MOVEMENT_COMMANDS.openSystemSettings, { target }),
      ),
    onState: (callback) =>
      core.addPluginListener<unknown>(PLUGIN, MOVEMENT_STATE_EVENT, (payload) =>
        callback(normalizeMovementState(payload)),
      ),
    onPosition: (callback) =>
      core.addPluginListener<unknown>(PLUGIN, MOVEMENT_POSITION_EVENT, (payload) => {
        const position = normalizeMovementPosition(payload);
        if (position) callback(position);
      }),
  };
}

/**
 * Convenience wrapper: load the bridge and subscribe in one step.
 *
 * Rejects with `MovementUnavailableError` outside the Android app.
 */
export async function subscribeMovementState(
  callback: (state: MovementState) => void,
): Promise<PluginListenerHandle> {
  const bridge = await loadMovementBridge();
  return bridge.onState(callback);
}

/**
 * Convenience wrapper: load the bridge and subscribe to live fixes in one step.
 *
 * Rejects with `MovementUnavailableError` outside the Android app.
 */
export async function subscribeMovementPosition(
  callback: (position: MovementPosition) => void,
): Promise<PluginListenerHandle> {
  const bridge = await loadMovementBridge();
  return bridge.onPosition(callback);
}
