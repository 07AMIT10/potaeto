import { afterEach, describe, expect, it, vi } from 'vitest';
import { CoreClient, CoreError } from './client';

function mockFetch(body: unknown) {
  return vi.fn().mockResolvedValue({
    ok: true, status: 200, json: async () => body, text: async () => JSON.stringify(body),
  });
}

const wirePattern = {
  id: 'p1',
  name: 'evening lights',
  scope: 'room',
  kind: 'light_step',
  status: 'named',
  confidence: 0.8,
  occurrence_count: 6,
  first_seen_ms: 1,
  last_seen_ms: 2,
  next_expected_ms: 3,
  summary: 'Light rises around 19:40',
  signature: '{"timeOfDay":"19:40","durationMin":90}',
  schedule: { cadence: 'daily' },
  created_by: 'user',
  notes: null,
  updated_at: '2026-12-01T00:00:00Z',
};

const wireEpisode = {
  id: 'e1',
  pattern_id: 'p1',
  scope: 'room',
  kind: 'light_step',
  start_ms: 10,
  end_ms: 20,
  score: 0.9,
  quality: 0.8,
  signals: { light: 1 },
  evidence: { buckets: 3 },
  status: 'new',
  notified_at: null,
};

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('CoreClient patterns', () => {
  it('lists patterns with filters', async () => {
    const fetch = mockFetch({ patterns: [] });
    vi.stubGlobal('fetch', fetch);
    const client = new CoreClient({ baseUrl: '' });
    await client.listPatterns({ scope: 'room', status: 'candidate' });
    expect(fetch.mock.calls[0][0]).toContain('/v1/patterns?scope=room&status=candidate');
  });

  it('names a pattern', async () => {
    const fetch = mockFetch({ id: 'p1', name: 'evening lights' });
    vi.stubGlobal('fetch', fetch);
    const client = new CoreClient({ baseUrl: '' });
    const result = await client.namePattern('p1', { name: 'evening lights' });
    expect(result.name).toBe('evening lights');
    expect(fetch.mock.calls[0][0]).toBe('/v1/patterns/p1/name');
    expect(fetch.mock.calls[0][1].method).toBe('POST');
  });

  it('converts pattern wire fields to camelCase', async () => {
    vi.stubGlobal('fetch', mockFetch({ patterns: [wirePattern] }));
    const client = new CoreClient({ baseUrl: '' });
    const [pattern] = await client.listPatterns();

    expect(pattern).toMatchObject({
      id: 'p1',
      name: 'evening lights',
      occurrenceCount: 6,
      firstSeenMs: 1,
      lastSeenMs: 2,
      nextExpectedMs: 3,
      createdBy: 'user',
      updatedAt: '2026-12-01T00:00:00Z',
      signature: { timeOfDay: '19:40', durationMin: 90 },
      schedule: { cadence: 'daily' },
    });
    expect('occurrence_count' in pattern).toBe(false);
  });

  it('lists candidates with a strength rating', async () => {
    const fetch = mockFetch({
      candidates: [{ ...wirePattern, id: 'p2', status: 'candidate', confidence: 0.6 }],
    });
    vi.stubGlobal('fetch', fetch);
    const client = new CoreClient({ baseUrl: '' });
    const [candidate] = await client.getCandidates();

    expect(fetch.mock.calls[0][0]).toBe('/v1/patterns/candidates');
    expect(candidate.strength).toBe('moderate');
    expect(candidate.summary).toBe('Light rises around 19:40');
  });

  it('fetches pattern detail with occurrences and what else changed', async () => {
    vi.stubGlobal(
      'fetch',
      mockFetch({
        pattern: wirePattern,
        occurrences: [wireEpisode],
        what_else_changed: [{ metric: 'humidity', delta: -4.2, window: '1h' }],
      }),
    );
    const client = new CoreClient({ baseUrl: '' });
    const detail = await client.getPattern('p1');

    expect(detail.pattern.id).toBe('p1');
    expect(detail.occurrences[0]).toMatchObject({
      id: 'e1',
      patternId: 'p1',
      startMs: 10,
      endMs: 20,
      notifiedAt: null,
    });
    expect(detail.whatElseChanged).toEqual([
      { metric: 'humidity', delta: -4.2, window: '1h' },
    ]);
  });

  it('throws a CoreError when the detail response has no pattern', async () => {
    vi.stubGlobal('fetch', mockFetch({ pattern: null }));
    const client = new CoreClient({ baseUrl: '' });

    const error: unknown = await client.getPattern('p1').catch((err: unknown) => err);
    expect(error).toBeInstanceOf(CoreError);
    expect((error as Error).message).toBe('/v1/patterns/p1 returned no pattern');
  });

  it('patches only the fields that were provided', async () => {
    const fetch = mockFetch(wirePattern);
    vi.stubGlobal('fetch', fetch);
    const client = new CoreClient({ baseUrl: '' });
    await client.updatePattern('p1', { status: 'paused' });

    expect(fetch.mock.calls[0][0]).toBe('/v1/patterns/p1');
    expect(fetch.mock.calls[0][1].method).toBe('PATCH');
    expect(JSON.parse(fetch.mock.calls[0][1].body)).toEqual({ status: 'paused' });
  });

  it('merges two patterns into the primary', async () => {
    const fetch = mockFetch(wirePattern);
    vi.stubGlobal('fetch', fetch);
    const client = new CoreClient({ baseUrl: '' });
    await client.mergePatterns('p1', 'p2');

    expect(fetch.mock.calls[0][0]).toBe('/v1/patterns/p1/merge');
    expect(JSON.parse(fetch.mock.calls[0][1].body)).toEqual({ other_id: 'p2' });
  });

  it('deletes a pattern and tolerates a bodyless response', async () => {
    const fetch = vi.fn().mockResolvedValue({ ok: true, status: 204 });
    vi.stubGlobal('fetch', fetch);
    const client = new CoreClient({ baseUrl: '' });

    await expect(client.deletePattern('p 1')).resolves.toBeUndefined();
    expect(fetch.mock.calls[0][0]).toBe('/v1/patterns/p%201');
    expect(fetch.mock.calls[0][1].method).toBe('DELETE');
  });

  it('records feedback on one occurrence', async () => {
    const fetch = mockFetch({ ...wireEpisode, status: 'confirmed' });
    vi.stubGlobal('fetch', fetch);
    const client = new CoreClient({ baseUrl: '' });
    const episode = await client.recordPatternFeedback('p1', 'e1', 'confirmed');

    expect(episode.status).toBe('confirmed');
    expect(fetch.mock.calls[0][0]).toBe('/v1/patterns/p1/occurrences/e1/feedback');
    expect(JSON.parse(fetch.mock.calls[0][1].body)).toEqual({ verdict: 'confirmed' });
  });

  it('lists episodes with since and limit', async () => {
    const fetch = mockFetch({ episodes: [wireEpisode] });
    vi.stubGlobal('fetch', fetch);
    const client = new CoreClient({ baseUrl: '' });
    const episodes = await client.getEpisodes({ since: 100, limit: 25 });

    expect(episodes[0]?.id).toBe('e1');
    expect(fetch.mock.calls[0][0]).toBe('/v1/episodes?since=100&limit=25');
  });

  it('fetches the awareness context for a window', async () => {
    const fetch = mockFetch({
      room: { temperature: 21 },
      host: { cpu_pct: 12 },
      episodes: [wireEpisode],
      patterns: [wirePattern],
      alerts: [{ field: 'temperature', message: 'hot', level: 'warning', triggered_at: '2026-12-01T00:00:00Z', active: true }],
      data_quality: { coverage: 0.97, gaps: [] },
      generated_at: '2026-12-01T00:00:00Z',
    });
    vi.stubGlobal('fetch', fetch);
    const client = new CoreClient({ baseUrl: '' });
    const context = await client.getAwarenessContext('24h');

    expect(fetch.mock.calls[0][0]).toBe('/v1/awareness/context?window=24h');
    expect(context.generatedAt).toBe('2026-12-01T00:00:00Z');
    expect(context.dataQuality).toEqual({ coverage: 0.97, gaps: [] });
    expect(context.episodes[0]?.patternId).toBe('p1');
    expect(context.patterns[0]?.occurrenceCount).toBe(6);
    expect(context.alerts[0]).toMatchObject({ field: 'temperature', message: 'hot' });
    expect('data_quality' in context).toBe(false);
  });

  it('fetches the awareness config and camelCases its fields', async () => {
    const fetch = mockFetch({
      enabled: true,
      timezone: 'Europe/Berlin',
      max_notes_per_day: 4,
      quiet_hours: '22:00-08:00',
      telemetry_source: 'new',
      patterns_available: true,
      version: '1.2.3',
    });
    vi.stubGlobal('fetch', fetch);
    const client = new CoreClient({ baseUrl: '' });
    const config = await client.getAwarenessConfig();

    expect(fetch.mock.calls[0][0]).toBe('/v1/awareness/config');
    expect(config).toEqual({
      enabled: true,
      timezone: 'Europe/Berlin',
      maxNotesPerDay: 4,
      quietHours: '22:00-08:00',
      telemetrySource: 'new',
      patternsAvailable: true,
      version: '1.2.3',
    });
    expect('max_notes_per_day' in config).toBe(false);
  });
});
