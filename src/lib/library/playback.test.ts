import { describe, expect, it } from 'vitest';
import { toPlayRequest } from './playback';
import type { LibraryPlaybackRequest } from './playback';

function request(overrides: Partial<LibraryPlaybackRequest> = {}): LibraryPlaybackRequest {
  return {
    assetId: 'a1',
    url: '/v1/library/hls/tok/index.m3u8',
    title: 'The Long Book',
    author: 'A Writer',
    durationSeconds: 43440,
    startPositionSeconds: 3723.4,
    isHls: true,
    chapters: [
      {
        id: 'c1',
        chapterNo: 1,
        title: 'Opening',
        startSeconds: 0,
        endSeconds: 1800.4,
        durationSeconds: 1800.4,
      },
    ],
    ...overrides,
  };
}

describe('toPlayRequest', () => {
  it('maps library fields to the engine PlayRequest', () => {
    expect(toPlayRequest(request())).toEqual({
      url: '/v1/library/hls/tok/index.m3u8',
      mediaId: 'a1',
      title: 'The Long Book',
      artist: 'A Writer',
      durationMs: 43440000,
      startPositionMs: 3723400,
      rate: 1,
      isHls: true,
      chapters: [
        {
          title: 'Opening',
          startMs: 0,
          endMs: 1800400,
        },
      ],
    });
  });

  it('falls back to a neutral artist and no chapters', () => {
    const mapped = toPlayRequest(request({ author: null, chapters: undefined, isHls: false }));
    expect(mapped.artist).toBe('Unknown author');
    expect(mapped.chapters).toEqual([]);
    expect(mapped.isHls).toBe(false);
  });
});
