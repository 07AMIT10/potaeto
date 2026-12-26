/**
 * Journal vault selection + device-local journal preferences.
 *
 * `selectJournalVault()` is the single seam between the two vaults:
 * the Android native vault (Task 7) inside the Tauri Android app, the
 * OPFS vault everywhere else (laptop browser). Selection is synchronous —
 * it keys off the bridge's `isJournalNativeAvailable()` signal (Tauri
 * runtime + Android UA) — and constructing either vault never touches
 * storage or the plugin, so picking one cannot throw at selection time.
 * Callers only ever see the `JournalVault` interface; UI code does not
 * import a concrete vault.
 *
 * Device identity and the live-helper preference are device-local, so
 * they live here too: the device id is a persisted random id, and live
 * listening defaults OFF (spec §7.4) until the user explicitly opts in.
 */

import { isJournalNativeAvailable } from '@/modules/journal/native/journal';
import { OpfsJournalVault, type JournalVault } from './vault';
import { NativeJournalVault } from './vault-native';

/**
 * The vault for this device: native segment store in the Android app,
 * OPFS on the laptop browser. Synchronous by design so every existing
 * call site stays a one-liner.
 */
export function selectJournalVault(): JournalVault {
  if (isJournalNativeAvailable()) {
    return new NativeJournalVault();
  }
  return new OpfsJournalVault();
}

const DEVICE_ID_KEY = 'journal_device_id';

/** Stable per-install device id, generated once and persisted locally. */
export function getOrCreateJournalDeviceId(
  storage?: Pick<Storage, 'getItem' | 'setItem'> | null,
): string {
  const store =
    storage ??
    (typeof localStorage !== 'undefined' ? localStorage : null);
  if (!store) return 'unknown-device';
  try {
    const existing = store.getItem(DEVICE_ID_KEY);
    if (existing && existing.trim()) return existing;
    const created =
      typeof globalThis.crypto?.randomUUID === 'function'
        ? globalThis.crypto.randomUUID()
        : `device-${Date.now()}`;
    store.setItem(DEVICE_ID_KEY, created);
    return created;
  } catch {
    return 'unknown-device';
  }
}

/** localStorage key for the live-helper opt-in (spec §7.4, Task 8 wires the tap). */
export const LIVE_HELPER_STORAGE_KEY = 'journal_live_helper';

/** Live listening while recording: factory default OFF, remembered after opt-in. */
export function readLiveHelperEnabled(
  storage?: Pick<Storage, 'getItem'> | null,
): boolean {
  const store =
    storage ??
    (typeof localStorage !== 'undefined' ? localStorage : null);
  if (!store) return false;
  try {
    return store.getItem(LIVE_HELPER_STORAGE_KEY) === 'true';
  } catch {
    return false;
  }
}

export function writeLiveHelperEnabled(
  enabled: boolean,
  storage?: Pick<Storage, 'setItem'> | null,
): void {
  const store =
    storage ??
    (typeof localStorage !== 'undefined' ? localStorage : null);
  if (!store) return;
  try {
    store.setItem(LIVE_HELPER_STORAGE_KEY, enabled ? 'true' : 'false');
  } catch {
    // Preference persistence is best-effort; the in-memory toggle still applies.
  }
}
