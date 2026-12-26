import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { JournalApi } from '@/modules/journal/lib/api';
import type { JournalEntryDetail } from '@/modules/journal/lib/types';
import type { JournalVault } from '@/modules/journal/lib/vault';
import { EntryDetail } from './EntryDetail';

function detail(overrides: Partial<JournalEntryDetail> = {}): JournalEntryDetail {
  return {
    entryId: 'e1',
    id: 'e1',
    sessionId: 'sess-1',
    deviceId: 'laptop',
    capturedAt: '2026-01-02T21:00:00.000Z',
    state: 'server_verified',
    transcriptStatus: 'done',
    summaryStatus: 'done',
    backupVerifiedAt: null,
    offloadedAt: null,
    durationSec: 75,
    segmentCount: 3,
    crisisFlag: false,
    segments: [
      { seq: 0, durationSec: 30 },
      { seq: 1, durationSec: 30 },
      { seq: 2, durationSec: 15 },
    ],
    transcriptText: 'hello world later',
    transcriptWords: [
      { start: 5, end: 6, text: 'hello' },
      { start: 45, end: 46, text: 'world' },
      { start: 70, end: 71, text: 'later' },
    ],
    summary: null,
    ...overrides,
  };
}

function fakeApi(overrides: Record<string, unknown> = {}) {
  const api = {
    getSessionDetail: vi.fn(async () => detail()),
    mediaUrl: (entryId: string, seq: number, token?: string) =>
      `https://core.example/v1/journal/sessions/${entryId}/media/${seq}` +
      (token ? `?t=${token}` : ''),
    getMediaTicket: vi.fn(async (entryId: string) => ({
      entryId,
      token: 'ticket-1',
      url: `/v1/journal/sessions/${entryId}/media/0?t=ticket-1`,
      expiresAt: 9999999999,
    })),
    deleteSession: vi.fn(async () => undefined),
    ...overrides,
  };
  return api as unknown as JournalApi & typeof api;
}

function fakeVault() {
  return {
    getSession: vi.fn(async () => null),
    deleteSession: vi.fn(async () => undefined),
    getSegmentBlob: vi.fn(async () => null),
  } as unknown as JournalVault & {
    deleteSession: ReturnType<typeof vi.fn>;
  };
}

