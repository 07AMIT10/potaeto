import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { LibriVoxSearch } from './LibriVoxSearch';
import type { LibraryApi } from '@/modules/library/lib/api';

const searchLibriVox = vi.fn();
const importLibriVox = vi.fn();
const api = { searchLibriVox, importLibriVox } as unknown as LibraryApi;

const result = {
  remoteId: 'librivox-1',
  title: 'Pride and Prejudice',
  author: 'Jane Austen',
  narrator: 'A Reader',
  language: 'en',
  chapterCount: 61,
  durationSeconds: 43200,
  catalogUrl: null,
  iaIdentifier: null,
};

beforeEach(() => {
  searchLibriVox.mockReset();
  importLibriVox.mockReset();
});

afterEach(cleanup);

describe('LibriVoxSearch', () => {
  it('searches and renders duration and chapter count', async () => {
    searchLibriVox.mockResolvedValue([result]);
    render(<LibriVoxSearch api={api} />);

    fireEvent.change(screen.getByLabelText('Search LibriVox'), {
      target: { value: 'pride' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Search' }));

    expect(await screen.findByText('Pride and Prejudice')).toBeInTheDocument();
    expect(screen.getByText(/Jane Austen · 61 chapters · 12 hr/)).toBeInTheDocument();
    expect(searchLibriVox).toHaveBeenCalledWith('pride');
  });

  it('shows an empty result message', async () => {
    searchLibriVox.mockResolvedValue([]);
    render(<LibriVoxSearch api={api} />);

    fireEvent.change(screen.getByLabelText('Search LibriVox'), { target: { value: 'zzz' } });
    fireEvent.click(screen.getByRole('button', { name: 'Search' }));

    expect(await screen.findByText(/No LibriVox recordings found for “zzz”/)).toBeInTheDocument();
  });

  it('maps upstream failures to a friendly message', async () => {
    searchLibriVox.mockRejectedValue(new Error('librivox_unavailable'));
    render(<LibriVoxSearch api={api} />);

    fireEvent.change(screen.getByLabelText('Search LibriVox'), { target: { value: 'pride' } });
    fireEvent.click(screen.getByRole('button', { name: 'Search' }));

    expect(
      await screen.findByText('LibriVox is unavailable right now. Try again in a minute.'),
    ).toBeInTheDocument();
  });

  it('queues an import and notifies the parent', async () => {
    searchLibriVox.mockResolvedValue([result]);
    importLibriVox.mockResolvedValue({ id: 'imp1', kind: 'librivox', status: 'queued' });
    const onQueued = vi.fn();
    render(<LibriVoxSearch api={api} onQueued={onQueued} />);

    fireEvent.change(screen.getByLabelText('Search LibriVox'), { target: { value: 'pride' } });
    fireEvent.click(screen.getByRole('button', { name: 'Search' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Import' }));

    await waitFor(() => expect(importLibriVox).toHaveBeenCalledWith('librivox-1'));
    expect(await screen.findByText(/Queued “Pride and Prejudice”/)).toBeInTheDocument();
    expect(onQueued).toHaveBeenCalledWith({ id: 'imp1', kind: 'librivox', status: 'queued' });
  });

  it('reports an already-running import', async () => {
    searchLibriVox.mockResolvedValue([result]);
    importLibriVox.mockRejectedValue(new Error('import_in_progress'));
    render(<LibriVoxSearch api={api} />);

    fireEvent.change(screen.getByLabelText('Search LibriVox'), { target: { value: 'pride' } });
    fireEvent.click(screen.getByRole('button', { name: 'Search' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Import' }));

    expect(await screen.findByText('That book is already being imported.')).toBeInTheDocument();
  });
});
