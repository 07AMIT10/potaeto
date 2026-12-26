import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  LIVE_BUBBLE_ASK_TIMEOUT_MS,
  LiveBubbleGate,
  STALE_MS,
  clearPendingBubbles,
  defaultAskServer,
  drainPendingLiveBubbles,
  enqueuePendingBubbles,
  flushPendingLiveBubbles,
  readPendingBubbleQueue,
  type LiveBubble,
} from './liveBubble';

function words(count: number, prefix = 'w'): string {
  return Array.from({ length: count }, (_, i) => `${prefix}${i}`).join(' ');
}

const BIG_TAIL = words(40, 't');

interface Harness {
  gate: LiveBubbleGate;
  askServer: ReturnType<typeof vi.fn>;
  transcribeChunk: ReturnType<typeof vi.fn>;
  advance: (ms: number) => void;
  setNow: (ms: number) => void;
}

function makeHarness(
  askImpl?: (req: unknown) => Promise<unknown>,
): Harness {
  let nowMs = 1_000_000;
  const askServer = vi.fn(async (req: unknown) => {
    if (askImpl) return askImpl(req);
    return { action: 'bubble', category: 'why', text: 'What changed this week?' };
  });
  const transcribeChunk = vi.fn(async (_blob: Blob) => BIG_TAIL);
  const gate = new LiveBubbleGate({
    now: () => nowMs,
    transcribeChunk,
    askServer: askServer as never,
  });
  return {
    gate,
    askServer,
    transcribeChunk,
    advance: (ms: number) => {
      nowMs += ms;
    },
    setNow: (ms: number) => {
      nowMs = ms;
    },
  };
}

describe('live-bubble ask timeout budget', () => {
  it('races asks for 15s — under the 20s stale-drop watermark', () => {
    // Real generation routinely exceeds the old 2s race, which dropped
    // nearly every reply; 15s leaves headroom while STALE_MS still
    // guards relevance of anything that arrives later than 20s.
    expect(LIVE_BUBBLE_ASK_TIMEOUT_MS).toBe(15_000);
    expect(LIVE_BUBBLE_ASK_TIMEOUT_MS).toBeLessThan(STALE_MS);
  });
});

describe('defaultAskServer device auth', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    localStorage.removeItem('potaeto_device_token');
    localStorage.removeItem('potaeto_core_url');
  });

  const req = {
    transcriptTail: 'hello there world',
    bubbles: [{ category: 'why', text: 'Why?', engaged: false }],
    mutedCategories: ['memory'],
    newWords: 30,
  };

  it('sends the paired-device bearer (cross-origin Tauri WebView has no cookie)', async () => {
    localStorage.setItem('potaeto_core_url', 'https://core.example');
    localStorage.setItem('potaeto_device_token', 'device-token-1');
    const fetchFn = vi.fn(async () =>
      new Response(JSON.stringify({ action: 'skip' }), {
        status: 200,
        headers: { 'content-type': 'application/json' },
      }),
    );
    vi.stubGlobal('fetch', fetchFn);

    await expect(defaultAskServer('sess-1', req)).resolves.toEqual({ action: 'skip' });

    expect(fetchFn).toHaveBeenCalledTimes(1);
    const [url, init] = fetchFn.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe('https://core.example/v1/journal/live-bubble');
    expect(init.method).toBe('POST');
    // Laptop cookie flow kept alongside the bearer.
    expect(init.credentials).toBe('include');
    const headers = init.headers as Record<string, string>;
    expect(headers.Authorization).toBe('Bearer device-token-1');
    expect(headers['Content-Type']).toBe('application/json');
    expect(JSON.parse(String(init.body))).toEqual({
      session_id: 'sess-1',
      transcript_tail: 'hello there world',
      bubbles: req.bubbles,
      muted_categories: ['memory'],
    });
  });

  it('still attempts the request without a stored token (cookie path)', async () => {
    localStorage.setItem('potaeto_core_url', 'https://core.example');
    localStorage.removeItem('potaeto_device_token');
    const fetchFn = vi.fn(async () =>
      new Response(JSON.stringify({ action: 'skip' }), {
        status: 200,
        headers: { 'content-type': 'application/json' },
      }),
    );
    vi.stubGlobal('fetch', fetchFn);

    await expect(defaultAskServer(undefined, req)).resolves.toEqual({ action: 'skip' });
    const [, init] = fetchFn.mock.calls[0] as unknown as [string, RequestInit];
    expect(init.credentials).toBe('include');
    expect((init.headers as Record<string, string>).Authorization).toBeUndefined();
  });

  it('surfaces HTTP 401 as a thrown error so the gate degrades', async () => {
    localStorage.setItem('potaeto_core_url', 'https://core.example');
    localStorage.setItem('potaeto_device_token', 'expired-token');
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => new Response(JSON.stringify({ detail: 'unauthorized' }), { status: 401 })),
    );

    await expect(defaultAskServer('sess-1', req)).rejects.toThrow(/401/);
  });
});

