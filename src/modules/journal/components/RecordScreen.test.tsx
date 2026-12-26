import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { RecorderFactory, RecorderLike } from '@/modules/journal/lib/capture';
import type {
  CreateJournalSessionMeta,
  JournalSessionPatch,
  JournalSessionRecord,
  SealedSegment,
} from '@/modules/journal/lib/types';
import type { JournalVault } from '@/modules/journal/lib/vault';
import {
  drainPendingLiveBubbles,
  flushPendingLiveBubbles,
  readPendingBubbleQueue,
} from '@/modules/journal/lib/liveBubble';
import { RecordScreen } from './RecordScreen';

const TAIL_30 = Array.from({ length: 30 }, (_, i) => `w${i}`).join(' ');

function tapCapture() {
  const captured: { opts: { onChunk: (wav: Blob) => void } | null } = { opts: null };
  const attachLiveTap = vi.fn(
    (_stream: MediaStream, opts: { onChunk: (wav: Blob) => void }) => {
      captured.opts = opts;
      return { detach: vi.fn() };
    },
  );
  return { captured, attachLiveTap };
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

function fakeFactory(): RecorderFactory {
  return () => new FakeRecorder();
}

class InMemoryVault implements JournalVault {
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

  async putSegment(sessionId: string, seg: SealedSegment): Promise<JournalSessionRecord['segments'][number]> {
    const record = this.sessions.get(sessionId);
    if (!record) throw new Error(`unknown session ${sessionId}`);
    this.blobs.set(`${sessionId}:${seg.meta.seq}`, seg.blob);
    record.segments = [
      ...record.segments.filter((s) => s.seq !== seg.meta.seq),
      seg.meta,
    ].sort((a, b) => a.seq - b.seq);
    // Vault-maintained duration: sum of sealed extents.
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
  async markSynced(): Promise<void> {}
  async clearBackedUp(): Promise<void> {}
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

/** Flush pending microtasks (fake-timer tests drive timers manually). */
async function flushMicrotasks(): Promise<void> {
  for (let i = 0; i < 10; i += 1) {
    await act(async () => {
      await Promise.resolve();
    });
  }
}

/**
 * Render RecordScreen with the live helper ON and start a take, under
 * fake timers. `nowMs` is the injected clock (advanced manually); the
 * ask race itself runs on (faked) setTimeout.
 */
async function startLiveTakeWithAsk(
  askServer: (req: unknown) => Promise<unknown>,
  sessionId: string,
) {
  const { captured, attachLiveTap } = tapCapture();
  let nowMs = Date.now();
  render(
    <RecordScreen
      vault={new InMemoryVault()}
      getUserMedia={vi.fn(async () => fakeStream())}
      recorderFactory={fakeFactory()}
      now={() => nowMs}
      deviceId="dev-test"
      sessionId={sessionId}
      liveHelperEnabled
      attachLiveTap={attachLiveTap}
      transcribeChunk={vi.fn(async () => TAIL_30)}
      askServer={askServer as never}
      syncSession={vi.fn(async () => undefined)}
      postLiveBubbles={vi.fn(async () => undefined)}
    />,
  );
  fireEvent.click(screen.getByRole('button', { name: /^record$/i }));
  await flushMicrotasks();
  expect(screen.getByRole('button', { name: /stop/i })).toBeInTheDocument();
  return {
    advanceNow: (ms: number) => {
      nowMs += ms;
    },
    triggerChunk: () => {
      captured.opts?.onChunk(new Blob(['x'], { type: 'audio/wav' }));
    },
  };
}

/**
 * Start a take whose vault record carries a DISTINCT entryId
 * (!= sessionId), show one pinned bubble, and arm a one-shot
 * `vault.getSession` failure for the harvest lookup at stop. Later
 * lookups (e.g. in the save flow) succeed and see the distinct entryId.
 */
async function startPinnedDistinctTake(args: {
  sessionId: string;
  distinctEntryId: string;
}) {
  localStorage.removeItem('journal_live_bubbles_pending');
  const vault = new InMemoryVault();
  const postLiveBubbles = vi.fn(async () => undefined);
  const syncSession = vi.fn(async () => undefined);
  const { captured, attachLiveTap } = tapCapture();
  let nowMs = Date.now();
  const t0 = nowMs;
  render(
    <RecordScreen
      vault={vault}
      getUserMedia={vi.fn(async () => fakeStream())}
      recorderFactory={fakeFactory()}
      now={() => nowMs}
      deviceId="dev-test"
      sessionId={args.sessionId}
      liveHelperEnabled
      attachLiveTap={attachLiveTap}
      transcribeChunk={vi.fn(async () => TAIL_30)}
      askServer={vi.fn(async () => ({
        action: 'bubble' as const,
        category: 'why',
        text: 'What changed this week?',
      })) as never}
      syncSession={syncSession}
      postLiveBubbles={postLiveBubbles}
    />,
  );
  fireEvent.click(await screen.findByRole('button', { name: /^record$/i }));
  await screen.findByRole('button', { name: /stop/i });
  const record = vault.sessions.get(args.sessionId);
  if (record) record.entryId = args.distinctEntryId;
  nowMs += 80_000;
  captured.opts?.onChunk(new Blob(['x'], { type: 'audio/wav' }));
  await screen.findByText('What changed this week?');
  fireEvent.click(screen.getByRole('button', { name: /^pin$/i }));

  let armedMode: 'throw' | 'null' | null = null;
  const originalGetSession = vault.getSession.bind(vault);
  vault.getSession = async (id: string) => {
    if (armedMode) {
      const mode = armedMode;
      armedMode = null;
      if (mode === 'throw') throw new Error('vault unavailable');
      return null;
    }
    return originalGetSession(id);
  };
  return {
    vault,
    postLiveBubbles,
    syncSession,
    armGetSessionFailure: (mode: 'throw' | 'null') => {
      armedMode = mode;
    },
    rewindToShort: () => {
      nowMs = t0 + 5_000;
    },
    clickStop: async () => {
      fireEvent.click(await screen.findByRole('button', { name: /stop/i }));
    },
  };
}

function fakeStream(): MediaStream {
  return {
    getTracks: () => [{ stop: vi.fn() }],
    getVideoTracks: () => [],
    getAudioTracks: () => [],
  } as unknown as MediaStream;
}

describe('RecordScreen', () => {
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it('renders a secure-context error instead of a record button when getUserMedia is unavailable', () => {
    render(<RecordScreen getUserMedia={undefined} isSecureContext={false} />);

    expect(screen.getByRole('heading', { name: /secure/i })).toBeInTheDocument();
    expect(screen.getByText(/HTTPS|localhost/i)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /^record$/i })).not.toBeInTheDocument();
  });

  it('seals segments into the vault and shows the Done sheet recording flow', async () => {
    const vault = new InMemoryVault();
    let nowMs = Date.parse('2026-01-01T21:00:00.000Z');
    const getUserMedia = vi.fn(async () => fakeStream());

    render(
      <RecordScreen
        vault={vault}
        getUserMedia={getUserMedia}
        recorderFactory={fakeFactory()}
        now={() => nowMs}
        deviceId="dev-test"
        sessionId="sess-test-1"
        syncSession={vi.fn(async () => undefined)}
      />,
    );

    fireEvent.click(await screen.findByRole('button', { name: /^record$/i }));
    await screen.findByRole('button', { name: /stop/i });

    expect(screen.getByTestId('elapsed')).toHaveTextContent('00:00');

    nowMs += 12_000;
    fireEvent.click(await screen.findByRole('button', { name: /stop/i }));

    // Done sheet with optional energy/mood.
    expect(await screen.findByText(/done/i)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Energy 7' }));
    fireEvent.click(screen.getByRole('button', { name: 'Mood 4' }));
    fireEvent.click(screen.getByRole('button', { name: /save entry/i }));

    await waitFor(() => expect(screen.getByText(/saved on this device/i)).toBeInTheDocument());

    const saved = [...vault.sessions.values()][0];
    expect(saved).toMatchObject({
      id: 'sess-test-1',
      deviceId: 'dev-test',
      energy1To10: 7,
      mood1To5: 4,
      durationSec: 12,
    });
    expect(saved.promptText).toBeTruthy();
    expect(saved.segments).toHaveLength(1);
    expect(saved.segments[0].segmentId).toBe('dev-test:sess-test-1:0');
  });

  it('asks Discard? for a recording under 10 seconds', async () => {
    const vault = new InMemoryVault();
    const nowMs = Date.parse('2026-01-01T21:00:00.000Z');

    render(
      <RecordScreen
        vault={vault}
        getUserMedia={vi.fn(async () => fakeStream())}
        recorderFactory={fakeFactory()}
        now={() => nowMs}
        deviceId="dev-test"
        sessionId="sess-short"
        syncSession={vi.fn(async () => undefined)}
      />,
    );

    fireEvent.click(await screen.findByRole('button', { name: /^record$/i }));
    fireEvent.click(await screen.findByRole('button', { name: /stop/i }));

    expect(await screen.findByText(/discard this short recording/i)).toBeInTheDocument();

    // Regression: discarding the sealed short take must actually delete it
    // from the vault, not just reset the UI.
    fireEvent.click(screen.getByRole('button', { name: /^discard$/i }));
    await waitFor(async () => {
      expect(await vault.listSessions()).toHaveLength(0);
      expect(await vault.totalBytes()).toBe(0);
    });
    expect(await screen.findByRole('button', { name: /^record$/i })).toBeInTheDocument();
  });

  it('shows Save partial / Discard / Continue when the page is hidden mid-take', async () => {
    const vault = new InMemoryVault();
    const nowMs = Date.parse('2026-01-01T21:00:00.000Z');

    render(
      <RecordScreen
        vault={vault}
        getUserMedia={vi.fn(async () => fakeStream())}
        recorderFactory={fakeFactory()}
        now={() => nowMs}
        deviceId="dev-test"
        sessionId="sess-hidden"
        syncSession={vi.fn(async () => undefined)}
      />,
    );

    fireEvent.click(await screen.findByRole('button', { name: /^record$/i }));
    await screen.findByRole('button', { name: /stop/i });
    Object.defineProperty(document, 'visibilityState', {
      value: 'hidden',
      configurable: true,
    });
    fireEvent(document, new Event('visibilitychange'));

    expect(await screen.findByRole('button', { name: /save partial/i })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /continue/i })).toBeInTheDocument();
    expect(screen.getAllByRole('button', { name: /discard/i }).length).toBeGreaterThan(0);

    Object.defineProperty(document, 'visibilityState', {
      value: 'visible',
      configurable: true,
    });
  });

  it('live helper OFF (factory default): zero live fetches during recording', async () => {
    localStorage.removeItem('journal_live_helper');
    const fetchSpy = vi.fn(async (_url: unknown) => new Response('{}', { status: 200 }));
    vi.stubGlobal('fetch', fetchSpy);
    const vault = new InMemoryVault();
    let nowMs = Date.now();

    render(
      <RecordScreen
        vault={vault}
        getUserMedia={vi.fn(async () => fakeStream())}
        recorderFactory={fakeFactory()}
        now={() => nowMs}
        deviceId="dev-test"
        sessionId="sess-live-off"
        syncSession={vi.fn(async () => undefined)}
      />,
    );

    const pill = await screen.findByRole('button', { name: /live helper/i });
    expect(pill).toHaveAttribute('aria-pressed', 'false');
    expect(screen.getByText(/live listening off/i)).toBeInTheDocument();

    fireEvent.click(await screen.findByRole('button', { name: /^record$/i }));
    await screen.findByRole('button', { name: /stop/i });
    nowMs += 90_000;
    fireEvent.click(await screen.findByRole('button', { name: /stop/i }));
    await screen.findByText(/done/i);

    const liveCalls = fetchSpy.mock.calls.filter(([url]) =>
      String(url).includes('live-bubble') || String(url).includes('transcribe'),
    );
    expect(liveCalls).toHaveLength(0);
    vi.unstubAllGlobals();
  });

  it('pill persists the remembered opt-in under journal_live_helper', async () => {
    localStorage.removeItem('journal_live_helper');
    render(
      <RecordScreen
        vault={new InMemoryVault()}
        getUserMedia={vi.fn(async () => fakeStream())}
        recorderFactory={fakeFactory()}
        syncSession={vi.fn(async () => undefined)}
      />,
    );
    const pill = await screen.findByRole('button', { name: /live helper/i });
    fireEvent.click(pill);
    expect(pill).toHaveAttribute('aria-pressed', 'true');
    expect(localStorage.getItem('journal_live_helper')).toBe('true');
    fireEvent.click(pill);
    expect(localStorage.getItem('journal_live_helper')).toBe('false');
  });

  it('live helper ON: bubbles POST only after sync creates the entry, engaged/pinned only', async () => {
    localStorage.removeItem('journal_live_bubbles_pending');
    const events: string[] = [];
    const posted: Array<{ entryId: string; bubbles: unknown }> = [];
    const api = {
      createSession: vi.fn(async () => {
        events.push('createSession');
        return {};
      }),
      headSegment: vi.fn(async () => ({ storedBytes: 0, sha256: null })),
      putSegment: vi.fn(
        async (
          _entryId: string,
          seq: number,
          blob: Blob,
          opts: { segmentId: string; sha256: string },
        ) => {
          events.push('putSegment');
          return { segmentId: opts.segmentId, seq, sha256: opts.sha256, storedBytes: blob.size, duplicate: false };
        },
      ),
      completeSession: vi.fn(async () => {
        events.push('completeSession');
        return { state: 'server_verified', missingSeqs: [] };
      }),
      listSessions: vi.fn(async () => []),
    };
    const { captured, attachLiveTap } = tapCapture();
    let nowMs = Date.now();

    render(
      <RecordScreen
        vault={new InMemoryVault()}
        getUserMedia={vi.fn(async () => fakeStream())}
        recorderFactory={fakeFactory()}
        now={() => nowMs}
        deviceId="dev-test"
        sessionId="sess-on-1"
        liveHelperEnabled
        attachLiveTap={attachLiveTap}
        transcribeChunk={vi.fn(async () => TAIL_30)}
        askServer={vi.fn(async () => ({
          action: 'bubble' as const,
          category: 'why',
          text: 'What changed this week?',
        }))}
        api={api as never}
        postLiveBubbles={vi.fn(async (entryId: string, bubbles: unknown) => {
          events.push('postLiveBubbles');
          posted.push({ entryId, bubbles });
        })}
      />,
    );

    fireEvent.click(await screen.findByRole('button', { name: /^record$/i }));
    await screen.findByRole('button', { name: /stop/i });

    nowMs += 80_000;
    captured.opts?.onChunk(new Blob(['x'], { type: 'audio/wav' }));
    await screen.findByText('What changed this week?');
    fireEvent.click(screen.getByRole('button', { name: /^pin$/i }));

    nowMs += 65_000;
    captured.opts?.onChunk(new Blob(['x'], { type: 'audio/wav' }));
    await waitFor(() =>
      expect(screen.getAllByText('What changed this week?')).toHaveLength(2),
    );
    // Dismiss the second bubble: ignored text must never be POSTed.
    fireEvent.click(screen.getAllByRole('button', { name: /dismiss bubble/i })[1]);

    fireEvent.click(await screen.findByRole('button', { name: /stop/i }));
    fireEvent.click(await screen.findByRole('button', { name: /save entry/i }));

    await waitFor(() => expect(events).toContain('postLiveBubbles'));
    expect(events.indexOf('createSession')).toBeGreaterThanOrEqual(0);
    expect(events.indexOf('createSession')).toBeLessThan(events.indexOf('postLiveBubbles'));
    expect(posted).toHaveLength(1);
    expect(posted[0].entryId).toBe('sess-on-1');
    expect(posted[0].bubbles).toEqual([
      expect.objectContaining({ text: 'What changed this week?', pinned: true }),
    ]);
  });

  it('live helper ON: failed bubble POST stays queued and succeeds on retry flush', async () => {
    localStorage.removeItem('journal_live_bubbles_pending');
    const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => undefined);
    const postLiveBubbles = vi.fn(async () => {
      throw new Error('network down');
    });
    const { captured, attachLiveTap } = tapCapture();
    let nowMs = Date.now();

    render(
      <RecordScreen
        vault={new InMemoryVault()}
        getUserMedia={vi.fn(async () => fakeStream())}
        recorderFactory={fakeFactory()}
        now={() => nowMs}
        deviceId="dev-test"
        sessionId="sess-on-2"
        liveHelperEnabled
        attachLiveTap={attachLiveTap}
        transcribeChunk={vi.fn(async () => TAIL_30)}
        askServer={vi.fn(async () => ({
          action: 'bubble' as const,
          category: 'why',
          text: 'What changed this week?',
        }))}
        syncSession={vi.fn(async () => undefined)}
        postLiveBubbles={postLiveBubbles}
      />,
    );

    fireEvent.click(await screen.findByRole('button', { name: /^record$/i }));
    await screen.findByRole('button', { name: /stop/i });
    nowMs += 80_000;
    captured.opts?.onChunk(new Blob(['x'], { type: 'audio/wav' }));
    await screen.findByText('What changed this week?');
    fireEvent.click(screen.getByRole('button', { name: /^pin$/i }));

    fireEvent.click(await screen.findByRole('button', { name: /stop/i }));
    fireEvent.click(await screen.findByRole('button', { name: /save entry/i }));
    await waitFor(() => expect(postLiveBubbles).toHaveBeenCalled());

    const queued = JSON.parse(
      localStorage.getItem('journal_live_bubbles_pending') ?? '{}',
    ) as Record<string, unknown>;
    expect(queued['sess-on-2']).toEqual([
      expect.objectContaining({ text: 'What changed this week?', pinned: true }),
    ]);
    expect(errorSpy).toHaveBeenCalled();

    const retryPost = vi.fn(async () => undefined);
    await flushPendingLiveBubbles('sess-on-2', retryPost);
    expect(retryPost).toHaveBeenCalledWith('sess-on-2', queued['sess-on-2']);
    const after = JSON.parse(
      localStorage.getItem('journal_live_bubbles_pending') ?? '{}',
    ) as Record<string, unknown>;
    expect(after['sess-on-2']).toBeUndefined();
    errorSpy.mockRestore();
  });

  it('second take with mid-take toggle-on starts from a clean gate', async () => {
    localStorage.removeItem('journal_live_bubbles_pending');
    const askServer = vi.fn(async () => ({
      action: 'bubble' as const,
      category: 'why',
      text: 'What changed this week?',
    }));
    const { captured, attachLiveTap } = tapCapture();
    let nowMs = Date.now();

    render(
      <RecordScreen
        vault={new InMemoryVault()}
        getUserMedia={vi.fn(async () => fakeStream())}
        recorderFactory={fakeFactory()}
        now={() => nowMs}
        deviceId="dev-test"
        liveHelperEnabled
        attachLiveTap={attachLiveTap}
        transcribeChunk={vi.fn(async () => TAIL_30)}
        askServer={askServer}
        syncSession={vi.fn(async () => undefined)}
        postLiveBubbles={vi.fn(async () => undefined)}
      />,
    );

    // Take 1 (helper ON): one bubble at 80s.
    fireEvent.click(await screen.findByRole('button', { name: /^record$/i }));
    await screen.findByRole('button', { name: /stop/i });
    nowMs += 80_000;
    captured.opts?.onChunk(new Blob(['x'], { type: 'audio/wav' }));
    await screen.findByText('What changed this week?');
    expect(askServer).toHaveBeenCalledTimes(1);

    fireEvent.click(await screen.findByRole('button', { name: /stop/i }));
    fireEvent.click(await screen.findByRole('button', { name: /save entry/i }));
    await screen.findByText(/saved on this device/i);
    fireEvent.click(await screen.findByRole('button', { name: /record another/i }));

    // Idle 70s, then take 2 starts with the helper OFF.
    nowMs += 70_000;
    fireEvent.click(await screen.findByRole('button', { name: /live helper/i }));
    fireEvent.click(await screen.findByRole('button', { name: /^record$/i }));
    await screen.findByRole('button', { name: /stop/i });

    // Toggle ON mid-take: gate must restart its session clock here.
    fireEvent.click(screen.getByRole('button', { name: /live helper/i }));
    nowMs += 10_000;
    captured.opts?.onChunk(new Blob(['x'], { type: 'audio/wav' }));
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(askServer).toHaveBeenCalledTimes(1);

    // 80s after attach the clean gate allows the first bubble of take 2.
    nowMs += 70_000;
    captured.opts?.onChunk(new Blob(['x'], { type: 'audio/wav' }));
    await screen.findByText('What changed this week?');
    expect(askServer).toHaveBeenCalledTimes(2);
  });

  it('keeps a bubble reply that takes longer than 2s (15s ask race)', async () => {
    vi.useFakeTimers();
    try {
      const askServer = vi.fn(
        () =>
          new Promise((resolve) => {
            setTimeout(
              () =>
                resolve({
                  action: 'bubble' as const,
                  category: 'why',
                  text: 'A slower thoughtful bubble?',
                }),
              3_000,
            );
          }),
      );
      const take = await startLiveTakeWithAsk(askServer, 'sess-slow-ask');
      take.advanceNow(80_000);
      take.triggerChunk();
      await flushMicrotasks();
      expect(askServer).toHaveBeenCalledTimes(1);
      expect(screen.queryByText(/bubbles paused/i)).not.toBeInTheDocument();

      // Past the old 2s race but well inside 15s: the reply survives.
      await act(async () => {
        vi.advanceTimersByTime(3_000);
      });
      await flushMicrotasks();
      expect(screen.getByText('A slower thoughtful bubble?')).toBeInTheDocument();
      expect(screen.queryByText(/bubbles paused/i)).not.toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it('shows the paused chip only when the ask exceeds the 15s race', async () => {
    vi.useFakeTimers();
    try {
      const askServer = vi.fn(() => new Promise(() => undefined));
      const take = await startLiveTakeWithAsk(askServer, 'sess-ask-timeout');
      take.advanceNow(80_000);
      take.triggerChunk();
      await flushMicrotasks();
      expect(askServer).toHaveBeenCalledTimes(1);

      // 14s: still waiting, no chip yet.
      await act(async () => {
        vi.advanceTimersByTime(14_000);
      });
      await flushMicrotasks();
      expect(screen.queryByText(/bubbles paused/i)).not.toBeInTheDocument();

      // Past 15s: the race rejects and the UI degrades to record-only.
      await act(async () => {
        vi.advanceTimersByTime(1_001);
      });
      await flushMicrotasks();
      expect(screen.getByText(/bubbles paused/i)).toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it('stop persists the engaged harvest durably before Save entry is tapped', async () => {
    localStorage.removeItem('journal_live_bubbles_pending');
    const postLiveBubbles = vi.fn(async () => undefined);
    const syncSession = vi.fn(async () => undefined);
    const { captured, attachLiveTap } = tapCapture();
    let nowMs = Date.now();
    const t0 = nowMs;

    render(
      <RecordScreen
        vault={new InMemoryVault()}
        getUserMedia={vi.fn(async () => fakeStream())}
        recorderFactory={fakeFactory()}
        now={() => nowMs}
        deviceId="dev-test"
        sessionId="sess-stop-engaged"
        liveHelperEnabled
        attachLiveTap={attachLiveTap}
        transcribeChunk={vi.fn(async () => TAIL_30)}
        askServer={vi.fn(async () => ({
          action: 'bubble' as const,
          category: 'why',
          text: 'What changed this week?',
        }))}
        syncSession={syncSession}
        postLiveBubbles={postLiveBubbles}
      />,
    );

    fireEvent.click(await screen.findByRole('button', { name: /^record$/i }));
    await screen.findByRole('button', { name: /stop/i });

    // First bubble after 80s, then a long chunk (~9.4s of speech) 40s later
    // engages it (inside the 45s engage window; follow-up interval is 35s).
    nowMs += 80_000;
    captured.opts?.onChunk(new Blob(['x'], { type: 'audio/wav' }));
    await screen.findByText('What changed this week?');
    nowMs += 40_000;
    captured.opts?.onChunk(new Blob([new Array(300_000).fill('x').join('')], { type: 'audio/wav' }));
    await waitFor(() =>
      expect(screen.getAllByText('What changed this week?')).toHaveLength(2),
    );

    // Stop WITHOUT tapping Save entry: the harvest must already be durable
    // so navigating away cannot lose it, and nothing POSTs before the
    // entry exists on the server.
    fireEvent.click(await screen.findByRole('button', { name: /stop/i }));
    expect(await screen.findByRole('button', { name: /save entry/i })).toBeInTheDocument();
    expect(nowMs).toBeGreaterThan(t0);
    expect(readPendingBubbleQueue()['sess-stop-engaged']).toEqual([
      expect.objectContaining({
        text: 'What changed this week?',
        engaged: true,
        pinned: false,
      }),
    ]);
    expect(postLiveBubbles).not.toHaveBeenCalled();
    expect(syncSession).not.toHaveBeenCalled();
  });

  it('discard after stop clears the queued harvest so it never POSTs', async () => {
    localStorage.removeItem('journal_live_bubbles_pending');
    const postLiveBubbles = vi.fn(async () => undefined);
    const { captured, attachLiveTap } = tapCapture();
    let nowMs = Date.now();
    const t0 = nowMs;

    render(
      <RecordScreen
        vault={new InMemoryVault()}
        getUserMedia={vi.fn(async () => fakeStream())}
        recorderFactory={fakeFactory()}
        now={() => nowMs}
        deviceId="dev-test"
        sessionId="sess-discard-stop"
        liveHelperEnabled
        attachLiveTap={attachLiveTap}
        transcribeChunk={vi.fn(async () => TAIL_30)}
        askServer={vi.fn(async () => ({
          action: 'bubble' as const,
          category: 'why',
          text: 'What changed this week?',
        }))}
        syncSession={vi.fn(async () => undefined)}
        postLiveBubbles={postLiveBubbles}
      />,
    );

    fireEvent.click(await screen.findByRole('button', { name: /^record$/i }));
    await screen.findByRole('button', { name: /stop/i });
    nowMs += 80_000;
    captured.opts?.onChunk(new Blob(['x'], { type: 'audio/wav' }));
    await screen.findByText('What changed this week?');
    fireEvent.click(screen.getByRole('button', { name: /^pin$/i }));

    // Rewind the injected clock so Stop lands on the short-recording
    // prompt — the only post-stop Discard UI. (The gate's 75s floor
    // otherwise makes a sub-10s take with a bubble unreachable.)
    nowMs = t0 + 5_000;
    fireEvent.click(await screen.findByRole('button', { name: /stop/i }));
    expect(await screen.findByText(/discard this short recording/i)).toBeInTheDocument();
    expect(readPendingBubbleQueue()['sess-discard-stop']).toEqual([
      expect.objectContaining({ text: 'What changed this week?', pinned: true }),
    ]);

    fireEvent.click(screen.getByRole('button', { name: /^discard$/i }));
    await screen.findByRole('button', { name: /^record$/i });
    expect(readPendingBubbleQueue()['sess-discard-stop']).toBeUndefined();

    // A later drain (e.g. list-load) must never POST for the discarded take.
    const drained = await drainPendingLiveBubbles(
      new Set(['sess-discard-stop']),
      postLiveBubbles,
    );
    expect(drained).toEqual([]);
    expect(postLiveBubbles).not.toHaveBeenCalled();
  });

  it('stop with vault.getSession throwing writes NO queue entry; save enqueues+POSTs under the distinct entryId only', async () => {
    const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => undefined);
    const take = await startPinnedDistinctTake({
      sessionId: 'sess-distinct-throw',
      distinctEntryId: 'entry-distinct-throw',
    });
    take.armGetSessionFailure('throw');
    await take.clickStop();
    expect(await screen.findByRole('button', { name: /save entry/i })).toBeInTheDocument();

    // Unverified key: nothing enqueued at stop (neither sessionId nor
    // entryId), failure logged, harvest left intact for the save flow.
    expect(readPendingBubbleQueue()).toEqual({});
    expect(errorSpy).toHaveBeenCalled();
    expect(take.postLiveBubbles).not.toHaveBeenCalled();

    // Save flow recomputes entryId, enqueues there, and POSTs there only.
    // (If the stop-time fallback had queued under sessionId and set the
    // dedupe guard, this POST would never happen.)
    fireEvent.click(screen.getByRole('button', { name: /save entry/i }));
    await waitFor(() => expect(take.postLiveBubbles).toHaveBeenCalledTimes(1));
    expect(take.postLiveBubbles).toHaveBeenCalledWith('entry-distinct-throw', [
      expect.objectContaining({ text: 'What changed this week?', pinned: true }),
    ]);
    expect(take.postLiveBubbles).not.toHaveBeenCalledWith(
      'sess-distinct-throw',
      expect.anything(),
    );
    expect(readPendingBubbleQueue()).toEqual({});
  });

  it('stop with vault.getSession returning null writes NO queue entry; save enqueues+POSTs under the distinct entryId only', async () => {
    const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => undefined);
    const take = await startPinnedDistinctTake({
      sessionId: 'sess-distinct-null',
      distinctEntryId: 'entry-distinct-null',
    });
    take.armGetSessionFailure('null');
    await take.clickStop();
    expect(await screen.findByRole('button', { name: /save entry/i })).toBeInTheDocument();

    expect(readPendingBubbleQueue()).toEqual({});
    expect(errorSpy).toHaveBeenCalled();
    expect(take.postLiveBubbles).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: /save entry/i }));
    await waitFor(() => expect(take.postLiveBubbles).toHaveBeenCalledTimes(1));
    expect(take.postLiveBubbles).toHaveBeenCalledWith('entry-distinct-null', [
      expect.objectContaining({ text: 'What changed this week?', pinned: true }),
    ]);
    expect(take.postLiveBubbles).not.toHaveBeenCalledWith(
      'sess-distinct-null',
      expect.anything(),
    );
    expect(readPendingBubbleQueue()).toEqual({});
  });

  it('discard with distinct entryId after successful stop-persist clears the entryId-keyed queue', async () => {
    const take = await startPinnedDistinctTake({
      sessionId: 'sess-distinct-discard',
      distinctEntryId: 'entry-distinct-discard',
    });
    // No armed failure: stop persists under the distinct entryId.
    take.rewindToShort();
    await take.clickStop();
    expect(await screen.findByText(/discard this short recording/i)).toBeInTheDocument();
    expect(readPendingBubbleQueue()['entry-distinct-discard']).toEqual([
      expect.objectContaining({ text: 'What changed this week?', pinned: true }),
    ]);
    expect(readPendingBubbleQueue()['sess-distinct-discard']).toBeUndefined();

    fireEvent.click(screen.getByRole('button', { name: /^discard$/i }));
    await screen.findByRole('button', { name: /^record$/i });
    expect(readPendingBubbleQueue()['entry-distinct-discard']).toBeUndefined();
    expect(readPendingBubbleQueue()['sess-distinct-discard']).toBeUndefined();

    const drained = await drainPendingLiveBubbles(
      new Set(['entry-distinct-discard', 'sess-distinct-discard']),
      take.postLiveBubbles,
    );
    expect(drained).toEqual([]);
    expect(take.postLiveBubbles).not.toHaveBeenCalled();
  });
});
