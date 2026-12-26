import type { Metadata } from 'next';
import type { ReactNode } from 'react';

export const metadata: Metadata = {
  title: 'Papers — Potaeto',
  description: 'Turn research papers into adaptive interactive explainers backed by your knowledge context.',
};

export default function PapersLayout({ children }: { children: ReactNode }) {
  return children;
}