describe('LiveBubbleGate cadence', () => {
  it('blocks the first bubble before 75s and allows it after', async () => {
    const h = makeHarness();
    h.advance(10_000);
    expect(await h.gate.consider(words(30))).toBeNull();
    expect(h.askServer).not.toHaveBeenCalled();

    h.advance(70_000); // session age 80s
    const bubble = await h.gate.consider(words(30));
    expect(bubble?.category).toBe('why');
    expect(bubble?.text).toBe('What changed this week?');
    expect(h.askServer).toHaveBeenCalledTimes(1);
  });

  it('requires >=25 new words since the last bubble', async () => {
    const h = makeHarness();
    h.advance(80_000);
    expect(await h.gate.consider(words(10))).toBeNull();
    expect(h.askServer).not.toHaveBeenCalled();
    const bubble = await h.gate.consider(words(20));
    expect(bubble).not.toBeNull();
    expect(h.askServer).toHaveBeenCalledTimes(1);
  });

  it('spaces bubbles >=60s apart', async () => {
    const h = makeHarness();
    h.advance(80_000);
    expect(await h.gate.consider(words(30))).not.toBeNull();
    h.advance(65_000);
    expect(await h.gate.consider(words(30))).not.toBeNull();
    // Only 30s after the second bubble: blocked even with fresh words.
    h.advance(30_000);
    expect(await h.gate.consider(words(30))).toBeNull();
    expect(h.askServer).toHaveBeenCalledTimes(2);
  });

  it('transcribes Blob chunks via transcribeChunk before gating', async () => {
    const h = makeHarness();
    h.advance(80_000);
    const bubble = await h.gate.consider(new Blob(['wav'], { type: 'audio/wav' }));
    expect(h.transcribeChunk).toHaveBeenCalledTimes(1);
    expect(bubble?.text).toBe('What changed this week?');
  });

  it('allows at most 5 bubbles per session', async () => {
    const h = makeHarness();
    h.advance(80_000);
    for (let i = 0; i < 5; i += 1) {
      expect(await h.gate.consider(words(30, `s${i}`))).not.toBeNull();
      h.advance(65_000);
    }
    expect(await h.gate.consider(words(30, 'extra'))).toBeNull();
    expect(h.askServer).toHaveBeenCalledTimes(5);
  });
});

