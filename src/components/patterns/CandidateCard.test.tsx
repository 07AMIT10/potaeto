import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { PatternCandidate } from '@/lib/core/types';
import { CandidateCard } from './CandidateCard';

afterEach(cleanup);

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

  it('shows an existing name instead of "Unnamed pattern"', () => {
    render(
      <CandidateCard
        pattern={{ ...candidate, name: 'evening lights' }}
        onName={vi.fn()}
        onIgnore={vi.fn()}
      />,
    );
    expect(screen.getByText(/evening lights/)).toBeInTheDocument();
    expect(screen.queryByText(/^Unnamed pattern/)).not.toBeInTheDocument();
  });

  it('clears the typed name only after a successful save', async () => {
    const onName = vi.fn().mockResolvedValue(undefined);
    render(<CandidateCard pattern={candidate} onName={onName} onIgnore={vi.fn()} />);
    const input = screen.getByLabelText(/name this pattern/i);
    fireEvent.change(input, { target: { value: 'evening lights' } });
    fireEvent.click(screen.getByRole('button', { name: /save/i }));
    await waitFor(() => expect(input).toHaveValue(''));
  });

  it('keeps the typed name when the save fails', async () => {
    const onName = vi.fn().mockRejectedValue(new Error('offline'));
    render(<CandidateCard pattern={candidate} onName={onName} onIgnore={vi.fn()} />);
    const input = screen.getByLabelText(/name this pattern/i);
    fireEvent.change(input, { target: { value: 'evening lights' } });
    fireEvent.click(screen.getByRole('button', { name: /save/i }));
    await waitFor(() => expect(onName).toHaveBeenCalled());
    expect(input).toHaveValue('evening lights');
  });
});
