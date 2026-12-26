import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ImportPanel } from './ImportPanel';
import type { LibraryApi } from '@/modules/library/lib/api';
import type { ImportJob } from '@/modules/library/lib/types';

function job(overrides: Partial<ImportJob> = {}): ImportJob {
  return {
    id: 'imp1',
    kind: 'librivox',
    status: 'running',
    stage: 'download',
    progress: 0.5,
    remoteId: 'librivox-1',
    workId: null,
    error: null,
    attempts: 1,
    counts: {},
    createdAt: '2026-11-21T00:00:00Z',
    updatedAt: '2026-11-21T00:05:00Z',
    ...overrides,
  };
}

const listImports = vi.fn();
const api = { listImports } as unknown as LibraryApi;

beforeEach(() => {
  listImports.mockReset();
});

afterEach(cleanup);

describe('ImportPanel', () => {
  it('shows an empty state', async () => {
    listImports.mockResolvedValue([]);
    render(<ImportPanel api={api} />);
    expect(await screen.findByText(/No imports yet/)).toBeInTheDocument();
  });

  it('shows an error state and retries', async () => {
    listImports.mockRejectedValueOnce(new Error('core offline'));
    listImports.mockResolvedValueOnce([]);
    render(<ImportPanel api={api} />);

    expect(await screen.findByText(/Could not load imports: core offline/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));

    expect(await screen.findByText(/No imports yet/)).toBeInTheDocument();
    expect(listImports).toHaveBeenCalledTimes(2);
  });

  it('renders running, completed, and failed jobs', async () => {
    listImports.mockResolvedValue([
      job(),
      job({
        id: 'imp2',
        kind: 'upload',
        status: 'completed',
        stage: 'done',
        progress: 1,
        remoteId: null,
        counts: { imported: 1, skipped: 2 },
        error: null,
      }),
      job({
        id: 'imp3',
        kind: 'scan',
        status: 'failed',
        progress: null,
        remoteId: null,
        error: 'unreadable_root',
        attempts: 2,
      }),
    ]);
    render(<ImportPanel api={api} />);

    expect(await screen.findByText('LibriVox')).toBeInTheDocument();
    expect(screen.getByText('running')).toBeInTheDocument();
    expect(screen.getByText('completed')).toBeInTheDocument();
    expect(screen.getByText('Upload')).toBeInTheDocument();
    expect(screen.getByText('Folder scan')).toBeInTheDocument();
    expect(screen.getByText('failed')).toBeInTheDocument();
    expect(screen.getByText('1 imported · 2 skipped')).toBeInTheDocument();
    expect(screen.getByText('unreadable_root')).toBeInTheDocument();
    expect(screen.getByText('attempt 2')).toBeInTheDocument();
    expect(screen.getByText(/Updates automatically/)).toBeInTheDocument();
  });

  it('reloads when refreshKey changes', async () => {
    listImports.mockResolvedValue([]);
    const { rerender } = render(<ImportPanel api={api} refreshKey={0} />);
    await waitFor(() => expect(listImports).toHaveBeenCalledTimes(1));
    rerender(<ImportPanel api={api} refreshKey={1} />);
    await waitFor(() => expect(listImports).toHaveBeenCalledTimes(2));
  });
});