describe('LiveBubbleGate in-flight and staleness', () => {
  it('drops concurrent considers while a request is in flight', async () => {
    let resolveAsk: (v: unknown) => void = () => undefined;
    const h = makeHarness(
      () =>
        new Promise((resolve) => {
          resolveAsk = resolve;
        }),
    );
    h.advance(80_000);
    const first = h.gate.consider(words(30));
    expect(await h.gate.consider(words(30, 'other'))).toBeNull();
    resolveAsk({ action: 'bubble', category: 'why', text: 'Slow question here?' });
    const bubble = await first;
    expect(bubble?.text).toBe('Slow question here?');
  });

  it('drops a bubble that took >20s (stale watermark)', async () => {
    let nowRef: { advance: (ms: number) => void } | null = null;
    const h = makeHarness(async () => {
      nowRef?.advance(21_000);
      return { action: 'bubble', category: 'why', text: 'Too late to ask?' };
    });
    nowRef = h;
    h.advance(80_000);
    expect(await h.gate.consider(words(30))).toBeNull();
    // Not counted as shown: a fresh bubble can still arrive immediately.
    const stillNull = await h.gate.consider(words(30, 'more'));
    // Second call goes through ask again (also stale in this harness), so
    // the ask count proves it was not cadence-blocked by the dropped bubble.
    expect(stillNull).toBeNull();
    expect(h.askServer).toHaveBeenCalledTimes(2);
  });
});

describe('LiveBubbleGate backoff, mute and engagement', () => {
  it('doubles the interval after two consecutive ignores', async () => {
    const h = makeHarness();
    h.advance(80_000);
    const b1 = await h.gate.consider(words(30, 'a'));
    h.gate.noteIgnored(b1 as LiveBubble);
    h.advance(65_000);
    const b2 = await h.gate.consider(words(30, 'b'));
    expect(b2).not.toBeNull();
    h.gate.noteIgnored(b2 as LiveBubble);

    // 65s later: within the doubled 120s interval.
    h.advance(65_000);
    expect(await h.gate.consider(words(30, 'c'))).toBeNull();
    // 125s after b2: allowed again.
    h.advance(60_000);
    expect(await h.gate.consider(words(30, 'c'))).not.toBeNull();
  });

  it('auto-mutes a category after repeated ignores and suppresses it', async () => {
    const h = makeHarness();
    h.advance(80_000);
    const b1 = await h.gate.consider(words(30, 'a'));
    h.gate.noteIgnored(b1 as LiveBubble);
    h.advance(65_000);
    const b2 = await h.gate.consider(words(30, 'b'));
    h.gate.noteIgnored(b2 as LiveBubble);
    // After two ignores the interval doubled to 120s; a third is shown.
    h.advance(125_000);
    const b3 = await h.gate.consider(words(30, 'c'));
    expect(b3).not.toBeNull();
    h.gate.noteIgnored(b3 as LiveBubble);
    expect(h.gate.getMutedCategories()).toContain('why');

    h.advance(300_000);
    // Server still offers the muted category: gate drops it locally.
    expect(await h.gate.consider(words(30, 'd'))).toBeNull();
  });

  it('marks engaged only for >=8s speech within 45s of the bubble', async () => {
    const h = makeHarness();
    h.advance(80_000);
    const bubble = (await h.gate.consider(words(30))) as LiveBubble;
    h.advance(10_000);
    h.gate.noteEngagement(3_000);
    expect(bubble.engaged).toBe(false);
    h.gate.noteEngagement(9_000);
    expect(bubble.engaged).toBe(true);
  });

  it('does not mark engagement after the 45s window', async () => {
    const h = makeHarness();
    h.advance(80_000);
    const bubble = (await h.gate.consider(words(30))) as LiveBubble;
    h.advance(50_000);
    h.gate.noteEngagement(10_000);
    expect(bubble.engaged).toBe(false);
  });

  it('holds a bubble while the user is mid-flow and drops it if speech persists >5s', async () => {
    const h = makeHarness();
    h.advance(80_000);
    h.gate.noteSpeech();
    expect(await h.gate.consider(words(30))).toBeNull();
    h.gate.noteSpeechEnded();
    h.advance(2_000);
    const held = h.gate.flushHeld();
    expect(held?.text).toBe('What changed this week?');

    const h2 = makeHarness();
    h2.advance(80_000);
    h2.gate.noteSpeech();
    expect(await h2.gate.consider(words(30))).toBeNull();
    h2.advance(6_000);
    expect(h2.gate.flushHeld()).toBeNull();
  });

  it('reset clears cadence, mutes and counts', async () => {
    const h = makeHarness();
    h.advance(80_000);
    const b1 = await h.gate.consider(words(30, 'a'));
    h.gate.noteIgnored(b1 as LiveBubble);
    h.gate.reset();
    expect(h.gate.getMutedCategories()).toEqual([]);
    // New session clock: first bubble needs another 75s.
    expect(await h.gate.consider(words(30, 'b'))).toBeNull();
    h.advance(80_000);
    expect(await h.gate.consider(words(30, 'b'))).not.toBeNull();
  });
});

