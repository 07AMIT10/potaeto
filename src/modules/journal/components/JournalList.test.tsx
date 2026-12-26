import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { JournalSessionRecord, JournalServerSession } from '@/modules/journal/lib/types';
import {
  JournalList,
  OnThisDaySection,
  mergeJournalEntries,
  nagLevel,
  onlyOnDeviceStats,
  type JournalListEntry,
} from './JournalList';

function entry(overrides: Partial<JournalListEntry>): JournalListEntry {
  return {
    id: 'e1',
    entryId: 'e1',
    capturedAt: '2026-01-02T21:00:00.000Z',
    tzOffsetMin: 0,
    deviceId: 'laptop',
    modality: 'video',
    durationSec: 600,
    summaryText: 'A walk and a call.',
    thumbnailUrl: null,
    syncState: 'on_device',
    transcriptStatus: 'pending',
    crisisFlag: false,
    localBytes: 10 * 1024 * 1024,
    hasLocalCopy: true,
    promptText: 'What happened today?',
    energy1To10: null,
    mood1To5: null,
    ...overrides,
    deletedAt: overrides.deletedAt ?? null,
  };
}

describe('JournalList', () => {
  afterEach(() => cleanup());

  it('groups entries by calendar day and keeps same-day device sessions separate', () => {
    render(
      <JournalList
        entries={[
          entry({ id: 'phone-1', entryId: 'phone-1', deviceId: 'phone', capturedAt: '2026-01-02T08:00:00.000Z' }),
          entry({ id: 'laptop-1', entryId: 'laptop-1', deviceId: 'laptop', capturedAt: '2026-01-02T21:00:00.000Z' }),
          entry({ id: 'prev', entryId: 'prev', capturedAt: '2026-01-01T21:00:00.000Z' }),
        ]}
      />,
    );

    expect(screen.getAllByRole('link')).toHaveLength(3);
    expect(screen.getByRole('heading', { name: /2026-01-02/ })).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: /2026-01-01/ })).toBeInTheDocument();
    // Same-day phone and laptop sessions are separate rows, never merged.
    expect(screen.getAllByText('A walk and a call.')).toHaveLength(3);
  });

  it('uses the exact §6.4 badge vocabulary with Server-verified as the only green state', () => {
    render(
      <JournalList
        entries={[
          entry({ id: 'ondev', entryId: 'ondev', syncState: 'on_device' }),
          entry({ id: 'verified', entryId: 'verified', syncState: 'server_verified' }),
          entry({ id: 'offloaded', entryId: 'offloaded', syncState: 'offloaded' }),
        ]}
      />,
    );

    expect(screen.getByText('On-device')).toBeInTheDocument();
    const verified = screen.getByText('Server-verified');
    expect(verified.className).toMatch(/emerald|green/);
    const offloaded = screen.getByText('Offloaded');
    expect(offloaded.className).not.toMatch(/emerald|green/);
    const onDevice = screen.getByText('On-device');
    expect(onDevice.className).not.toMatch(/emerald|green/);
  });

  it('keeps transcript state as a separate dot, never conflated with video state', () => {
    render(
      <JournalList
        entries={[
          entry({ id: 't1', entryId: 't1', syncState: 'server_verified', transcriptStatus: 'pending' }),
        ]}
      />,
    );

    expect(screen.getByText('Server-verified')).toBeInTheDocument();
    expect(screen.getByText(/transcript pending/i)).toBeInTheDocument();
  });

  it('shows no only-on-device banner at or below the silent thresholds', () => {
    render(
      <JournalList
        entries={[
          entry({ id: 'd1', entryId: 'd1', capturedAt: '2026-01-01T21:00:00.000Z', localBytes: 5 * 1024 * 1024 }),
          entry({ id: 'd2', entryId: 'd2', capturedAt: '2026-01-02T21:00:00.000Z', localBytes: 5 * 1024 * 1024 }),
        ]}
      />,
    );

    expect(screen.queryByText(/only on this device/i)).not.toBeInTheDocument();
  });

  it('shows the gentle banner past 3 days / 500 MB and persistent past 7 days / 1 GB', () => {
    const gentle = [
      entry({ id: 'g1', entryId: 'g1', capturedAt: '2026-01-01T21:00:00.000Z' }),
      entry({ id: 'g2', entryId: 'g2', capturedAt: '2026-01-02T21:00:00.000Z' }),
      entry({ id: 'g3', entryId: 'g3', capturedAt: '2026-01-03T21:00:00.000Z' }),
      entry({ id: 'g4', entryId: 'g4', capturedAt: '2026-01-04T21:00:00.000Z' }),
    ];
    const { rerender } = render(<JournalList entries={gentle} />);
    expect(screen.getByText(/4 days.*only on this device/i)).toBeInTheDocument();
    expect(screen.getByText(/4 days.*only on this device/i).className).not.toMatch(/red/);

    rerender(
      <JournalList
        entries={[entry({ localBytes: 1_100 * 1024 * 1024 })]}
      />,
    );
    const persistent = screen.getByText(/only on this device/i);
    expect(persistent).toBeInTheDocument();
    expect(persistent.className).toMatch(/amber|red|orange/);
  });

  it('nagLevel encodes silent ≤2d, gentle >3d or >500 MB, persistent >7d or >1 GB', () => {
    const MB = 1024 * 1024;
    expect(nagLevel(2, 100 * MB)).toBe('silent');
    expect(nagLevel(3, 100 * MB)).toBe('silent');
    expect(nagLevel(4, 0)).toBe('gentle');
    expect(nagLevel(1, 600 * MB)).toBe('gentle');
    expect(nagLevel(8, 0)).toBe('persistent');
    expect(nagLevel(1, 1_100 * MB)).toBe('persistent');
  });

  it('mergeJournalEntries upgrades local state from server rows and keeps server-only entries', () => {
    const local: JournalSessionRecord[] = [
      {
        id: 'sess-1',
        deviceId: 'laptop',
        capturedAt: '2026-01-02T21:00:00.000Z',
        tzOffsetMin: 0,
        modality: 'video',
        promptText: 'What happened today?',
        energy1To10: 5,
        mood1To5: 3,
        durationSec: 60,
        segments: [
          { seq: 0, segmentId: 'laptop:sess-1:0', startedWallIso: '2026-01-02T21:00:00.000Z', mime: 'video/webm', bytes: 1000, durationSec: 60 },
        ],
        syncedSeqs: [],
        clearedSeqs: [],
        syncState: 'on_device',
        transcriptStatus: 'pending',
        entryId: 'sess-1',
        backupVerifiedAt: null,
        offloadedAt: null,
      },
    ];
    const server: JournalServerSession[] = [
      {
        entryId: 'sess-1',
        id: 'sess-1',
        sessionId: 'sess-1',
        deviceId: 'laptop',
        capturedAt: '2026-01-02T21:00:00.000Z',
        state: 'server_verified',
        transcriptStatus: 'done',
        summaryStatus: 'done',
        backupVerifiedAt: null,
        offloadedAt: null,
        durationSec: 60,
        segmentCount: 1,
      },
      {
        entryId: 'phone-only',
        id: 'phone-only',
        sessionId: 'phone-only',
        deviceId: 'phone',
        capturedAt: '2026-01-01T21:00:00.000Z',
        state: 'receiving',
        transcriptStatus: 'pending',
        summaryStatus: 'pending',
        backupVerifiedAt: null,
        offloadedAt: '2026-01-03T00:00:00.000Z',
        durationSec: 30,
        segmentCount: 1,
      },
    ];

    const merged = mergeJournalEntries(local, server);
    expect(merged).toHaveLength(2);
    expect(merged.find((e) => e.id === 'sess-1')).toMatchObject({
      syncState: 'server_verified',
      transcriptStatus: 'done',
      hasLocalCopy: true,
      localBytes: 1000,
    });
    expect(merged.find((e) => e.id === 'phone-only')).toMatchObject({
      syncState: 'offloaded',
      hasLocalCopy: false,
    });

    const stats = onlyOnDeviceStats(merged);
    expect(stats.days).toBe(0);
    expect(stats.level).toBe('silent');
  });
});

