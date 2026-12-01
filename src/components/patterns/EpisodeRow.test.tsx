import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { EpisodeInfo } from '@/lib/core/types';
import { EpisodeRow } from './EpisodeRow';

afterEach(cleanup);

const start = new Date('2026-11-30T19:40:00Z').getTime();

const episode: EpisodeInfo = {
  id: 'e1',
  patternId: 'p1',
  scope: 'room',
  kind: 'light_step',
  startMs: start,
  endMs: start + 90 * 60 * 1000,
  score: 0.8,
  quality: 0.9,
  signals: { light: 'rise', motion: true, ignored_object: { deeply: 'nested' } },
  evidence: { frames: 42 },
  status: 'new',
  notifiedAt: null,
};

describe('EpisodeRow', () => {
  it('shows the occurrence and records feedback', () => {
    const onFeedback = vi.fn();
    render(<EpisodeRow episode={episode} onFeedback={onFeedback} patternName="evening lights" />);
    expect(screen.getByText('1h 30m')).toBeInTheDocument();
    expect(screen.getByText(/light: rise/)).toBeInTheDocument();
    expect(screen.getByText(/evening lights/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Confirm' }));
    expect(onFeedback).toHaveBeenCalledWith('e1', 'confirmed');

    fireEvent.click(screen.getByRole('button', { name: 'Reject' }));
    expect(onFeedback).toHaveBeenCalledWith('e1', 'rejected');
  });

  it('stops asking once the occurrence was answered', () => {
    render(<EpisodeRow episode={{ ...episode, status: 'confirmed' }} onFeedback={vi.fn()} />);
    expect(screen.queryByText('Was this right?')).not.toBeInTheDocument();
    expect(screen.getByText('confirmed')).toBeInTheDocument();
  });

  it('offers to name an unnamed but linked pattern', () => {
    const onName = vi.fn();
    render(<EpisodeRow episode={episode} patternName={null} onName={onName} />);
    fireEvent.click(screen.getByRole('button', { name: 'Name this' }));
    expect(onName).toHaveBeenCalledWith(episode);
  });

  it('labels the action "Name candidate" for a linked candidate', () => {
    const onName = vi.fn();
    render(
      <EpisodeRow
        episode={episode}
        patternName={null}
        patternIsCandidate
        onName={onName}
      />,
    );
    fireEvent.click(screen.getByRole('button', { name: 'Name candidate' }));
    expect(onName).toHaveBeenCalledWith(episode);
  });

  it('does not offer feedback or naming for an unclustered occurrence', () => {
    const onName = vi.fn();
    render(
      <EpisodeRow episode={{ ...episode, patternId: null }} onFeedback={vi.fn()} onName={onName} />,
    );
    expect(screen.queryByText('Was this right?')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Name this' })).not.toBeInTheDocument();
  });
});
