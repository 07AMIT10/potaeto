import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { useState } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { EpisodeInfo, PatternDetail as PatternDetailData } from '@/lib/core/types';
import { PatternDetail } from './PatternDetail';

afterEach(cleanup);

const now = Date.now();
const episode: EpisodeInfo = {
  id: 'e1',
  patternId: 'p1',
  scope: 'room',
  kind: 'light_step',
  startMs: now - 60 * 60 * 1000,
  endMs: now - 30 * 60 * 1000,
  score: 0.8,
  quality: 0.9,
  signals: { light: 'rise' },
  evidence: {},
  status: 'new',
  notifiedAt: null,
};

const detail: PatternDetailData = {
  pattern: {
    id: 'p1',
    name: 'evening lights',
    scope: 'room',
    kind: 'light_step',
    status: 'named',
    confidence: 0.82,
    occurrenceCount: 11,
    firstSeenMs: now - 14 * 24 * 60 * 60 * 1000,
    lastSeenMs: now - 60 * 60 * 1000,
    nextExpectedMs: now + 60 * 60 * 1000,
    summary: 'Light rises around 19:40 on 11 of 14 days',
    signature: { version: 1, variants: [{ time: '19:40' }, { time: '19:55' }] },
    schedule: { timezone: 'UTC' },
    createdBy: 'detector',
    notes: null,
    updatedAt: null,
  },
  occurrences: [episode],
  whatElseChanged: [{ metric: 'temperature', delta: 1.5, window: '1h' }],
};

function renderDetail(overrides: Partial<PatternDetailData> = {}) {
  const callbacks = {
    onClose: vi.fn(),
    onRename: vi.fn(),
    onPause: vi.fn(),
    onDelete: vi.fn(),
    onFeedback: vi.fn(),
    onName: vi.fn(),
  };
  render(<PatternDetail detail={{ ...detail, ...overrides }} now={now} {...callbacks} />);
  return callbacks;
}

describe('PatternDetail', () => {
  it('shows the sparkline, signature summary, correlated changes, and history', () => {
    renderDetail();
    expect(screen.getByRole('dialog', { name: 'Pattern details' })).toBeInTheDocument();
    expect(screen.getByText('evening lights')).toBeInTheDocument();
    expect(screen.getByTestId('pattern-sparkline')).toBeInTheDocument();
    expect(screen.getByText('variants')).toBeInTheDocument();
    expect(screen.getByText('2 variants')).toBeInTheDocument();
    expect(screen.getByText('temperature')).toBeInTheDocument();
    expect(screen.getByText('+1.5')).toBeInTheDocument();
    expect(screen.getByText('Occurrence history')).toBeInTheDocument();
    expect(screen.getByTestId('episode-e1')).toBeInTheDocument();
  });

  it('records feedback from the occurrence history', () => {
    const callbacks = renderDetail();
    fireEvent.click(screen.getByRole('button', { name: 'Confirm' }));
    expect(callbacks.onFeedback).toHaveBeenCalledWith('e1', 'confirmed');
  });

  it('explains when nothing else changed', () => {
    renderDetail({ whatElseChanged: [] });
    expect(screen.getByText(/Nothing else moved in the same window/i)).toBeInTheDocument();
  });

  it('renames, pauses, deletes, and closes', () => {
    const callbacks = renderDetail();
    fireEvent.click(screen.getByRole('button', { name: 'Rename' }));
    fireEvent.change(screen.getByLabelText(/new name/i), { target: { value: 'porch lights' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    expect(callbacks.onRename).toHaveBeenCalledWith('p1', 'porch lights');

    fireEvent.click(screen.getByRole('button', { name: 'Pause' }));
    expect(callbacks.onPause).toHaveBeenCalledWith('p1', true);

    fireEvent.click(screen.getByRole('button', { name: 'Delete' }));
    fireEvent.click(screen.getByRole('button', { name: /yes, delete/i }));
    expect(callbacks.onDelete).toHaveBeenCalledWith('p1');

    fireEvent.click(screen.getByRole('button', { name: /close pattern details/i }));
    expect(callbacks.onClose).toHaveBeenCalled();
  });

  it('offers Restore for an ignored pattern', () => {
    const callbacks = {
      onClose: vi.fn(),
      onRename: vi.fn(),
      onPause: vi.fn(),
      onDelete: vi.fn(),
    };
    render(
      <PatternDetail
        detail={{ ...detail, pattern: { ...detail.pattern, status: 'ignored' } }}
        now={now}
        {...callbacks}
      />,
    );
    fireEvent.click(screen.getByRole('button', { name: 'Restore' }));
    expect(callbacks.onPause).toHaveBeenCalledWith('p1', false);
  });

  it('takes focus, closes on Escape, and returns focus to the opener', () => {
    function DrawerHarness() {
      const [open, setOpen] = useState(false);
      return (
        <div>
          <button type="button" onClick={() => setOpen(true)}>
            Open drawer
          </button>
          {open && (
            <PatternDetail
              detail={detail}
              now={now}
              onClose={() => setOpen(false)}
              onRename={vi.fn()}
              onPause={vi.fn()}
              onDelete={vi.fn()}
            />
          )}
        </div>
      );
    }

    render(<DrawerHarness />);
    const opener = screen.getByRole('button', { name: 'Open drawer' });
    opener.focus();
    fireEvent.click(opener);

    const dialog = screen.getByRole('dialog', { name: 'Pattern details' });
    expect(dialog).toHaveFocus();

    fireEvent.keyDown(dialog, { key: 'Escape' });
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(opener).toHaveFocus();
  });
});
