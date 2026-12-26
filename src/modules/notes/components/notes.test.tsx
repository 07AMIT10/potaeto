import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { Note, NoteCounts } from '@/modules/notes/lib/types';
import { NotesApi } from '@/modules/notes/lib/api';
import { useCore } from '@/components/providers/CoreProvider';
import { NoteCard } from './NoteCard';
import { NotesShell } from './NotesShell';

vi.mock('@/modules/notes/lib/api', () => ({ NotesApi: vi.fn() }));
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

describe('NoteCard watch voice note playback', () => {
  const voiceBody = [
    'Watch voice note (2 segments, 139.7s total)',
    'Session: `ws_test_1`',
    '- Part 1: /v1/wearables/audio/wclip_test_1.wav (120.0s, 16000 Hz)',
    '- Part 2: /v1/wearables/audio/wclip_test_2.wav (19.7s, 16000 Hz)',
    '',
    'Custom follow-up note.',
  ].join('\n');

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('renders Play WAV buttons, Open in Wearables link, and hides raw wav lines while keeping custom text', () => {
    const loadAudioBlob = vi.fn();
    const note = draftNote({
      source: 'audio',
      anchorType: 'audio',
      body: voiceBody,
    });

    render(
      <NoteCard
        note={note}
        loadAudioBlob={loadAudioBlob}
        onConfirm={vi.fn()}
        onArchive={vi.fn()}
        onDiscard={vi.fn()}
        onSave={vi.fn()}
      />,
    );

    expect(screen.getByText('Voice recording')).toBeInTheDocument();
    expect(screen.getByText('Part 1 · 120.0s · 16 kHz')).toBeInTheDocument();
    expect(screen.getByText('Part 2 · 19.7s · 16 kHz')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Play Part 1 of watch voice note' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Play Part 2 of watch voice note' })).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Open in Wearables' })).toHaveAttribute('href', '/wearables');
    expect(screen.getByText('Custom follow-up note.')).toBeInTheDocument();
    expect(screen.queryByText(/\/v1\/wearables\/audio\//)).not.toBeInTheDocument();
    // Lazy fetch: never fetches on initial render.
    expect(loadAudioBlob).not.toHaveBeenCalled();
  });

  it('does not render Voice recording section for plain text notes', () => {
    render(
      <NoteCard
        note={draftNote({ body: 'Just a regular text note.' })}
        onConfirm={vi.fn()}
        onArchive={vi.fn()}
        onDiscard={vi.fn()}
        onSave={vi.fn()}
      />,
    );

    expect(screen.queryByText('Voice recording')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /play/i })).not.toBeInTheDocument();
    expect(screen.getByText('Just a regular text note.')).toBeInTheDocument();
  });

  it('lazy-fetches WAV blob on click, mounts <audio controls>, and revokes object URLs on switch and unmount', async () => {
    const createObjectURL = vi
      .spyOn(URL, 'createObjectURL')
      .mockReturnValueOnce('blob:https://core.example.com/clip-1')
      .mockReturnValueOnce('blob:https://core.example.com/clip-2');
    const revokeObjectURL = vi
      .spyOn(URL, 'revokeObjectURL')
      .mockImplementation(() => {});

    const loadAudioBlob = vi
      .fn()
      .mockResolvedValueOnce(new Blob(['wav-1'], { type: 'audio/wav' }))
      .mockResolvedValueOnce(new Blob(['wav-2'], { type: 'audio/wav' }));

    const { unmount } = render(
      <NoteCard
        note={draftNote({ anchorType: 'audio', body: voiceBody })}
        loadAudioBlob={loadAudioBlob}
        onConfirm={vi.fn()}
        onArchive={vi.fn()}
        onDiscard={vi.fn()}
        onSave={vi.fn()}
      />,
    );

    expect(loadAudioBlob).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: 'Play Part 1 of watch voice note' }));

    await waitFor(() => {
      expect(loadAudioBlob).toHaveBeenCalledWith('wclip_test_1');
    });

    const audio1 = await screen.findByLabelText('Voice recording audio player');
    expect(audio1).toHaveAttribute('controls');
    expect(audio1).toHaveAttribute('autoplay');
    expect(audio1).toHaveAttribute('src', 'blob:https://core.example.com/clip-1');
    expect(createObjectURL).toHaveBeenCalledTimes(1);
    expect(revokeObjectURL).not.toHaveBeenCalled();

    // Switch to Part 2 -> previous URL must be revoked
    fireEvent.click(screen.getByRole('button', { name: 'Play Part 2 of watch voice note' }));

    await waitFor(() => {
      expect(loadAudioBlob).toHaveBeenCalledWith('wclip_test_2');
    });

    const audio2 = await screen.findByLabelText('Voice recording audio player');
    expect(audio2).toHaveAttribute('src', 'blob:https://core.example.com/clip-2');
    expect(revokeObjectURL).toHaveBeenCalledWith('blob:https://core.example.com/clip-1');

    // Unmount -> active URL must be revoked
    unmount();
    expect(revokeObjectURL).toHaveBeenCalledWith('blob:https://core.example.com/clip-2');
  });

  it('displays an inline error when audio fetch fails', async () => {
    const loadAudioBlob = vi.fn().mockRejectedValue(new Error('Audio fetch failed (403)'));

    render(
      <NoteCard
        note={draftNote({ anchorType: 'audio', body: voiceBody })}
        loadAudioBlob={loadAudioBlob}
        onConfirm={vi.fn()}
        onArchive={vi.fn()}
        onDiscard={vi.fn()}
        onSave={vi.fn()}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: 'Play Part 1 of watch voice note' }));

    expect(await screen.findByRole('alert')).toHaveTextContent('Audio fetch failed (403)');
    expect(screen.queryByLabelText('Voice recording audio player')).not.toBeInTheDocument();
  });
});
