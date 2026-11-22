import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import { RelatedNotes } from './RelatedNotes';
import type { Note } from '@/lib/notes/types';

afterEach(cleanup);

const note: Note = {
  id: 'note_1',
  userId: 'u1',
  title: 'Reason for the goal',
  quote: 'Discipline is choosing between what you want now and what you want most.',
  body: '',
  source: 'voice',
  status: 'confirmed',
  anchorType: 'goal',
  anchorId: 'goal_1',
  anchorLabel: 'Polestar / Run a half marathon',
  tags: [],
  capturedAt: '2026-11-23T00:00:00Z',
  confirmedAt: '2026-11-23T00:01:00Z',
  createdAt: '2026-11-23T00:00:00Z',
  updatedAt: '2026-11-23T00:01:00Z',
};

describe('RelatedNotes', () => {
  it('renders the quote, title, and lifecycle state', () => {
    render(<RelatedNotes notes={[note]} />);
    expect(screen.getByText('Related notes')).toBeInTheDocument();
    expect(screen.getByText(note.title)).toBeInTheDocument();
    expect(screen.getByText(note.quote)).toBeInTheDocument();
    expect(screen.getByText('confirmed')).toBeInTheDocument();
  });

  it('renders nothing when there are no notes', () => {
    const { container } = render(<RelatedNotes notes={[]} />);
    expect(container).toBeEmptyDOMElement();
  });
});
