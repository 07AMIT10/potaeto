import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { SpeechPlayer, cleanSpeechText, ClientSentenceSplitter, mergeShortUnits } from './speech';

describe('SpeechPlayer & cleanSpeechText', () => {
  let player: SpeechPlayer;

  beforeEach(() => {
    player = new SpeechPlayer();
  });

  afterEach(() => {
    player.stop();
    vi.restoreAllMocks();
  });

  it('cleanSpeechText strips markdown symbols, bullet points, and bracket citations', () => {
    const raw = `
### Announcement [potaeto-oss-repository-live-2026-11-13]
<think>Internal agent reasoning</think>
Here is the plan:
* **Item 1**: Check out [Potaeto Repo](https://example.com/potaeto)
* **Item 2**: Run \`npm test\`
Enjoy! [model-restriction-2026]
    `;

    const cleaned = cleanSpeechText(raw);
    expect(cleaned).toBe('Announcement Here is the plan: Item 1: Check out Potaeto Repo Item 2: Run npm test Enjoy!');
    expect(cleaned).not.toContain('potaeto-oss-repository-live');
    expect(cleaned).not.toContain('model-restriction');
    expect(cleaned).not.toContain('<think>');
    expect(cleaned).not.toContain('###');
  });

  it('strips emojis and visual-only symbols but keeps punctuation', () => {
    expect(cleanSpeechText('Hello 👋 there')).toBe('Hello there');
    expect(cleanSpeechText('Great job ✅🎉!')).toBe('Great job!');
    expect(cleanSpeechText('Next → step ┌───┐')).toBe('Next step');
    expect(cleanSpeechText('Wait... really? Yes! (2 of 3) — 50% done; fine, thanks.')).toBe(
      'Wait... really? Yes! (2 of 3) — 50% done; fine, thanks.'
    );
    expect(cleanSpeechText('👋🎉')).toBe('');
  });

  it('returns false when text is empty or whitespace', async () => {
    const res = await player.speak('   ');
    expect(res).toBe(false);
  });

  it('returns false when text consists only of stripped citations', async () => {
    const res = await player.speak('[potaeto-oss-repository-live-2026-11-13] [model-ref-1]');
    expect(res).toBe(false);
  });

  it('uses Web Speech API when available and handles completion', async () => {
    let onEndCallback: (() => void) | null = null;
    const mockSpeak = vi.fn().mockImplementation((utterance) => {
      onEndCallback = utterance.onend;
      setTimeout(() => onEndCallback?.(), 10);
    });
    const mockCancel = vi.fn();

    vi.stubGlobal('speechSynthesis', {
      speak: mockSpeak,
      cancel: mockCancel,
      speaking: false,
    });

    vi.stubGlobal('SpeechSynthesisUtterance', class {
      text: string;
      onend: (() => void) | null = null;
      onerror: (() => void) | null = null;
      constructor(text: string) {
        this.text = text;
      }
    });

    const res = await player.speak('Hello world [citation-123]');
    expect(res).toBe(true);
    expect(mockSpeak).toHaveBeenCalled();
  });

  it('falls back to server audio when Web Speech API fails or throws', async () => {
    vi.stubGlobal('speechSynthesis', {
      speak: vi.fn().mockImplementation((utterance) => {
        setTimeout(() => utterance.onerror?.(), 5);
      }),
      cancel: vi.fn(),
      speaking: false,
    });

    vi.stubGlobal('SpeechSynthesisUtterance', class {
      text: string;
      onend: (() => void) | null = null;
      onerror: (() => void) | null = null;
      constructor(text: string) {
        this.text = text;
      }
    });

    const mockBlob = new Blob(['RIFF....WAVE'], { type: 'audio/wav' });
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
      ok: true,
      blob: () => Promise.resolve(mockBlob),
    }));
    vi.stubGlobal('URL', {
      createObjectURL: vi.fn().mockReturnValue('blob:test'),
      revokeObjectURL: vi.fn(),
    });

    vi.stubGlobal('Audio', class {
      src = '';
      onended: (() => void) | null = null;
      onerror: (() => void) | null = null;
      play = vi.fn().mockImplementation(() => {
        setTimeout(() => this.onended?.(), 10);
        return Promise.resolve();
      });
      pause = vi.fn();
    });

    const res = await player.speak('Fallback test', { coreBaseUrl: 'http://127.0.0.1:8010' });
    expect(res).toBe(true);
    expect(fetch).toHaveBeenCalledWith('http://127.0.0.1:8010/v1/voice/synthesize', expect.any(Object));
  });

  it('cancels playback on stop() for instant barge-in', () => {
    const mockCancel = vi.fn();
    vi.stubGlobal('speechSynthesis', {
      cancel: mockCancel,
      speaking: false,
    });

    player.stop();
    expect(mockCancel).toHaveBeenCalled();
    expect(player.isSpeaking()).toBe(false);
  });

  it('sends bearer and credentials on synthesize requests', async () => {
    localStorage.setItem('potaeto_device_token', 'device-token');
    const mockBlob = new Blob(['RIFF....WAVE'], { type: 'audio/wav' });
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue({
        ok: true,
        status: 200,
        blob: () => Promise.resolve(mockBlob),
      })
    );
    vi.stubGlobal('URL', {
      createObjectURL: vi.fn().mockReturnValue('blob:auth-test'),
      revokeObjectURL: vi.fn(),
    });
    vi.stubGlobal('Audio', class {
      src = '';
      onended: (() => void) | null = null;
      onerror: (() => void) | null = null;
      play = vi.fn().mockImplementation(() => {
        setTimeout(() => this.onended?.(), 5);
        return Promise.resolve();
      });
      pause = vi.fn();
    });

    await player.speak('Credentials please', { coreBaseUrl: 'http://127.0.0.1:8010' });

    const [, init] = vi.mocked(fetch).mock.calls[0];
    expect(init?.credentials).toBe('include');
    expect(new Headers(init?.headers).get('authorization')).toBe('Bearer device-token');
  });

  describe('ClientSentenceSplitter', () => {
    it('splits on Clause 0 early after 5 words on comma/dash/colon', () => {
      const splitter = new ClientSentenceSplitter(5);
      const out1 = splitter.push('Certainly, I can help you with this, ');
      expect(out1.length).toBe(1);
      expect(out1[0]).toBe('Certainly, I can help you with this,');

      const out2 = splitter.push('and here are all the specific details you asked for.');
      expect(out2.length).toBe(1);
      expect(out2[0]).toBe('and here are all the specific details you asked for.');
      expect(splitter.flush()).toEqual([]);
    });

    it('filters out <think> tags incrementally', () => {
      const splitter = new ClientSentenceSplitter(5);
      const out1 = splitter.push('<think>User is asking about weather</think>The weather outside is lovely today. ');
      expect(out1.length).toBe(1);
      expect(out1[0]).toBe('The weather outside is lovely today.');
      expect(out1[0]).not.toContain('<think>');
    });

    it('does not split on abbreviations like Dr. and numbers like 3.14', () => {
      const splitter = new ClientSentenceSplitter(5);
      const out = splitter.push('Dr. Adams calculated that 3.14 is good enough for our project. Next sentence.');
      expect(out.length).toBeGreaterThanOrEqual(1);
      expect(out[0]).toContain('Dr. Adams');
      expect(out[0]).toContain('3.14');
    });

    it('caps a long sentence at 18 words', () => {
      const splitter = new ClientSentenceSplitter();
      const units = splitter.push('word '.repeat(40) + '.');
      expect(units.length).toBeGreaterThan(0);
      expect(Math.max(...units.map((u) => u.split(/\s+/).filter(Boolean).length))).toBeLessThanOrEqual(18);
    });

    it('emits a capped unit before punctuation arrives', () => {
      const splitter = new ClientSentenceSplitter();
      const units = splitter.push('word '.repeat(25));
      expect(units.length).toBeGreaterThan(0);
      expect(units[0].split(/\s+/).filter(Boolean).length).toBeLessThanOrEqual(18);
    });

    it('merges a sub-3-word fragment into the previous unit when the cap allows', () => {
      expect(mergeShortUnits(['one two three four', 'ok'])).toEqual(['one two three four ok']);
      const eighteen = Array(18).fill('word').join(' ');
      expect(mergeShortUnits([eighteen, 'ok'])).toEqual([eighteen, 'ok']);
    });

    it('keeps complete short sentences in separate units', () => {
      const splitter = new ClientSentenceSplitter();
      expect(splitter.push('First sentence. Second sentence.')).toEqual([
        'First sentence.',
        'Second sentence.',
      ]);
    });
  });

  describe('SpeechPlayer startStream (FIFO queue & parallel prefetch)', () => {
    it('streams sentence chunks, prefetches in parallel, and plays in order', async () => {
      localStorage.setItem('potaeto_device_token', 'device-token');
      const mockBlob = new Blob(['RIFF....WAVE'], { type: 'audio/wav' });
      const fetchCalls: string[] = [];
      const fetchInits: RequestInit[] = [];

      vi.stubGlobal('fetch', vi.fn().mockImplementation((url, init) => {
        const body = JSON.parse(init.body as string);
        fetchCalls.push(body.text);
        fetchInits.push(init as RequestInit);
        return Promise.resolve({
          ok: true,
          blob: () => Promise.resolve(mockBlob),
        });
      }));

      vi.stubGlobal('URL', {
        createObjectURL: vi.fn().mockReturnValue('blob:test-stream'),
        revokeObjectURL: vi.fn(),
      });

      const playedAudios: string[] = [];
      vi.stubGlobal('Audio', class {
        src = '';
        onended: (() => void) | null = null;
        onerror: (() => void) | null = null;
        play = vi.fn().mockImplementation(() => {
          playedAudios.push(this.src);
          setTimeout(() => this.onended?.(), 10);
          return Promise.resolve();
        });
        pause = vi.fn();
      });

      const stream = player.startStream({ coreBaseUrl: 'http://127.0.0.1:8010' });
      stream.push('First clause of speech is ready right now, ');
      stream.push('and here is the second sentence. ');
      stream.push('Finally this is the conclusion.');

      const result = await stream.end();
      expect(result).toBe(true);
      expect(fetchCalls.length).toBeGreaterThanOrEqual(2);
      expect(fetchCalls[0]).toContain('First clause of speech is ready right now');
      expect(player.isSpeaking()).toBe(false);
      for (const init of fetchInits) {
        expect(init.credentials).toBe('include');
        expect(new Headers(init.headers).get('authorization')).toBe('Bearer device-token');
      }
    });
  });
});
