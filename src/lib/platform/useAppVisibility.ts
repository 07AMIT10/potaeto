'use client';

import { useEffect, useRef, useState } from 'react';
import { memMark } from '@/lib/perf/mem-markers';

/**
 * Tracks whether the app is hidden (tab backgrounded, WebView paused, or a
 * system picker covering it) and notifies the owner of every transition.
 *
 * Loop owners install their start/stop controls through the callback; the hook
 * deliberately does not call it on mount, so a mount cannot race a control that
 * does not exist yet. Each event produces exactly one callback invocation so a
 * rAF loop cannot be double-started by duplicate events.
 */
export function useAppVisibility(
  onHiddenChange?: (hidden: boolean) => void,
): { hidden: boolean } {
  const [hidden, setHidden] = useState<boolean>(
    () => typeof document !== 'undefined' && document.visibilityState === 'hidden',
  );
  const callbackRef = useRef(onHiddenChange);
  useEffect(() => {
    callbackRef.current = onHiddenChange;
  });

  useEffect(() => {
    const apply = (next: boolean) => {
      memMark('vis', next ? 'hidden' : 'visible');
      setHidden(next);
      callbackRef.current?.(next);
    };

    const onVisibilityChange = () => apply(document.visibilityState === 'hidden');
    const onPageHide = () => apply(true);
    const onPageShow = () => apply(false);

    document.addEventListener('visibilitychange', onVisibilityChange);
    window.addEventListener('pagehide', onPageHide);
    window.addEventListener('pageshow', onPageShow);

    return () => {
      document.removeEventListener('visibilitychange', onVisibilityChange);
      window.removeEventListener('pagehide', onPageHide);
      window.removeEventListener('pageshow', onPageShow);
    };
  }, []);

  return { hidden };
}