describe('pending bubble flush queue', () => {
  const bubble = {
    category: 'why',
    text: 'What changed?',
    engaged: false,
    pinned: true,
    shownAt: '2026-01-01T21:01:00.000Z',
  };

  it('enqueues durably and flushes, clearing the entry on success', async () => {
    localStorage.removeItem('journal_live_bubbles_pending');
    enqueuePendingBubbles('entry-1', [bubble]);
    expect(readPendingBubbleQueue()['entry-1']).toEqual([bubble]);

    const post = vi.fn(async () => undefined);
    expect(await flushPendingLiveBubbles('entry-1', post)).toBe(true);
    expect(post).toHaveBeenCalledWith('entry-1', [bubble]);
    expect(readPendingBubbleQueue()['entry-1']).toBeUndefined();
  });

  it('keeps the payload queued and logs on POST failure', async () => {
    localStorage.removeItem('journal_live_bubbles_pending');
    const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => undefined);
    enqueuePendingBubbles('entry-2', [bubble]);
    const failing = vi.fn(async () => {
      throw new Error('503');
    });
    expect(await flushPendingLiveBubbles('entry-2', failing)).toBe(false);
    expect(errorSpy).toHaveBeenCalled();
    expect(readPendingBubbleQueue()['entry-2']).toEqual([bubble]);

    // Next sync retries and succeeds.
    const ok = vi.fn(async () => undefined);
    expect(await flushPendingLiveBubbles('entry-2', ok)).toBe(true);
    expect(ok).toHaveBeenCalledWith('entry-2', [bubble]);
    expect(readPendingBubbleQueue()['entry-2']).toBeUndefined();
    errorSpy.mockRestore();
  });

  it('clearPendingBubbles removes only that entry (discard path)', () => {
    localStorage.removeItem('journal_live_bubbles_pending');
    enqueuePendingBubbles('entry-keep', [bubble]);
    enqueuePendingBubbles('entry-drop', [bubble]);
    clearPendingBubbles('entry-drop');
    expect(readPendingBubbleQueue()['entry-drop']).toBeUndefined();
    expect(readPendingBubbleQueue()['entry-keep']).toEqual([bubble]);
    // Clearing a missing entry is a no-op.
    clearPendingBubbles('entry-drop');
    expect(readPendingBubbleQueue()['entry-keep']).toEqual([bubble]);
  });

  it('drainPendingLiveBubbles flushes only verified entries and keeps failures queued', async () => {
    localStorage.removeItem('journal_live_bubbles_pending');
    const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => undefined);
    enqueuePendingBubbles('entry-ok', [bubble]);
    enqueuePendingBubbles('entry-fail', [bubble]);
    enqueuePendingBubbles('entry-unverified', [bubble]);
    const post = vi.fn(async (entryId: string) => {
      if (entryId === 'entry-fail') throw new Error('503');
    });
    const drained = await drainPendingLiveBubbles(
      new Set(['entry-ok', 'entry-fail']),
      post,
    );
    expect(drained).toEqual(['entry-ok']);
    expect(post).toHaveBeenCalledTimes(2);
    expect(post).not.toHaveBeenCalledWith('entry-unverified', expect.anything());
    expect(readPendingBubbleQueue()['entry-ok']).toBeUndefined();
    expect(readPendingBubbleQueue()['entry-fail']).toEqual([bubble]);
    expect(readPendingBubbleQueue()['entry-unverified']).toEqual([bubble]);
    expect(errorSpy).toHaveBeenCalled();
    errorSpy.mockRestore();
  });
});