function serverEntry(overrides: Partial<JournalServerSession> = {}): JournalServerSession {
  return {
    entryId: 'old-1',
    id: 'old-1',
    sessionId: 'old-1',
    deviceId: 'laptop',
    capturedAt: '2025-06-15T08:00:00.000Z',
    state: 'server_verified',
    transcriptStatus: 'done',
    summaryStatus: 'done',
    backupVerifiedAt: null,
    offloadedAt: null,
    durationSec: 600,
    segmentCount: 2,
    summaryText: 'A harbour walk, a year ago.',
    ...overrides,
  };
}

describe('OnThisDaySection', () => {
  afterEach(() => cleanup());

  it('renders nothing when there are no on-this-day entries', () => {
    render(<OnThisDaySection entries={[]} />);
    expect(screen.queryByText(/on this day/i)).not.toBeInTheDocument();
  });

  it('renders date, summary line, and a media-endpoint thumbnail per entry', () => {
    const { container } = render(
      <OnThisDaySection
        entries={[serverEntry()]}
        mediaUrlFor={(entryId, seq) => `https://core.example/v1/journal/sessions/${entryId}/media/${seq}`}
      />,
    );

    expect(screen.getByRole('heading', { name: /on this day/i })).toBeInTheDocument();
    expect(screen.getByText('A harbour walk, a year ago.')).toBeInTheDocument();
    expect(screen.getByText(/2025/)).toBeInTheDocument();
    const link = screen.getByRole('link', { name: /harbour walk/i });
    expect(link).toHaveAttribute('href', '/journal/view?entry=old-1');
    const video = container.querySelector('video');
    expect(video?.getAttribute('src')).toBe(
      'https://core.example/v1/journal/sessions/old-1/media/0',
    );
  });

  it('prefers a server thumbnail URL over the media endpoint when present', () => {
    const { container } = render(
      <OnThisDaySection
        entries={[serverEntry({ thumbnailUrl: 'https://core.example/thumbs/old-1.jpg' })]}
        mediaUrlFor={(entryId, seq) => `https://core.example/media/${entryId}/${seq}`}
      />,
    );
    // Decorative (alt="") like the list thumbnails, so query the element.
    const img = container.querySelector('img');
    expect(img).toHaveAttribute('src', 'https://core.example/thumbs/old-1.jpg');
    expect(container.querySelector('video')).toBeNull();
  });
});

