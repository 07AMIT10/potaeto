import { describe, expect, it } from 'vitest';
import { toPlayRequest } from './playback';
import type { LibraryPlaybackRequest } from './playback';

function request(overrides: Partial<LibraryPlaybackRequest> = {}): LibraryPlaybackRequest {
  return {
    assetId: 'a1',
    workId: 'w1',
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
        assetId: 'a1',
      },
      {
        id: 'c2',
        chapterNo: 2,
        title: 'Middle',
        startSeconds: 0,
        endSeconds: 1923,
        durationSeconds: 1923,
        assetId: 'a2',
      },
    ],
    ...overrides,
  };
}

describe('toPlayRequest', () => {
  it('maps library fields and per-chapter assets to the engine PlayRequest', () => {
    expect(toPlayRequest(request())).toEqual({
      url: '/v1/library/hls/tok/index.m3u8',
      mediaId: 'a1',
      assetId: 'a1',
      workId: 'w1',
      title: 'The Long Book',
      artist: 'A Writer',
      durationMs: 43440000,
      startPositionMs: 3723400,
      rate: 1,
      isHls: true,
      chapters: [
        {
          id: 'c1',
          title: 'Opening',
          startMs: 0,
          endMs: 1800400,
          assetId: 'a1',
        },
        {
          id: 'c2',
          title: 'Middle',
          startMs: 0,
          endMs: 1923000,
          assetId: 'a2',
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

  it('keeps null chapter assets for single-file books', () => {
    const mapped = toPlayRequest(
      request({
        workId: undefined,
        chapters: [
          {
            id: 'c1',
            chapterNo: 1,
            title: 'Only',
            startSeconds: 0,
            endSeconds: 600,
            durationSeconds: 600,
            assetId: null,
          },
        ],
      }),
    );
    expect(mapped.chapters[0].assetId).toBeNull();
    expect(mapped.workId).toBeUndefined();
  });
});
