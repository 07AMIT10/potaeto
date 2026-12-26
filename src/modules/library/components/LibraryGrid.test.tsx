import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { LibraryGrid } from './LibraryGrid';
import type { WorkProgress, WorkSummary } from '@/modules/library/lib/types';

function work(overrides: Partial<WorkSummary> = {}): WorkSummary {
  return {
    id: 'w1',
    title: 'The Long Book',
    author: 'A Writer',
    narrator: null,
    language: 'en',
    description: null,
    source: 'librivox',
    totalSeconds: 43440,
    chapterCount: 24,
    status: 'ready',
    updatedAt: null,
    coverUrl: null,
    assetId: 'a1',
    variants: { m4b: true, hls: true },
    ...overrides,
  };
}

afterEach(cleanup);

describe('LibraryGrid', () => {
  it('shows a skeleton while loading', () => {
    render(<LibraryGrid works={[]} loading />);
    expect(screen.getByLabelText('Loading library')).toHaveAttribute('aria-busy', 'true');
  });

  it('shows an empty state with an add hint', () => {
    render(<LibraryGrid works={[]} />);
    expect(screen.getByText('Your library is empty')).toBeInTheDocument();
    expect(screen.getByText(/LibriVox recording/)).toBeInTheDocument();
  });

  it('shows a query-specific empty state', () => {
    render(<LibraryGrid works={[]} query="dune" />);
    expect(screen.getByText('No books match “dune”')).toBeInTheDocument();
  });

  it('shows an error state and retries', () => {
    const onRetry = vi.fn();
    render(<LibraryGrid works={[]} error="core unreachable" onRetry={onRetry} />);
    expect(screen.getByRole('alert')).toHaveTextContent('core unreachable');
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    expect(onRetry).toHaveBeenCalledTimes(1);
  });

  it('renders cards with source, variant badges, and saved progress', () => {
    const progress: WorkProgress = {
      workId: 'w1',
      chapterId: null,
      assetId: 'a1',
      positionSeconds: 1800,
      durationSeconds: 43440,
      finished: false,
      updatedAt: '2026-11-21T00:00:00Z',
    };
    render(<LibraryGrid works={[work()]} progressByWork={{ w1: progress }} />);

    expect(screen.getByText('The Long Book')).toBeInTheDocument();
    expect(screen.getByText('LibriVox')).toBeInTheDocument();
    expect(screen.getByText('HLS')).toBeInTheDocument();
    expect(screen.getByText('M4B')).toBeInTheDocument();
    expect(screen.getByText('12 hr 4 min')).toBeInTheDocument();
    expect(screen.getByText(/4% · .* left/)).toBeInTheDocument();
    expect(screen.getByRole('link')).toHaveAttribute('href', '/library/work?id=w1');
  });

  it('renders one card per work', () => {
    render(<LibraryGrid works={[work(), work({ id: 'w2', title: 'Second' })]} />);
    expect(screen.getByText('Second')).toBeInTheDocument();
    expect(screen.getAllByRole('link')).toHaveLength(2);
  });
});
