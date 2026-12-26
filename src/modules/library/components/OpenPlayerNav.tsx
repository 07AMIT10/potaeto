'use client';

import { useEffect } from 'react';
import {
  addOpenPlayerListener,
  consumeOpenPlayer,
  isNativeAudioAvailable,
  type PluginListenerHandle,
} from '@/modules/library/native/audiobook';

/** The media notification opens the player on the library screen. */
const PLAYER_PATH = '/library';

/**
 * Testable navigation decision: every path except the player route itself
 * (with or without a trailing slash) switches to `/library`.
 */
export function shouldOpenPlayer(pathname: string): boolean {
  const normalized = pathname.replace(/\/+$/, '') || '/';
  return normalized !== PLAYER_PATH;
}

export interface OpenPlayerNavProps {
  /**
   * Navigation seam for tests; defaults to a full page navigation, which
   * re-mounts the library provider so it reconnects to the native session.
   */
  navigate?: (url: string) => void;
}

/**
 * Bridges the native media notification to the app UI.
 *
 * The Kotlin side offers two paths, both consumed here: a boolean
 * `open_player` extra on the session-activity intent (read through
 * `consume_open_player`, which also covers a tap while the WebView was still
 * loading) and an `open_player` plugin event pushed while the app is running.
 * Best effort everywhere: on web/desktop, or when the plugin is missing, this
 * component renders nothing and does nothing.
 */
export function OpenPlayerNav({ navigate }: OpenPlayerNavProps = {}) {
  useEffect(() => {
    const navigateToPlayer =
      navigate ?? ((url: string) => window.location.assign(url));
    if (typeof window === 'undefined' || !isNativeAudioAvailable()) return;
    let disposed = false;
    let handle: PluginListenerHandle | null = null;

    const open = async (fallbackOpen: boolean): Promise<void> => {
      const result = await consumeOpenPlayer();
      const requested = result?.open ?? fallbackOpen;
      if (disposed || !requested) return;
      if (shouldOpenPlayer(window.location.pathname)) {
        navigateToPlayer(PLAYER_PATH);
      }
    };

    void (async () => {
      await open(false);
      const registered = await addOpenPlayerListener((payload) => {
        void open(payload?.open ?? false);
      });
      if (disposed) {
        void registered?.unregister();
        return;
      }
      handle = registered;
    })();

    return () => {
      disposed = true;
      void handle?.unregister();
    };
  }, [navigate]);

  return null;
}
