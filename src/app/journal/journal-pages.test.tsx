import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { RecorderFactory, RecorderLike } from '@/modules/journal/lib/capture';
import type {
  CreateJournalSessionMeta,
  JournalSessionPatch,
  JournalSessionRecord,
  SealedSegment,
} from '@/modules/journal/lib/types';
import type { JournalVault } from '@/modules/journal/lib/vault';
import { readPendingBubbleQueue } from '@/modules/journal/lib/liveBubble';
import { RecordScreen } from '@/modules/journal/components/RecordScreen';

const mocks = vi.hoisted(() => ({
  listSessions: vi.fn(),
  searchSessions: vi.fn(),
  onThisDay: vi.fn(),
  exportSessionForDevice: vi.fn(),
  getSessionDetail: vi.fn(),
  getSettings: vi.fn(),
  updateSettings: vi.fn(),
  rotateReminderToken: vi.fn(),
  deleteSessionApi: vi.fn(),
  createSessionApi: vi.fn(),
  headSegmentApi: vi.fn(),
  putSegmentApi: vi.fn(),
  completeSessionApi: vi.fn(),
  postLiveBubblesApi: vi.fn(),
  vaultListSessions: vi.fn(),
  vaultGetSession: vi.fn(),
  vaultDeleteSession: vi.fn(),
  vaultGetSegmentBlob: vi.fn(),
  vaultMarkSynced: vi.fn(),
  vaultListTombstones: vi.fn(),
  vaultClearBackedUp: vi.fn(),
  importedDetail: null as unknown,
  entryQuery: '',
}));

vi.mock('next/navigation', () => ({
  useSearchParams: () => new URLSearchParams(mocks.entryQuery),
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), back: vi.fn(), refresh: vi.fn() }),
  usePathname: () => '/journal/view',
}));

vi.mock('@/modules/journal/lib/api', () => ({
  JournalApi: class MockJournalApi {
    listSessions = mocks.listSessions;
    searchSessions = mocks.searchSessions;
    onThisDay = mocks.onThisDay;
    getSessionDetail = mocks.getSessionDetail;
    getSettings = mocks.getSettings;
    updateSettings = mocks.updateSettings;
    rotateReminderToken = mocks.rotateReminderToken;
    deleteSession = mocks.deleteSessionApi;
    createSession = mocks.createSessionApi;
    headSegment = mocks.headSegmentApi;
    putSegment = mocks.putSegmentApi;
    completeSession = mocks.completeSessionApi;
    postLiveBubbles = mocks.postLiveBubblesApi;
    getSession = mocks.getSessionDetail;
    mediaUrl = (entryId: string, seq: number) => `https://core.example/v1/journal/sessions/${entryId}/media/${seq}`;
    reminderIcsUrl = (token: string) => `https://core.example/v1/journal/reminder.ics?token=${token}`;
  },
}));

vi.mock('@/modules/journal/lib/export', () => ({
  exportSessionForDevice: mocks.exportSessionForDevice,
}));

vi.mock('@/modules/journal/lib/vault-facade', () => ({
  selectJournalVault: () => ({
    listSessions: mocks.vaultListSessions,
    getSession: mocks.vaultGetSession,
    deleteSession: mocks.vaultDeleteSession,
    getSegmentBlob: mocks.vaultGetSegmentBlob,
    markSynced: mocks.vaultMarkSynced,
    listTombstones: mocks.vaultListTombstones,
    clearBackedUp: mocks.vaultClearBackedUp,
    totalBytes: vi.fn(async () => 2048),
  }),
  getOrCreateJournalDeviceId: () => 'dev-test',
  readLiveHelperEnabled: () => localStorage.getItem('journal_live_helper') === 'true',
  writeLiveHelperEnabled: (enabled: boolean) => {
    localStorage.setItem('journal_live_helper', enabled ? 'true' : 'false');
  },
}));