describe('EntryDetail segment playback', () => {
  beforeEach(() => localStorage.clear());
  afterEach(() => cleanup());

  it('ended on seq0 advances to seq1 media', async () => {
    render(<EntryDetail entryId="e1" vault={fakeVault()} api={fakeApi()} />);
    const video = (await screen.findByTestId('entry-video')) as HTMLVideoElement;
    expect(video.getAttribute('src')).toContain('/media/0');

    fireEvent.ended(video);

    await waitFor(() =>
      expect(video.getAttribute('src')).toContain('/media/1'),
    );
  });

  it('transcript word at 45s loads seq1 at offset 15', async () => {
    render(<EntryDetail entryId="e1" vault={fakeVault()} api={fakeApi()} />);
    const video = (await screen.findByTestId('entry-video')) as HTMLVideoElement;

    fireEvent.click(screen.getByRole('button', { name: /world/ }));

    await waitFor(() =>
      expect(video.getAttribute('src')).toContain('/media/1'),
    );
    fireEvent.loadedMetadata(video);
    expect(video.currentTime).toBe(15);
  });

  it('ended on the last segment stops (no advance)', async () => {
    render(<EntryDetail entryId="e1" vault={fakeVault()} api={fakeApi()} />);
    const video = (await screen.findByTestId('entry-video')) as HTMLVideoElement;

    fireEvent.click(screen.getByRole('button', { name: /later/ }));
    await waitFor(() =>
      expect(video.getAttribute('src')).toContain('/media/2'),
    );

    fireEvent.ended(video);
    expect(video.getAttribute('src')).toContain('/media/2');
  });

  it('prefers server crisis resources text over the client fallback', async () => {
    const api = fakeApi({
      getSessionDetail: vi.fn(async () =>
        detail({ crisisFlag: true, crisisResources: 'SERVER PROVIDED RESOURCES TEXT' }),
      ),
    });
    render(<EntryDetail entryId="e1" vault={fakeVault()} api={api} />);

    expect(await screen.findByText('SERVER PROVIDED RESOURCES TEXT')).toBeInTheDocument();
    expect(screen.queryByText(/988/)).not.toBeInTheDocument();
  });

  it('fetches a media ticket before setting the video src', async () => {
    const api = fakeApi();
    render(<EntryDetail entryId="e1" vault={fakeVault()} api={api} />);

    const video = await screen.findByTestId('entry-video');
    await waitFor(() =>
      expect(video.getAttribute('src')).toContain('?t=ticket-1'),
    );
    expect(api.getMediaTicket).toHaveBeenCalledWith('e1');
    expect(video.getAttribute('src')).toContain('/media/0');
  });

  it('seq advance reuses the entry ticket without re-minting', async () => {
    const api = fakeApi();
    render(<EntryDetail entryId="e1" vault={fakeVault()} api={api} />);
    const video = (await screen.findByTestId('entry-video')) as HTMLVideoElement;
    await waitFor(() =>
      expect(video.getAttribute('src')).toContain('?t=ticket-1'),
    );

    fireEvent.ended(video);

    await waitFor(() =>
      expect(video.getAttribute('src')).toContain('/media/1?t=ticket-1'),
    );
    expect(api.getMediaTicket).toHaveBeenCalledTimes(1);
  });

  it('ticket mint failure shows the placeholder instead of a broken player', async () => {
    const api = fakeApi({
      getMediaTicket: vi.fn(async () => {
        throw new Error('ticket endpoint down');
      }),
    });
    render(<EntryDetail entryId="e1" vault={fakeVault()} api={api} />);

    expect(
      await screen.findByText(/No playable media|Could not load playable media/),
    ).toBeInTheDocument();
    expect(screen.queryByTestId('entry-video')).not.toBeInTheDocument();
  });

  it('server delete failure keeps the entry, queues a pending delete, and does not claim success', async () => {
    const onDeleted = vi.fn();
    const api = fakeApi({
      deleteSession: vi.fn(async () => {
        throw new Error('offline');
      }),
    });
    const vault = fakeVault();
    render(
      <EntryDetail entryId="e1" vault={vault} api={api} onDeleted={onDeleted} />,
    );
    expect(await screen.findByTestId('entry-video')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /delete entry/i }));
    fireEvent.click(screen.getByRole('button', { name: /delete permanently/i }));

    expect(
      await screen.findByText(/Delete pending — will retry when reconnected/),
    ).toBeInTheDocument();
    // Entry still shown; no success claim; local copy untouched until the
    // server delete succeeds.
    expect(screen.getByTestId('entry-video')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /hello/ })).toBeInTheDocument();
    expect(screen.queryByText(/Entry deleted on this device/)).not.toBeInTheDocument();
    expect(vault.deleteSession).not.toHaveBeenCalled();
    expect(onDeleted).not.toHaveBeenCalled();
    expect(
      JSON.parse(localStorage.getItem('potaeto_journal_pending_deletes') ?? '[]'),
    ).toEqual(['e1']);

    // A later drain (next load / successful sync) retries and clears it.
    const { drainPendingDeletes } = await import('@/modules/journal/lib/pendingDeletes');
    const retryApi = { deleteSession: vi.fn(async () => undefined) };
    await drainPendingDeletes(retryApi);
    expect(retryApi.deleteSession).toHaveBeenCalledWith('e1');
    expect(localStorage.getItem('potaeto_journal_pending_deletes')).toBe('[]');
  });

  it('server delete success deletes the local copy and shows the deleted state', async () => {
    const onDeleted = vi.fn();
    const vault = fakeVault();
    render(
      <EntryDetail entryId="e1" vault={vault} api={fakeApi()} onDeleted={onDeleted} />,
    );
    expect(await screen.findByTestId('entry-video')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /delete entry/i }));
    fireEvent.click(screen.getByRole('button', { name: /delete permanently/i }));

    expect(
      await screen.findByText(/Entry deleted on this device/),
    ).toBeInTheDocument();
    await waitFor(() => expect(vault.deleteSession).toHaveBeenCalledWith('e1'));
    expect(onDeleted).toHaveBeenCalledWith('e1');
    expect(localStorage.getItem('potaeto_journal_pending_deletes')).not.toContain('e1');
  });

  it('falls back to client crisis copy when the server sends none', async () => {
    const api = fakeApi({
      getSessionDetail: vi.fn(async () => detail({ crisisFlag: true })),
    });
    render(<EntryDetail entryId="e1" vault={fakeVault()} api={api} />);

    expect(await screen.findByText(/988/)).toBeInTheDocument();
  });
});
