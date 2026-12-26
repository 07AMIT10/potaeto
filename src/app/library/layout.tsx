'use client';

import type { ReactNode } from 'react';
import { CoreProvider } from '@/components/providers/CoreProvider';
import { LibraryShell } from '@/modules/library/components/LibraryShell';

/**
 * Persistent providers for every `/library` route.
 *
 * Keeping the player above the route boundary is what makes the mini player
 * survive navigation and lets the native Media3 service keep its UI attached.
 */
export default function LibraryLayout({ children }: { children: ReactNode }) {
  return (
    <CoreProvider>
      <LibraryShell>{children}</LibraryShell>
    </CoreProvider>
  );
}