describe('JournalList thumbnail tickets', () => {
  afterEach(() => cleanup());

  const thumbEntry = () =>
    entry({
      id: 'e1',
      entryId: 'e1',
      thumbnailUrl: 'https://core.example/v1/journal/sessions/e1/thumbnail',
    });

  const thumbnailUrlFor = (entryId: string, token?: string) =>
    `https://core.example/v1/journal/sessions/${entryId}/thumbnail${token ? `?t=${token}` : ''}`;

  it('mints one entry ticket and points the img at the ticketed thumbnail', async () => {
    const mint = vi.fn(async (entryId: string) => `tok-${entryId}`);
    const { container } = render(
      <JournalList
        entries={[thumbEntry()]}
        mintThumbnailTicket={mint}
        thumbnailUrlFor={thumbnailUrlFor}
      />,
    );

    await waitFor(() =>
      expect(container.querySelector('img')?.getAttribute('src')).toContain('?t=tok-e1'),
    );
    expect(mint).toHaveBeenCalledTimes(1);
    expect(mint).toHaveBeenCalledWith('e1');
    expect(screen.getByText('A walk and a call.')).toBeInTheDocument();
  });

  it('falls back to the placeholder when minting fails, without breaking the list', async () => {
    const mint = vi.fn(async () => {
      throw new Error('ticket endpoint down');
    });
    const { container } = render(
      <JournalList
        entries={[thumbEntry()]}
        mintThumbnailTicket={mint}
        thumbnailUrlFor={thumbnailUrlFor}
      />,
    );

    await waitFor(() => expect(mint).toHaveBeenCalledWith('e1'));
    await waitFor(() => expect(container.querySelector('img')).toBeNull());
    expect(screen.getByText('🎥')).toBeInTheDocument();
    expect(screen.getByText('A walk and a call.')).toBeInTheDocument();
  });

  it('uses the plain thumbnail URL when no mint seam is wired (laptop cookie flow)', () => {
    const { container } = render(<JournalList entries={[thumbEntry()]} />);
    expect(container.querySelector('img')).toHaveAttribute(
      'src',
      'https://core.example/v1/journal/sessions/e1/thumbnail',
    );
  });

  it('OnThisDaySection also uses a ticketed thumbnail when wired', async () => {
    const mint = vi.fn(async () => 'tok-old-1');
    const { container } = render(
      <OnThisDaySection
        entries={[
          serverEntry({
            thumbnailUrl: 'https://core.example/v1/journal/sessions/old-1/thumbnail',
          }),
        ]}
        mintThumbnailTicket={mint}
        thumbnailUrlFor={thumbnailUrlFor}
      />,
    );

    await waitFor(() =>
      expect(container.querySelector('img')?.getAttribute('src')).toContain('?t=tok-old-1'),
    );
    expect(mint).toHaveBeenCalledWith('old-1');
  });
});

describe('JournalList export action', () => {
  afterEach(() => cleanup());

  it('offers Export only for entries with a local vault copy, and calls back with the entry', () => {
    const onExportEntry = vi.fn();
    render(
      <JournalList
        entries={[
          entry({ id: 'local-1', entryId: 'local-1' }),
          entry({ id: 'server-1', entryId: 'server-1', hasLocalCopy: false }),
        ]}
        onExportEntry={onExportEntry}
      />,
    );

    const buttons = screen.getAllByRole('button', { name: /export/i });
    expect(buttons).toHaveLength(1);
    fireEvent.click(buttons[0]);
    expect(onExportEntry).toHaveBeenCalledTimes(1);
    expect(onExportEntry.mock.calls[0][0]).toMatchObject({ id: 'local-1' });
  });

  it('disables the button and says Exporting while an export runs', () => {
    render(
      <JournalList
        entries={[entry({ id: 'local-1', entryId: 'local-1' })]}
        onExportEntry={vi.fn()}
        exportingEntryId="local-1"
      />,
    );
    const button = screen.getByRole('button', { name: /exporting/i });
    expect(button).toBeDisabled();
  });
});
