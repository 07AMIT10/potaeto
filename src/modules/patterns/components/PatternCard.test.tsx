import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { PatternInfo } from '@/lib/core/types';
import { PatternCard } from './PatternCard';

afterEach(cleanup);

const pattern: PatternInfo = {
  id: 'p1',
  name: 'evening lights',
  scope: 'room',
  kind: 'light_step',
  status: 'named',
  confidence: 0.82,
  occurrenceCount: 11,
  firstSeenMs: 1_700_000_000_000,
  lastSeenMs: Date.now() - 2 * 60 * 60 * 1000,
  nextExpectedMs: Date.now() + 60 * 60 * 1000,
  summary: 'Light rises around 19:40 on 11 of 14 days',
  signature: { version: 1 },
  schedule: { timezone: 'UTC' },
  createdBy: 'detector',
  notes: null,
  updatedAt: null,
};

const other: PatternInfo = {
  ...pattern,
  id: 'p2',
  name: 'morning coffee',
  summary: 'Kettle runs around 07:10',
};

function renderCard(overrides: Partial<PatternInfo> = {}) {
  const callbacks = {
    onRename: vi.fn(),
    onPause: vi.fn(),
    onMerge: vi.fn(),
    onDelete: vi.fn(),
    onOpen: vi.fn(),
  };
  render(
    <PatternCard
      pattern={{ ...pattern, ...overrides }}
      mergeOptions={[pattern, other]}
      {...callbacks}
    />,
  );
  return callbacks;
}

describe('PatternCard', () => {
  it('shows the pattern facts', () => {
    renderCard();
    expect(screen.getByRole('button', { name: 'evening lights' })).toBeInTheDocument();
    expect(screen.getByText('room')).toBeInTheDocument();
    expect(screen.getByText('82%')).toBeInTheDocument();
    expect(screen.getByText('2h ago')).toBeInTheDocument();
    expect(screen.getByText('11')).toBeInTheDocument();
  });

  it('renames a pattern', () => {
    const callbacks = renderCard();
    fireEvent.click(screen.getByRole('button', { name: 'Rename' }));
    fireEvent.change(screen.getByLabelText(/new name/i), { target: { value: 'porch lights' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    expect(callbacks.onRename).toHaveBeenCalledWith('p1', 'porch lights');
  });

  it('pauses and resumes a pattern', () => {
    const callbacks = renderCard();
    fireEvent.click(screen.getByRole('button', { name: 'Pause' }));
    expect(callbacks.onPause).toHaveBeenCalledWith('p1', true);
    cleanup();
    renderCard({ status: 'paused' });
    expect(screen.getByRole('button', { name: 'Resume' })).toBeInTheDocument();
  });

  it('restores an ignored pattern', () => {
    const callbacks = renderCard({ status: 'ignored' });
    fireEvent.click(screen.getByRole('button', { name: 'Restore' }));
    expect(callbacks.onPause).toHaveBeenCalledWith('p1', false);
  });

  it('merges another pattern into this one', () => {
    const callbacks = renderCard();
    fireEvent.click(screen.getByRole('button', { name: 'Merge' }));
    fireEvent.change(screen.getByLabelText(/merge with another pattern/i), {
      target: { value: 'p2' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Merge patterns' }));
    expect(callbacks.onMerge).toHaveBeenCalledWith('p1', 'p2');
  });

  it('deletes only after a confirmation', () => {
    const callbacks = renderCard();
    fireEvent.click(screen.getByRole('button', { name: 'Delete' }));
    expect(callbacks.onDelete).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: /yes, delete/i }));
    expect(callbacks.onDelete).toHaveBeenCalledWith('p1');
  });

  it('opens the detail view', () => {
    const callbacks = renderCard();
    fireEvent.click(screen.getByRole('button', { name: 'Open details' }));
    expect(callbacks.onOpen).toHaveBeenCalledWith('p1');
  });
});
