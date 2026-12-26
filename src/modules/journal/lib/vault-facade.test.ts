import { afterEach, describe, expect, it, vi } from 'vitest';
import { selectJournalVault } from './vault-facade';
import { OpfsJournalVault } from './vault';
import { NativeJournalVault } from './vault-native';

const ORIGINAL_UA = navigator.userAgent;

function setUserAgent(ua: string): void {
  Object.defineProperty(navigator, 'userAgent', {
    value: ua,
    configurable: true,
  });
}

function setTauriPresent(present: boolean): void {
  if (present) {
    (window as unknown as Record<string, unknown>).__TAURI_INTERNALS__ = {};
  } else {
    delete (window as unknown as Record<string, unknown>).__TAURI_INTERNALS__;
  }
}

afterEach(() => {
  setTauriPresent(false);
  setUserAgent(ORIGINAL_UA);
  vi.restoreAllMocks();
});

describe('selectJournalVault', () => {
  it('returns the OPFS vault on the plain web/laptop', () => {
    setTauriPresent(false);
    setUserAgent('Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36');

    const vault = selectJournalVault();
    expect(vault).toBeInstanceOf(OpfsJournalVault);
    expect(vault).not.toBeInstanceOf(NativeJournalVault);
  });

  it('returns the OPFS vault in a desktop Tauri shell (native store is Android-only)', () => {
    setTauriPresent(true);
    setUserAgent('Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36');

    expect(selectJournalVault()).toBeInstanceOf(OpfsJournalVault);
  });

  it('returns the OPFS vault on Android UA without Tauri (mobile browser)', () => {
    setTauriPresent(false);
    setUserAgent('Mozilla/5.0 (Linux; Android 14; Pixel) AppleWebKit/537.36');

    expect(selectJournalVault()).toBeInstanceOf(OpfsJournalVault);
  });

  it('returns the native vault in the Android Tauri app without throwing at selection time', () => {
    setTauriPresent(true);
    setUserAgent('Mozilla/5.0 (Linux; Android 14; Pixel) AppleWebKit/537.36');

    let vault: ReturnType<typeof selectJournalVault> | undefined;
    expect(() => {
      vault = selectJournalVault();
    }).not.toThrow();
    expect(vault).toBeInstanceOf(NativeJournalVault);
  });
});
