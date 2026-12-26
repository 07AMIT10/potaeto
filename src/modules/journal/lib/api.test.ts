import { describe, expect, it, vi } from 'vitest';
import { CoreClient } from '@/lib/core/client';
import { JournalApi, normalizeJournalServerSession } from './api';

const BASE = 'https://core.example';

function stubClient(payload: unknown): CoreClient {
  return {
    getBaseUrl: () => BASE,
    fetch: vi.fn(async () =>
      new Response(JSON.stringify(payload), {
        status: 200,
        headers: { 'content-type': 'application/json' },
      }),
    ),
  } as unknown as CoreClient;
}

describe('JournalApi.thumbnailUrl', () => {
  it('builds the real thumbnail endpoint URL like mediaUrl', () => {
    const api = new JournalApi(new CoreClient({ baseUrl: BASE }));
    expect(api.thumbnailUrl('j_entry1')).toBe(
      `${BASE}/v1/journal/sessions/j_entry1/thumbnail`,
    );
    expect(api.thumbnailUrl('a/b c')).toBe(
      `${BASE}/v1/journal/sessions/a%2Fb%20c/thumbnail`,
    );
    expect(api.mediaUrl('j_entry1', 0)).toBe(
      `${BASE}/v1/journal/sessions/j_entry1/media/0`,
    );
    // A minted entry ticket ticketizes the thumbnail URL like mediaUrl.
    expect(api.thumbnailUrl('j_entry1', 'tok-1')).toBe(
      `${BASE}/v1/journal/sessions/j_entry1/thumbnail?t=tok-1`,
    );
    expect(api.thumbnailUrl('j_entry1', 'a/b c')).toBe(
      `${BASE}/v1/journal/sessions/j_entry1/thumbnail?t=a%2Fb%20c`,
    );
  });

  it('attaches thumbnailUrl only when the server row carries thumb_path', async () => {
    const api = new JournalApi(
      stubClient({
        sessions: [
          { id: 'e1', thumb_path: '/srv/journal/thumbs/e1.jpg' },
          { id: 'e2', thumb_path: null },
          { id: 'e3', thumbnail_url: 'https://example.com/guess.jpg' },
        ],
      }),
    );
    const sessions = await api.listSessions();
    expect(sessions.map((s) => s.thumbnailUrl)).toEqual([
      `${BASE}/v1/journal/sessions/e1/thumbnail`,
      undefined,
      undefined,
    ]);
  });

  it('mints an entry media ticket and absolutizes its URL', async () => {
    const fetchFn = vi.fn(async () =>
      new Response(
        JSON.stringify({
          entry_id: 'e1',
          token: 'tok-1',
          url: '/v1/journal/sessions/e1/media/0?t=tok-1',
          expires_at: 999,
        }),
        { status: 200, headers: { 'content-type': 'application/json' } },
      ),
    );
    const api = new JournalApi({ getBaseUrl: () => BASE, fetch: fetchFn } as unknown as CoreClient);
    const ticket = await api.getMediaTicket('e1');
    expect(fetchFn).toHaveBeenCalledWith(
      '/v1/journal/sessions/e1/media/ticket',
      expect.objectContaining({ method: 'POST' }),
    );
    expect(ticket).toMatchObject({
      entryId: 'e1',
      token: 'tok-1',
      expiresAt: 999,
      url: `${BASE}/v1/journal/sessions/e1/media/0?t=tok-1`,
    });
    expect(api.mediaUrl('e1', 2, 'tok-1')).toBe(
      `${BASE}/v1/journal/sessions/e1/media/2?t=tok-1`,
    );
  });

  it('pure normalize never guesses a thumbnail URL from row fields', () => {
    const withThumbPath = normalizeJournalServerSession({
      id: 'e1',
      thumb_path: '/srv/journal/thumbs/e1.jpg',
    });
    expect(withThumbPath.thumbnailUrl).toBeUndefined();
    const withGuess = normalizeJournalServerSession({
      id: 'e2',
      thumbnail_url: 'https://example.com/guess.jpg',
    });
    expect(withGuess.thumbnailUrl).toBeUndefined();
  });
});
