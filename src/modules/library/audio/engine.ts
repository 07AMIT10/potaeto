/**
 * Single audio engine per client.
 *
 * Android Tauri gets the native Media3 engine (keeps playing when the WebView
 * is backgrounded); every other runtime gets the HTML `<audio>` engine. The
 * choice is made once and cached: two engines would fight over audio focus and
 * duplicate Media Session registrations.
 */

import { isNativeAudioAvailable } from '@/modules/library/native/audiobook';
import { HtmlAudioEngine } from './html-engine';
import { NativeAudioEngine } from './native-engine';
import type { AudioEngine } from './types';

export type AudioEngineKind = 'native' | 'html';

let sharedEngine: AudioEngine | null = null;
let sharedKind: AudioEngineKind | null = null;

/**
 * Return the process-wide engine, creating it on first use.
 *
 * Repeated calls return the same instance, so React StrictMode double-renders
 * and route transitions cannot spawn a second player.
 */
export function createAudioEngine(): AudioEngine {
  if (sharedEngine) return sharedEngine;

  if (isNativeAudioAvailable()) {
    sharedEngine = new NativeAudioEngine();
    sharedKind = 'native';
  } else {
    sharedEngine = new HtmlAudioEngine();
    sharedKind = 'html';
  }
  return sharedEngine;
}

export function getAudioEngine(): AudioEngine {
  return createAudioEngine();
}

/** Which implementation is active, or `null` before first use. */
export function getAudioEngineKind(): AudioEngineKind | null {
  return sharedKind;
}

/** Vitest hook: forget the cached engine between cases. */
export function resetAudioEngineForTests(): void {
  sharedEngine = null;
  sharedKind = null;
}