function localRecord(overrides: Partial<JournalSessionRecord> = {}): JournalSessionRecord {
  return {
    id: 'e1',
    deviceId: 'laptop',
    capturedAt: '2026-01-02T21:00:00.000Z',
    tzOffsetMin: 0,
    modality: 'video',
    promptText: 'What happened today?',
    energy1To10: 6,
    mood1To5: 3,
    durationSec: 42,
    segments: [
      { seq: 0, segmentId: 'laptop:e1:0', startedWallIso: '2026-01-02T21:00:00.000Z', mime: 'video/webm', bytes: 2048, durationSec: 42 },
    ],
    syncedSeqs: [0],
    clearedSeqs: [],
    syncState: 'server_verified',
    transcriptStatus: 'done',
    entryId: 'e1',
    backupVerifiedAt: null,
    offloadedAt: null,
    ...overrides,
  };
}

function serverRow() {
  return {
    entryId: 'e1',
    id: 'e1',
    sessionId: 'e1',
    deviceId: 'laptop',
    capturedAt: '2026-01-02T21:00:00.000Z',
    state: 'server_verified',
    transcriptStatus: 'done' as const,
    summaryStatus: 'done' as const,
    backupVerifiedAt: null,
    offloadedAt: null,
    durationSec: 42,
    segmentCount: 1,
  };
}

class FakeRecorder implements RecorderLike {
  state = 'inactive';
  ondataavailable: ((event: { data: Blob }) => void) | null = null;
  onstop: (() => void) | null = null;
  start(): void {
    this.state = 'recording';
  }
  pause(): void {
    this.state = 'paused';
  }
  resume(): void {
    this.state = 'recording';
  }
  requestData(): void {
    this.ondataavailable?.({ data: new Blob(['chunk'], { type: 'video/webm' }) });
  }
  stop(): void {
    this.ondataavailable?.({ data: new Blob(['final'], { type: 'video/webm' }) });
    this.state = 'inactive';
    this.onstop?.();
  }
}

function fakeRecorderFactory(): RecorderFactory {
  return () => new FakeRecorder();
}

function fakeStream(): MediaStream {
  return {
    getTracks: () => [{ stop: vi.fn() }],
    getVideoTracks: () => [],
    getAudioTracks: () => [],
  } as unknown as MediaStream;
}

/** In-memory vault shared by RecordScreen (prop) and the list page (mocked facade). */
class SharedVault implements JournalVault {
  readonly sessions = new Map<string, JournalSessionRecord>();
  readonly blobs = new Map<string, Blob>();

  async createSession(meta: CreateJournalSessionMeta): Promise<JournalSessionRecord> {
    const record: JournalSessionRecord = {
      id: meta.id,
      deviceId: meta.deviceId,
      capturedAt: meta.capturedAt,
      tzOffsetMin: meta.tzOffsetMin ?? 0,
      modality: meta.modality ?? 'video',
      promptText: meta.promptText ?? null,
      energy1To10: null,
      mood1To5: null,
      durationSec: 0,
      segments: [],
      syncedSeqs: [],
      clearedSeqs: [],
      syncState: meta.syncState ?? 'recording',
      transcriptStatus: 'pending',
      entryId: meta.id,
      backupVerifiedAt: null,
      offloadedAt: null,
    };
    this.sessions.set(record.id, record);
    return record;
  }

  async updateSession(
    id: string,
    patch: JournalSessionPatch,
  ): Promise<JournalSessionRecord | null> {
    const record = this.sessions.get(id);
    if (!record) return null;
    if (patch.promptText !== undefined) record.promptText = patch.promptText;
    if (patch.energy1To10 !== undefined) record.energy1To10 = patch.energy1To10;
    if (patch.mood1To5 !== undefined) record.mood1To5 = patch.mood1To5;
    if (patch.syncState !== undefined) record.syncState = patch.syncState;
    if (patch.durationSec !== undefined) record.durationSec = patch.durationSec;
    return record;
  }

