import { fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import type { PatternCandidate } from '@/lib/core/types';
import { CandidateCard } from './CandidateCard';

const candidate: PatternCandidate = {
  id: 'p1', name: null, scope: 'room', kind: 'light_step', status: 'candidate',
  confidence: 0.7, occurrenceCount: 6,
  firstSeenMs: 1_800_000_000_000, lastSeenMs: 1_800_000_000_000,
  nextExpectedMs: null,
  summary: 'Light rises around 19:40 on 11 of 14 days, stays on ~90 min',
  signature: { version: 1, variants: [] },
  schedule: { timezone: 'UTC' },
  createdBy: 'system', notes: null, updatedAt: null, strength: 'strong',
};

describe('CandidateCard', () => {
  it('shows the evidence and saves a name', () => {
    const onName = vi.fn();
    render(<CandidateCard pattern={candidate} onName={onName} onIgnore={vi.fn()} />);
    expect(screen.getByText(/19:40/)).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText(/name this pattern/i), { target: { value: 'evening lights' } });
    fireEvent.click(screen.getByRole('button', { name: /save/i }));
    expect(onName).toHaveBeenCalledWith('p1', 'evening lights');
  });
});
