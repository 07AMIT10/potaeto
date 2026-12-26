import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  fetchNoteAudioBlob,
  parseNoteAudioSegments,
  parseNoteWearableSessionId,
  stripNoteAudioMetadata,
} from './audio';

describe('parseNoteAudioSegments', () => {
  it('parses a single-part watch voice note', () => {
    const body = [
      'Watch voice note (1 segment, 19.7s total)',
      'Session: `ws_test_1`',
      '- Part 1: /v1/wearables/audio/wclip_test_1.wav (19.7s, 16000 Hz)',
    ].join('\n');

    expect(parseNoteAudioSegments(body)).toEqual([
      {
        clipId: 'wclip_test_1',
        label: 'Part 1',
        durationLabel: '19.7s',
        sampleRateLabel: '16 kHz',
        path: '/v1/wearables/audio/wclip_test_1.wav',
      },
    ]);
  });

  it('parses multi-part chained segments in order', () => {
    const body = [
      'Watch voice note (3 segments, 260.5s total)',
      'Session: `ws_test_chain`',
      '- Part 1: /v1/wearables/audio/wclip_part_1.wav (120.0s, 16000 Hz)',
      '- Part 2: /v1/wearables/audio/wclip_part_2.wav (120.0s, 16000 Hz)',
      '- Part 3: /v1/wearables/audio/wclip_part_3.wav (20.5s, 44100 Hz)',
    ].join('\n');

    expect(parseNoteAudioSegments(body)).toEqual([
      {
        clipId: 'wclip_part_1',
        label: 'Part 1',
        durationLabel: '120.0s',
        sampleRateLabel: '16 kHz',
        path: '/v1/wearables/audio/wclip_part_1.wav',
      },
      {
        clipId: 'wclip_part_2',
        label: 'Part 2',
        durationLabel: '120.0s',
        sampleRateLabel: '16 kHz',
        path: '/v1/wearables/audio/wclip_part_2.wav',
      },
      {
        clipId: 'wclip_part_3',
        label: 'Part 3',
        durationLabel: '20.5s',
        sampleRateLabel: '44.1 kHz',
        path: '/v1/wearables/audio/wclip_part_3.wav',
      },
    ]);
  });

  it('rejects unsafe or malformed clip IDs while keeping valid ones', () => {
    const tooLongId = 'a'.repeat(129);
    const body = [
      '- Part 1: /v1/wearables/audio/../../etc/passwd.wav (10.0s, 16000 Hz)',
      '- Part 2: /v1/wearables/audio/bad$id.wav (10.0s, 16000 Hz)',
      '- Part 3: /v1/wearables/audio/_leading.wav (10.0s, 16000 Hz)',
      '- Part 4: /v1/wearables/audio/-leading.wav (10.0s, 16000 Hz)',
      `- Part 5: /v1/wearables/audio/${tooLongId}.wav (10.0s, 16000 Hz)`,
      '- Part 6: /v1/wearables/audio/wclip_valid-1.wav (15.0s, 16000 Hz)',
    ].join('\n');

    expect(parseNoteAudioSegments(body)).toEqual([
      {
        clipId: 'wclip_valid-1',
        label: 'Part 6',
        durationLabel: '15.0s',
        sampleRateLabel: '16 kHz',
        path: '/v1/wearables/audio/wclip_valid-1.wav',
      },
    ]);
  });

  it('deduplicates segments by clipId while preserving first-seen order', () => {
    const body = [
      '- Part 1: /v1/wearables/audio/wclip_a.wav (10.0s, 16000 Hz)',
      '- Part 2: /v1/wearables/audio/wclip_b.wav (20.0s, 16000 Hz)',
      '- Part 3: /v1/wearables/audio/wclip_a.wav (10.0s, 16000 Hz)',
    ].join('\n');

    expect(parseNoteAudioSegments(body).map((s) => s.clipId)).toEqual([
      'wclip_a',
      'wclip_b',
    ]);
  });
});

describe('parseNoteWearableSessionId', () => {
  it('extracts backticked and plain session IDs', () => {
    expect(
      parseNoteWearableSessionId('Watch voice note\nSession: `ws_test_1`'),
    ).toBe('ws_test_1');
    expect(
      parseNoteWearableSessionId('Session: ws_test_2'),
    ).toBe('ws_test_2');
  });

  it('returns null when absent, malformed, or unrelated', () => {
    expect(parseNoteWearableSessionId('Just a normal note about news_item')).toBeNull();
    expect(parseNoteWearableSessionId('Session: ws_bad$id')).toBeNull();
    expect(parseNoteWearableSessionId('')).toBeNull();
  });
});

describe('stripNoteAudioMetadata', () => {
  it('hides cleanly parsed audio lines and preserves custom user notes', () => {
    const body = [
      'Watch voice note (2 segments, 139.7s total)',
      'Session: `ws_test_1`',
      '- Part 1: /v1/wearables/audio/wclip_test_1.wav (120.0s, 16000 Hz)',
      '- Part 2: /v1/wearables/audio/wclip_test_2.wav (19.7s, 16000 Hz)',
      '',
      'Follow up with Alex tomorrow morning.',
    ].join('\n');

    expect(stripNoteAudioMetadata(body)).toBe('Follow up with Alex tomorrow morning.');
  });

  it('returns empty string when body only contains parsed audio metadata', () => {
    const body = [
      'Watch voice note (1 segment, 12.0s total)',
      'Session: `ws_test_1`',
      '- Part 1: /v1/wearables/audio/wclip_test_1.wav (12.0s, 16000 Hz)',
    ].join('\n');

    expect(stripNoteAudioMetadata(body)).toBe('');
  });

  it('preserves malformed audio lines that were not parsed cleanly', () => {
    const body = [
      '- Part 1: /v1/wearables/audio/wclip_test_1.wav (12.0s, 16000 Hz)',
      '- Part 2: /v1/wearables/audio/bad$id.wav (5.0s, 16000 Hz)',
    ].join('\n');

    expect(stripNoteAudioMetadata(body)).toBe(
      '- Part 2: /v1/wearables/audio/bad$id.wav (5.0s, 16000 Hz)',
    );
  });
});

describe('fetchNoteAudioBlob', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it('fetches authenticated WAV blob with credentials: include', async () => {
    const blob = new Blob(['RIFF'], { type: 'audio/wav' });
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      blob: async () => blob,
    });
    vi.stubGlobal('fetch', fetchMock);

    const result = await fetchNoteAudioBlob(
      'https://core.example.com/',
      { Authorization: 'Bearer token_test_1' },
      'wclip_test_1',
    );

    expect(result).toBe(blob);
    expect(fetchMock).toHaveBeenCalledWith(
      'https://core.example.com/v1/wearables/audio/wclip_test_1.wav',
      {
        credentials: 'include',
        headers: { Authorization: 'Bearer token_test_1' },
      },
    );
  });

  it('throws on HTTP failure', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue({ ok: false, status: 404 }),
    );

    await expect(
      fetchNoteAudioBlob('https://core.example.com', {}, 'wclip_missing'),
    ).rejects.toThrow('Audio fetch failed (404)');
  });

  it('rejects invalid clip IDs before issuing fetch', async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);

    await expect(
      fetchNoteAudioBlob('https://core.example.com', {}, '../secret'),
    ).rejects.toThrow('Invalid audio clip ID');
    expect(fetchMock).not.toHaveBeenCalled();
  });
});