  async putSegment(
    sessionId: string,
    seg: SealedSegment,
  ): Promise<JournalSessionRecord['segments'][number]> {
    const record = this.sessions.get(sessionId);
    if (!record) throw new Error(`unknown session ${sessionId}`);
    this.blobs.set(`${sessionId}:${seg.meta.seq}`, seg.blob);
    record.segments = [
      ...record.segments.filter((s) => s.seq !== seg.meta.seq),
      seg.meta,
    ].sort((a, b) => a.seq - b.seq);
    record.durationSec = record.segments.reduce(
      (sum, s) => sum + (s.durationSec ?? 0),
      0,
    );
    if (record.syncState === 'recording') record.syncState = 'on_device';
    return seg.meta;
  }

  async listSessions(): Promise<JournalSessionRecord[]> {
    return [...this.sessions.values()];
  }
  async getSession(id: string): Promise<JournalSessionRecord | null> {
    return this.sessions.get(id) ?? null;
  }
  async getSegmentBlob(sessionId: string, seq: number): Promise<Blob | null> {
    return this.blobs.get(`${sessionId}:${seq}`) ?? null;
  }
  async markSynced(sessionId: string, seqs: number[]): Promise<void> {
    const record = this.sessions.get(sessionId);
    if (!record) return;
    record.syncedSeqs = [...new Set([...record.syncedSeqs, ...seqs])].sort((a, b) => a - b);
    if (
      record.segments.length > 0 &&
      record.segments.every((s) => record.syncedSeqs.includes(s.seq))
    ) {
      record.syncState = 'server_verified';
    }
  }
  async clearBackedUp(sessionId: string, seqs: number[]): Promise<void> {
    const record = this.sessions.get(sessionId);
    if (record) record.clearedSeqs = [...new Set([...record.clearedSeqs, ...seqs])];
  }
  async deleteSession(id: string): Promise<void> {
    this.sessions.delete(id);
    for (const key of [...this.blobs.keys()]) {
      if (key.startsWith(`${id}:`)) this.blobs.delete(key);
    }
  }
  async listTombstones(): Promise<string[]> {
    return [];
  }
  async totalBytes(): Promise<number> {
    return [...this.blobs.values()].reduce((sum, b) => sum + b.size, 0);
  }
}

afterEach(() => cleanup());

beforeEach(() => {
  localStorage.clear();
  mocks.entryQuery = '';
  vi.clearAllMocks();
  mocks.vaultListSessions.mockResolvedValue([localRecord()]);
  mocks.vaultGetSession.mockResolvedValue(localRecord());
  mocks.vaultDeleteSession.mockResolvedValue(undefined);
  mocks.listSessions.mockResolvedValue([serverRow()]);
  mocks.searchSessions.mockResolvedValue([serverRow()]);
  mocks.onThisDay.mockResolvedValue([]);
  mocks.exportSessionForDevice.mockResolvedValue({
    kind: 'browser',
    fileNames: ['seg-000.webm', 'e1-manifest.json'],
    segmentCount: 1,
    missingSeqs: [],
  });
  mocks.getSettings.mockResolvedValue({ reminderTime: '21:30', timezone: 'UTC' });
  mocks.updateSettings.mockImplementation(async (patch: { reminderTime: string; timezone: string }) => patch);
  mocks.rotateReminderToken.mockResolvedValue('token-shown-once');
  mocks.deleteSessionApi.mockResolvedValue(undefined);
  mocks.createSessionApi.mockResolvedValue({});
  mocks.headSegmentApi.mockResolvedValue({ storedBytes: 0, sha256: null });
  mocks.putSegmentApi.mockImplementation(
    async (
      _entryId: string,
      seq: number,
      blob: Blob,
      opts: { segmentId: string; sha256: string },
    ) => ({
      segmentId: opts.segmentId,
      seq,
      sha256: opts.sha256,
      storedBytes: blob.size,
      duplicate: false,
    }),
  );
  mocks.completeSessionApi.mockResolvedValue({ state: 'server_verified', missingSeqs: [] });
  mocks.postLiveBubblesApi.mockResolvedValue(undefined);
  mocks.vaultGetSegmentBlob.mockResolvedValue(new Blob(['segment-bytes']));
  mocks.vaultMarkSynced.mockResolvedValue(undefined);
  mocks.vaultListTombstones.mockResolvedValue([]);
  mocks.vaultClearBackedUp.mockResolvedValue(undefined);
});

