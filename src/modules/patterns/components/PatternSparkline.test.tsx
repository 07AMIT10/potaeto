import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import type { EpisodeInfo } from '@/lib/core/types';
import { PatternSparkline } from './PatternSparkline';

afterEach(cleanup);

const DAY = 24 * 60 * 60 * 1000;
const now = new Date('2026-12-01T12:00:00Z').getTime();

function occurrence(id: string, daysAgo: number): EpisodeInfo {
  const startMs = now - daysAgo * DAY;
  return {
    id,
    patternId: 'p1',
    scope: 'room',
    kind: 'light_step',
    startMs,
    endMs: startMs + 60 * 60 * 1000,
    score: 0.8,
    quality: 0.9,
    signals: {},
    evidence: {},
    status: 'confirmed',
    notifiedAt: null,
  };
}

describe('PatternSparkline', () => {
  it('summarises the last 14 days', () => {
    render(
      <PatternSparkline
        now={now}
        occurrences={[occurrence('a', 0), occurrence('b', 0), occurrence('c', 3)]}
      />,
    );
    expect(screen.getByRole('img', { name: /3 occurrences over the last 14 days/i })).toBeInTheDocument();
    expect(screen.getByText('3 occurrences')).toBeInTheDocument();
  });

  it('ignores occurrences outside the window', () => {
    render(<PatternSparkline now={now} occurrences={[occurrence('old', 40)]} />);
    expect(screen.getByTestId('sparkline-empty')).toHaveTextContent(/No occurrences in the last 14 days/i);
  });
});
