'use client';

import { useEffect, useState } from 'react';
import { resolveCoreBaseUrl } from './config';

/** localStorage key CoreProvider persists the chosen server URL under. */
const CORE_URL_STORAGE_KEY = 'potaeto_core_url';

/**
 * Lightweight server-url hook for routes that must not boot the full core
 * stack (Dexie `LocalDb`, `SyncEngine`, conversation resolution).
 *
 * `resolveCoreBaseUrl()` only reads `NEXT_PUBLIC_CORE_URL` / the persisted
 * `potaeto_core_url` override / the Tauri default — importing it does not
 * pull in `@/components/providers/CoreProvider` or its Dexie graph. A
 * `storage` listener keeps the value fresh when another tab changes the
 * server; same-tab pairing flows write the override before navigating to
 * routes like /wearables, so the initial read already sees it.
 */
export function useServerBaseUrl(): string {
  const [baseUrl, setBaseUrl] = useState<string>(() => resolveCoreBaseUrl());

  useEffect(() => {
    const onStorage = (event: StorageEvent) => {
      if (event.key === null || event.key === CORE_URL_STORAGE_KEY) {
        setBaseUrl(resolveCoreBaseUrl());
      }
    };
    window.addEventListener('storage', onStorage);
    return () => window.removeEventListener('storage', onStorage);
  }, []);

  return baseUrl;
}