describe('journal list page', () => {
  it('loads entries from vault + server and wires search to the API', async () => {
    const { default: JournalPage } = await import('./page');
    render(<JournalPage />);

    expect(await screen.findByText('What happened today?')).toBeInTheDocument();

    const search = screen.getByPlaceholderText(/search/i);
    fireEvent.change(search, { target: { value: 'walk' } });
    fireEvent.click(screen.getByRole('button', { name: /^search$/i }));

    await waitFor(() => expect(mocks.searchSessions).toHaveBeenCalledWith('walk'));
  });

  it('shows an on-this-day section fetched with the local full date', async () => {
    mocks.onThisDay.mockResolvedValue([
      {
        ...serverRow(),
        entryId: 'old-1',
        id: 'old-1',
        sessionId: 'old-1',
        capturedAt: '2025-06-15T08:00:00.000Z',
        summaryText: 'A harbour walk, a year ago.',
      },
    ]);
    const { default: JournalPage } = await import('./page');
    render(<JournalPage />);

    expect(await screen.findByRole('heading', { name: /on this day/i })).toBeInTheDocument();
    expect(screen.getByText('A harbour walk, a year ago.')).toBeInTheDocument();
    expect(mocks.onThisDay).toHaveBeenCalledWith(
      expect.stringMatching(/^\d{4}-\d{2}-\d{2}$/),
    );
  });

  it('surfaces the native export path with copy instructions after an Android export', async () => {
    mocks.exportSessionForDevice.mockResolvedValue({
      kind: 'native',
      path: '/data/exports/e1',
    });
    const { default: JournalPage } = await import('./page');
    render(<JournalPage />);

    const exportButton = await screen.findByRole('button', { name: /export/i });
    fireEvent.click(exportButton);

    expect(await screen.findByText(/\/data\/exports\/e1/)).toBeInTheDocument();
    expect(screen.getByText(/copy/i)).toBeInTheDocument();
    expect(mocks.exportSessionForDevice).toHaveBeenCalled();
  });

  it('settings distinguish live listening from nightly summary and persist the live toggle off by default', async () => {
    const { default: JournalPage } = await import('./page');
    render(<JournalPage />);

    const liveToggle = await screen.findByRole('switch', { name: /live listening while recording/i });
    expect(liveToggle).not.toBeChecked();
    expect(localStorage.getItem('journal_live_helper')).not.toBe('true');

    expect(screen.getByRole('switch', { name: /nightly summary/i })).toBeInTheDocument();
    expect(screen.getByText(/turning live listening off does not stop summaries/i)).toBeInTheDocument();
    expect(screen.getByText(/configured provider/i)).toBeInTheDocument();

    fireEvent.click(liveToggle);
    expect(localStorage.getItem('journal_live_helper')).toBe('true');

    fireEvent.click(screen.getByRole('button', { name: /rotate calendar token/i }));
    expect(await screen.findByText('token-shown-once')).toBeInTheDocument();
  });
});

describe('journal list pending-delete drain', () => {
  it('drains queued deletes on load, clears the queue, and removes the local copy', async () => {
    localStorage.setItem('potaeto_journal_pending_deletes', JSON.stringify(['e1']));
    const { default: JournalPage } = await import('./page');
    render(<JournalPage />);

    await waitFor(() => expect(mocks.deleteSessionApi).toHaveBeenCalledWith('e1'));
    await waitFor(() =>
      expect(mocks.vaultDeleteSession).toHaveBeenCalledWith('e1'),
    );
    await waitFor(() =>
      expect(localStorage.getItem('potaeto_journal_pending_deletes')).toBe('[]'),
    );
  });
});

