/**
 * Bridge to the local `tauri-plugin-audiobook` plugin.
 *
 * This module is the only place that knows the plugin's command names and
 * payload shape. It is safe to import on the web: nothing touches
 * `@tauri-apps/api/core` until `loadAudiobookBridge()` is awaited, and every
 * failure is surfaced as a rejected promise the native engine can degrade on.
 */

import { isTauri } from '@/lib/native/platform';

const PLUGIN = 'audiobook';

/** Commands registered by the Rust bridge. */
export const AUDIOBOOK_COMMANDS = {
  initialize: `plugin:${PLUGIN}|initialize`,
  configure: `plugin:${PLUGIN}|configure`,
  play: `plugin:${PLUGIN}|play`,
  pause: `plugin:${PLUGIN}|pause`,
  resume: `plugin:${PLUGIN}|resume`,
  stop: `plugin:${PLUGIN}|stop`,
  seekTo: `plugin:${PLUGIN}|seek_to`,
  setRate: `plugin:${PLUGIN}|set_rate`,
  setSleepTimer: `plugin:${PLUGIN}|set_sleep_timer`,
  getState: `plugin:${PLUGIN}|get_state`,
  consumeOpenPlayer: `plugin:${PLUGIN}|consume_open_player`,
  dispose: `plugin:${PLUGIN}|dispose`,
} as const;

export const AUDIOBOOK_STATE_EVENT = 'state';
/** Pushed when the media notification / session activity asks for the player. */
export const AUDIOBOOK_OPEN_EVENT = 'open_player';

export interface PluginListenerHandle {
  unregister: () => Promise<void> | void;
}

export interface AudiobookBridge {
  invoke: <T>(command: string, args?: Record<string, unknown>) => Promise<T>;
  addPluginListener: <T>(
    plugin: string,
    event: string,
    callback: (payload: T) => void,
  ) => Promise<PluginListenerHandle>;
}

/** True when the app is running inside any Tauri WebView. */
export function isTauriRuntime(): boolean {
  return isTauri();
}

export function isAndroidRuntime(): boolean {
  return (
    typeof navigator !== 'undefined' && /android/i.test(navigator.userAgent ?? '')
  );
}

/**
 * The native player only exists on Android. Desktop Tauri keeps the HTML
 * engine (the WebView owns playback there), which also keeps a single audio
 * pipeline per client.
 */
export function isNativeAudioAvailable(): boolean {
  return isTauriRuntime() && isAndroidRuntime();
}

/**
 * Resolve the plugin bridge. The dynamic import keeps `@tauri-apps/api/core`
 * out of the web bundle path and lets Vitest run without Tauri present.
 */
export async function loadAudiobookBridge(): Promise<AudiobookBridge> {
  if (!isTauriRuntime()) {
    throw new Error('audiobook plugin unavailable outside Tauri');
  }
  const core = await import('@tauri-apps/api/core');
  if (typeof core.invoke !== 'function') {
    throw new Error('tauri invoke is unavailable');
  }
  return {
    invoke: (command, args) => core.invoke(command, args),
    addPluginListener: (plugin, event, callback) =>
      core.addPluginListener(plugin, event, callback),
  };
}

/**
 * Ask the plugin whether the media notification requested the player (the
 * Kotlin side exposes the pending flag through the session-activity intent).
 * Best effort: `null` when the bridge or the command is unavailable.
 */
export async function consumeOpenPlayer(): Promise<AudiobookOpenPlayerResult | null> {
  try {
    const bridge = await loadAudiobookBridge();
    const result = await bridge.invoke<AudiobookOpenPlayerResult>(
      AUDIOBOOK_COMMANDS.consumeOpenPlayer,
    );
    return {
      open: Boolean(result?.open),
      mediaId: typeof result?.mediaId === 'string' ? result.mediaId : null,
    };
  } catch {
    return null;
  }
}

/**
 * Listen for `open_player` pushes (media notification tap). Returns an
 * unregister handle, or `null` when the bridge is unavailable.
 */
export async function addOpenPlayerListener(
  callback: (payload: AudiobookOpenPlayerResult) => void,
): Promise<PluginListenerHandle | null> {
  try {
    const bridge = await loadAudiobookBridge();
    return await bridge.addPluginListener<AudiobookOpenPlayerResult>(
      PLUGIN,
      AUDIOBOOK_OPEN_EVENT,
      callback,
    );
  } catch {
    return null;
  }
}

/** Arguments for `plugin:audiobook|configure` (core access for the reporter). */
export interface AudiobookConfigureArgs {
  coreBaseUrl: string | null;
  /** Device bearer token. Only ever passed to the plugin, never logged. */
  authToken: string | null;
}

/** Result of `plugin:audiobook|consume_open_player` (camelCase keys). */
export interface AudiobookOpenPlayerResult {
  open: boolean;
  mediaId: string | null;
}

/**
 * Raw `AudioState` pushed by the Kotlin/Rust side. Field names are accepted in
 * both camelCase and snake_case so a plugin JSON rename cannot break the UI.
 */
export interface AudiobookNativeState {
  status?: string;
  isPlaying?: boolean;
  is_playing?: boolean;
  buffering?: boolean;
  positionMs?: number;
  position_ms?: number;
  durationMs?: number;
  duration_ms?: number;
  bufferedMs?: number;
  buffered_ms?: number;
  rate?: number;
  speed?: number;
  mediaId?: string;
  media_id?: string;
  error?: string | null;
}

/** Payload sent to `plugin:audiobook|play`. */
export interface AudiobookNativePlayRequest {
  url: string;
  mediaId: string;
  title: string;
  artist: string;
  artworkUrl?: string;
  durationMs: number;
  startPositionMs: number;
  rate: number;
  isHls: boolean;
  chapters: Array<{ title: string; startMs: number }>;
  /** Chapter the native progress reporter should attribute playback to. */
  chapterId?: string;
}
