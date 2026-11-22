import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { Note, NoteCounts } from '@/lib/notes/types';
import { NotesApi } from '@/lib/notes/api';
import { useCore } from '@/components/providers/CoreProvider';
import { NotesShell } from './NotesShell';

vi.mock('@/lib/notes/api', () => ({ NotesApi: vi.fn() }));
vi.mock('@/components/providers/CoreProvider', () => ({ useCore: vi.fn() }));

const counts = (overrides: Partial<NoteCounts> = {}): NoteCounts => ({
  draft: 0,
  confirmed: 0,
  archived: 0,
  ...overrides,
});

const draftNote = (overrides: Partial<Note> = {}): Note => ({
  id: 'note_1',
  userId: 'u1',
  title: 'Idea',
  quote: 'the exact words',
  body: '',
  source: 'voice',
  status: 'draft',
  anchorType: 'none',
  anchorId: null,
  anchorLabel: null,
  tags: [],
  capturedAt: '2026-11-23T10:00:00+00:00',
  confirmedAt: null,
  createdAt: '2026-11-23T10:00:00+00:00',
  updatedAt: '2026-11-23T10:00:00+00:00',
  ...overrides,
});

const api = {
  list: vi.fn(),
  counts: vi.fn(),
  get: vi.fn(),
  create: vi.fn(),
  update: vi.fn(),
  confirm: vi.fn(),
  archive: vi.fn(),
  remove: vi.fn(),
};

beforeEach(() => {
  Object.values(api).forEach((mock) => mock.mockReset());
  api.counts.mockResolvedValue(counts());
  api.create.mockResolvedValue(draftNote());
  api.update.mockResolvedValue(draftNote());
  api.confirm.mockResolvedValue(draftNote({ status: 'confirmed', confirmedAt: '2026-11-23T11:00:00+00:00' }));
  api.archive.mockResolvedValue(draftNote({ status: 'archived' }));
  api.remove.mockResolvedValue(undefined);

  // Vitest 5 requires a constructible mock for a class; a regular function
  // returning the shared api object behaves like `new NotesApi(client)`.
  vi.mocked(NotesApi).mockImplementation(function () {
    return api as unknown as NotesApi;
  });
  vi.mocked(useCore).mockReturnValue({
    client: {},
  } as unknown as ReturnType<typeof useCore>);
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe('NotesShell', () => {
  it('renders drafts with the quote, status, source, and counts', async () => {
    api.list.mockResolvedValue({ notes: [draftNote()], counts: counts({ draft: 1 }) });

    render(<NotesShell />);

    expect(await screen.findByText('the exact words')).toBeInTheDocument();
    expect(screen.getByText('Idea')).toBeInTheDocument();
    expect(screen.getByText('Draft')).toBeInTheDocument();
    expect(screen.getByText('voice')).toBeInTheDocument();
    const draftsTab = screen.getByRole('tab', { name: /drafts/i });
    expect(within(draftsTab).getByText('1')).toBeInTheDocument();
    expect(api.list).toHaveBeenCalledWith(
      expect.objectContaining({ status: 'draft', limit: 100 }),
    );
  });

  it('confirms a draft through the API and reloads the inbox', async () => {
    const confirmed = draftNote({
      status: 'confirmed',
      confirmedAt: '2026-11-23T11:00:00+00:00',
    });
    api.list
      .mockResolvedValueOnce({ notes: [draftNote()], counts: counts({ draft: 1 }) })
      .mockResolvedValue({ notes: [], counts: counts({ confirmed: 1 }) });

    render(<NotesShell />);

    fireEvent.click(
      await screen.findByRole('button', { name: /confirm note note_1/i }),
    );

    await waitFor(() => {
      expect(api.confirm).toHaveBeenCalledWith('note_1', undefined);
    });
    expect(await screen.findByText('No notes yet')).toBeInTheDocument();
    expect(api.list).toHaveBeenCalledTimes(2);

    const confirmedTab = screen.getByRole('tab', { name: /confirmed/i });
    await waitFor(() => {
      expect(within(confirmedTab).getByText('1')).toBeInTheDocument();
    });
    expect(confirmed.status).toBe('confirmed');
  });

  it('discards a draft through the API', async () => {
    api.list.mockResolvedValue({ notes: [draftNote()], counts: counts({ draft: 1 }) });

    render(<NotesShell />);

    fireEvent.click(
      await screen.findByRole('button', { name: /discard note note_1/i }),
    );

    await waitFor(() => {
      expect(api.remove).toHaveBeenCalledWith('note_1');
    });
  });

  it('debounces search and sends the query to the API', async () => {
    api.list.mockResolvedValue({ notes: [], counts: counts() });

    render(<NotesShell />);
    await screen.findByText('No notes yet');

    fireEvent.change(screen.getByLabelText('Search notes'), {
      target: { value: 'oat milk' },
    });

    await waitFor(
      () => {
        expect(api.list).toHaveBeenCalledWith(
          expect.objectContaining({ q: 'oat milk' }),
        );
      },
      { timeout: 2_000 },
    );
  });

  it('shows the empty state when there are no notes', async () => {
    api.list.mockResolvedValue({ notes: [], counts: counts() });

    render(<NotesShell />);

    expect(await screen.findByText('No notes yet')).toBeInTheDocument();
    expect(
      screen.getByText(/say “note that…”/i),
    ).toBeInTheDocument();
  });

  it('filters by source and switches tabs', async () => {
    api.list.mockResolvedValue({ notes: [], counts: counts() });

    render(<NotesShell />);
    await screen.findByText('No notes yet');

    fireEvent.change(screen.getByLabelText('Filter by source'), {
      target: { value: 'voice' },
    });
    await waitFor(() => {
      expect(api.list).toHaveBeenCalledWith(
        expect.objectContaining({ source: 'voice' }),
      );
    });

    fireEvent.click(screen.getByRole('tab', { name: /confirmed/i }));
    await waitFor(() => {
      expect(api.list).toHaveBeenCalledWith(
        expect.objectContaining({ status: 'confirmed' }),
      );
    });
  });
});