describe('journal entry detail page', () => {
  it('crisis entry shows resources block, seeks on transcript click, and delete copy mentions backup/YouTube window', async () => {
    mocks.getSessionDetail.mockResolvedValue({
      ...serverRow(),
      crisisFlag: true,
      promptText: 'What happened today?',
      energy1To10: 6,
      mood1To5: 3,
      summaryText: 'A quiet day.',
      summary: {
        text: 'A quiet day.',
        facts: ['Went for a walk'],
        people: [],
        openLoops: [],
        verbatimQuote: null,
        moodLanguage: null,
      },
      transcriptText: 'hello world today',
      transcriptWords: [
        { start: 1.5, end: 2, text: 'hello' },
        { start: 3, end: 3.5, text: 'world' },
      ],
    });
    mocks.entryQuery = 'entry=e1';
    const { default: EntryPage } = await import('./view/page');
    render(<EntryPage />);

    expect(await screen.findByText(/support resources/i)).toBeInTheDocument();
    expect(screen.getByText(/energy 6\/10/i)).toBeInTheDocument();

    const video = screen.getByTestId('entry-video') as HTMLVideoElement;
    fireEvent.click(screen.getByRole('button', { name: /hello/ }));
    expect(video.currentTime).toBe(1.5);

    fireEvent.click(screen.getByRole('button', { name: /delete entry/i }));
    expect(screen.getByText(/also removed from backup and youTube within 7 days/i)).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /delete permanently/i }));
    await waitFor(() => expect(mocks.vaultDeleteSession).toHaveBeenCalledWith('e1'));
    expect(mocks.deleteSessionApi).toHaveBeenCalledWith('e1');
    expect(await screen.findByText(/deletion pending backup purge/i)).toBeInTheDocument();
  });

  it('normal entry does not show the crisis resources block', async () => {
    mocks.getSessionDetail.mockResolvedValue({
      ...serverRow(),
      crisisFlag: false,
      promptText: 'What happened today?',
      energy1To10: 6,
      mood1To5: 3,
      summaryText: 'A quiet day.',
      summary: {
        text: null,
        facts: ['Went for a walk'],
        people: [],
        openLoops: [],
        verbatimQuote: 'the exact words I said',
        moodLanguage: null,
      },
      transcriptText: 'hello world',
      transcriptWords: [{ start: 0, end: 1, text: 'hello' }],
    });
    mocks.entryQuery = 'entry=e2';
    const { default: EntryPage } = await import('./view/page');
    render(<EntryPage />);

    expect(await screen.findByRole('button', { name: /hello/ })).toBeInTheDocument();
    expect(screen.getByText(/the exact words I said/)).toBeInTheDocument();
    expect(screen.queryByText(/support resources/i)).not.toBeInTheDocument();
  });

  it('missing entry param shows the empty state instead of loading a detail', async () => {
    mocks.entryQuery = '';
    const { default: EntryPage } = await import('./view/page');
    render(<EntryPage />);

    expect(await screen.findByText(/no entry selected/i)).toBeInTheDocument();
    expect(screen.getByRole('link', { name: /back to journal/i })).toHaveAttribute('href', '/journal');
    expect(mocks.getSessionDetail).not.toHaveBeenCalled();
    expect(mocks.vaultGetSession).not.toHaveBeenCalled();
  });

  it('empty entry param shows the empty state', async () => {
    mocks.entryQuery = 'entry=';
    const { default: EntryPage } = await import('./view/page');
    render(<EntryPage />);

    expect(await screen.findByText(/no entry selected/i)).toBeInTheDocument();
    expect(mocks.getSessionDetail).not.toHaveBeenCalled();
  });
});

