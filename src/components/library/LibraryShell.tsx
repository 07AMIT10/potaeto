'use client';

import type { ReactNode } from 'react';
import { useCore } from '@/components/providers/CoreProvider';
import { PlayerProvider } from './PlayerProvider';

/**
 * Library-wide player shell.
 *
 * Mounted once by `src/app/library/layout.tsx` so navigating between the
 * library, a book, and the add screen never tears down the audio engine or the
 * mini player. The native Android service keeps playing independently; this
 * shell only keeps the React store and UI attached.
 */
export function LibraryShell({ children }: { children: ReactNode }) {
  const { client } = useCore();
  return <PlayerProvider progressClient={client}>{children}</PlayerProvider>;
}
