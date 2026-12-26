import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ScanPanel } from './ScanPanel';
import type { LibraryApi } from '@/modules/library/lib/api';

const scanLibrary = vi.fn();
const api = { scanLibrary } as unknown as LibraryApi;

beforeEach(() => {
  scanLibrary.mockReset();
});

afterEach(cleanup);

describe('ScanPanel', () => {
  it('parses newline and comma separated roots', async () => {
    scanLibrary.mockResolvedValue({ id: 'imp1', kind: 'scan', status: 'queued' });
    const onQueued = vi.fn();
    render(<ScanPanel api={api} onQueued={onQueued} />);

    fireEvent.change(screen.getByLabelText('Folder paths'), {
      target: { value: '/audiobooks, /media/books\n/dropbox/audio\n' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Scan folders' }));

    await waitFor(() =>
      expect(scanLibrary).toHaveBeenCalledWith(['/audiobooks', '/media/books', '/dropbox/audio']),
    );
    expect(
      await screen.findByText('Scan queued. New books appear in your library when it finishes.'),
    ).toBeInTheDocument();
    expect(onQueued).toHaveBeenCalled();
  });

  it('requires at least one path', () => {
    render(<ScanPanel api={api} />);
    fireEvent.click(screen.getByRole('button', { name: 'Scan folders' }));
    expect(screen.getByText('Add at least one folder path.')).toBeInTheDocument();
    expect(scanLibrary).not.toHaveBeenCalled();
  });

  it('shows a server error', async () => {
    scanLibrary.mockRejectedValue(new Error('root_not_allowed'));
    render(<ScanPanel api={api} />);

    fireEvent.change(screen.getByLabelText('Folder paths'), { target: { value: '/etc' } });
    fireEvent.click(screen.getByRole('button', { name: 'Scan folders' }));

    expect(await screen.findByText('root_not_allowed')).toBeInTheDocument();
  });
});
