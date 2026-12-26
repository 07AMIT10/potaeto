'use client';

import { CoreProvider } from '@/components/providers/CoreProvider';
import { PatternsPageContent } from '@/modules/patterns/components/PatternsPageContent';

export default function PatternsPage() {
  return (
    <CoreProvider>
      <PatternsPageContent />
    </CoreProvider>
  );
}