describe('journal list pending-bubble drain after stop without Save', () => {
  it('stop without Save → remount list → sync completes entry → bubbles POST after complete', async () => {
    localStorage.removeItem('journal_live_bubbles_pending');
    const events: string[] = [];
    const shared = new SharedVault();

    // List page vault facade delegates to the same vault RecordScreen used.
    mocks.vaultListSessions.mockImplementation(() => shared.listSessions());
    mocks.vaultGetSession.mockImplementation((id: string) => shared.getSession(id));
    mocks.vaultDeleteSession.mockImplementation((id: string) => shared.deleteSession(id));
    mocks.vaultGetSegmentBlob.mockImplementation((id: string, seq: number) =>
      shared.getSegmentBlob(id, seq),
    );
    mocks.vaultMarkSynced.mockImplementation((id: string, seqs: number[]) =>
      shared.markSynced(id, seqs),
    );
    mocks.vaultClearBackedUp.mockImplementation((id: string, seqs: number[]) =>
      shared.clearBackedUp(id, seqs),
    );

    mocks.createSessionApi.mockImplementation(async () => {
      events.push('createSession');
      return {};
    });
    mocks.putSegmentApi.mockImplementation(
      async (_entryId: string, seq: number, blob: Blob, opts: { segmentId: string; sha256: string }) => {
        events.push('putSegment');
        return {
          segmentId: opts.segmentId,
          seq,
          sha256: opts.sha256,
          storedBytes: blob.size,
          duplicate: false,
        };
      },
    );
    mocks.completeSessionApi.mockImplementation(async () => {
      events.push('completeSession');
      return { state: 'server_verified', missingSeqs: [] };
    });
    mocks.postLiveBubblesApi.mockImplementation(async () => {
      events.push('postLiveBubbles');
    });
    mocks.listSessions.mockImplementation(async () =>
      events.includes('completeSession')
        ? [
            {
              ...serverRow(),
              entryId: 'sess-stop-page',
              id: 'sess-stop-page',
              sessionId: 'sess-stop-page',
            },
          ]
        : [],
    );

    const captured: { opts: { onChunk: (wav: Blob) => void } | null } = { opts: null };
    const recordPost = vi.fn(async () => {
      events.push('recordPostLiveBubbles');
    });
    let nowMs = Date.now();
    render(
      <RecordScreen
        vault={shared}
        getUserMedia={vi.fn(async () => fakeStream())}
        recorderFactory={fakeRecorderFactory()}
        now={() => nowMs}
        deviceId="dev-test"
        sessionId="sess-stop-page"
        liveHelperEnabled
        attachLiveTap={vi.fn((_stream: MediaStream, opts: { onChunk: (wav: Blob) => void }) => {
          captured.opts = opts;
          return { detach: vi.fn() };
        }) as never}
        transcribeChunk={vi.fn(async () =>
          Array.from({ length: 30 }, (_, i) => `w${i}`).join(' '),
        )}
        askServer={vi.fn(async () => ({
          action: 'bubble' as const,
          category: 'why',
          text: 'What changed this week?',
        })) as never}
        syncSession={vi.fn(async () => undefined)}
        postLiveBubbles={recordPost}
      />,
    );

    fireEvent.click(await screen.findByRole('button', { name: /^record$/i }));
    await screen.findByRole('button', { name: /stop/i });
    nowMs += 80_000;
    captured.opts?.onChunk(new Blob(['x'], { type: 'audio/wav' }));
    await screen.findByText('What changed this week?');
    fireEvent.click(screen.getByRole('button', { name: /^pin$/i }));

    // Stop, see the Done sheet, and navigate away WITHOUT tapping Save entry.
    fireEvent.click(await screen.findByRole('button', { name: /stop/i }));
    expect(await screen.findByRole('button', { name: /save entry/i })).toBeInTheDocument();
    expect(readPendingBubbleQueue()['sess-stop-page']).toEqual([
      expect.objectContaining({ text: 'What changed this week?', pinned: true }),
    ]);
    expect(events).toEqual([]);
    expect(recordPost).not.toHaveBeenCalled();
    cleanup();

    // Remount the list: background syncAll creates/completes the entry,
    // then the queued bubbles drain — after complete, never before.
    const { default: JournalPage } = await import('./page');
    render(<JournalPage />);

    await waitFor(() => expect(mocks.postLiveBubblesApi).toHaveBeenCalled());
    expect(events.indexOf('completeSession')).toBeGreaterThanOrEqual(0);
    expect(events.indexOf('completeSession')).toBeLessThan(events.indexOf('postLiveBubbles'));
    expect(mocks.postLiveBubblesApi).toHaveBeenCalledWith('sess-stop-page', [
      expect.objectContaining({ text: 'What changed this week?', pinned: true }),
    ]);
    await waitFor(() =>
      expect(readPendingBubbleQueue()['sess-stop-page']).toBeUndefined(),
    );
  });
});
