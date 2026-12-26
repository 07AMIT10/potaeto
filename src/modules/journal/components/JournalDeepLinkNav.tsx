'use client';

import { useEffect } from 'react';
import { useRouter } from 'next/navigation';
import {
  routeFromHash,
  shouldOpenJournalRecord,
} from '@/modules/journal/lib/reminders';

/**
 * Bridges the Android `potaeto://journal/record` deep link to the
 * record screen. Mirrors `OpenPlayerNav`: a layout-mounted component
 * whose navigation decision is testable, consuming the native-sent
 * `#/journal/record` hash both on mount (cold start from Telegram)
 * and on `hashchange` (warm start while the app is running).
 */
export function JournalDeepLinkNav({
  navigate,
}: {
  /** Navigation seam for tests; defaults to the Next router. */
  navigate?: (url: string) => void;
} = {}) {
  const router = useRouter();

  useEffect(() => {
    const go = () => {
      const route = routeFromHash(window.location.hash);
      if (route && shouldOpenJournalRecord(window.location.pathname)) {
        (navigate ?? ((url: string) => router.push(url)))(route);
      }
    };
    go();
    window.addEventListener('hashchange', go);
    return () => window.removeEventListener('hashchange', go);
  }, [navigate, router]);

  return null;
}
