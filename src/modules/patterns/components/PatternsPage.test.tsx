import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { CoreError } from '@/lib/core/client';
import type { AwarenessConfig, EpisodeInfo, PatternCandidate, PatternInfo } from '@/lib/core/types';
import { PatternsPageContent } from '@/modules/patterns/components/PatternsPageContent';

const mocks = vi.hoisted(() => {
  const client = {
    getAwarenessConfig: vi.fn(),
    getCandidates: vi.fn(),
    listPatterns: vi.fn(),
    getEpisodes: vi.fn(),
    getPattern: vi.fn(),
    namePattern: vi.fn(),
    updatePattern: vi.fn(),
    mergePatterns: vi.fn(),
    deletePattern: vi.fn(),
    recordPatternFeedback: vi.fn(),
  };
  return { client, core: { client, online: true as boolean } };
});

vi.mock('@/components/providers/CoreProvider', () => ({
  CoreProvider: ({ children }: { children: React.ReactNode }) => children,
  useCore: () => mocks.core,
}));

const CACHE_KEY = 'potaeto_patterns_cache';

const enabledConfig: AwarenessConfig = {
  enabled: true,
  timezone: 'Europe/Berlin',
  maxNotesPerDay: 3,
  quietHours: '22:00-08:00',
  telemetrySource: 'new',
  patternsAvailable: true,
  version: '0.1.0',
};

const candidate: PatternCandidate = {
  id: 'p1', name: null, scope: 'room', kind: 'light_step', status: 'candidate',
  confidence: 0.7, occurrenceCount: 6,
  firstSeenMs: 1_800_000_000_000, lastSeenMs: 1_800_000_000_000,
  nextExpectedMs: null,
  summary: 'Light rises around 19:40 on 11 of 14 days, stays on ~90 min',
  signature: { version: 1, variants: [] },
  schedule: { timezone: 'UTC' },
  createdBy: 'system', notes: null, updatedAt: null, strength: 'strong',
};

const known: PatternInfo = {
  ...candidate,
  id: 'p2',
  name: 'evening lights',
  status: 'named',
  confidence: 0.85,
  occurrenceCount: 9,
  summary: 'Lights come on after sunset',
};

const episode: EpisodeInfo = {
  id: 'e1',
  patternId: 'p2',
  scope: 'room',
  kind: 'light_step',
  startMs: 1_800_000_000_000,
  endMs: 1_800_000_000_000 + 60 * 60 * 1000,
  score: 0.8,
  quality: 0.9,
  signals: { light: 'rise' },
  evidence: {},
  status: 'new',
  notifiedAt: null,
};

beforeEach(() => {
  window.localStorage.clear();
  for (const fn of Object.values(mocks.client)) fn.mockReset();
  mocks.core.online = true;
  mocks.client.getAwarenessConfig.mockResolvedValue(enabledConfig);
  mocks.client.getCandidates.mockResolvedValue([]);
  mocks.client.listPatterns.mockResolvedValue([]);
  mocks.client.getEpisodes.mockResolvedValue([]);
});

afterEach(cleanup);

describe('PatternsPage', () => {
  it('shows unnamed candidates, known patterns, and recent occurrences', async () => {
    mocks.client.getCandidates.mockResolvedValue([candidate]);
    mocks.client.listPatterns.mockResolvedValue([known]);
    mocks.client.getEpisodes.mockResolvedValue([episode]);

    render(<PatternsPageContent />);

    expect(await screen.findByTestId('section-candidates')).toBeInTheDocument();
    expect(screen.getByText(/19:40/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'evening lights' })).toBeInTheDocument();
    expect(screen.getByTestId('section-known')).toBeInTheDocument();
    expect(screen.getByTestId('section-episodes')).toBeInTheDocument();
    expect(screen.getByTestId('episode-e1')).toBeInTheDocument();
  });

  it('filters to unnamed patterns only', async () => {
    mocks.client.getCandidates.mockResolvedValue([candidate]);
    mocks.client.listPatterns.mockResolvedValue([known]);
    mocks.client.getEpisodes.mockResolvedValue([episode]);

    render(<PatternsPageContent />);
    await screen.findByTestId('section-candidates');

    fireEvent.click(screen.getByRole('button', { name: 'Unnamed' }));
    expect(screen.getByTestId('section-candidates')).toBeInTheDocument();
    expect(screen.queryByTestId('section-known')).not.toBeInTheDocument();
    expect(screen.queryByTestId('section-episodes')).not.toBeInTheDocument();
  });

  it('shows the empty state before enough history exists', async () => {
    render(<PatternsPageContent />);
    expect(await screen.findByTestId('patterns-empty')).toHaveTextContent(/No patterns yet/i);
    expect(screen.getByTestId('patterns-empty')).toHaveTextContent(/usually takes a few days/i);
  });

  it('keeps the cached list and explains when offline', async () => {
    window.localStorage.setItem(
      CACHE_KEY,
      JSON.stringify({
        candidates: [],
        patterns: [known],
        episodes: [],
        savedAt: 1_800_000_000_000,
      }),
    );
    mocks.core.online = false;
    mocks.client.getCandidates.mockRejectedValue(new Error('offline'));
    mocks.client.listPatterns.mockRejectedValue(new Error('offline'));
    mocks.client.getEpisodes.mockRejectedValue(new Error('offline'));

    render(<PatternsPageContent />);

    expect(await screen.findByTestId('patterns-offline-note')).toHaveTextContent(/You're offline/i);
    expect(screen.getByRole('button', { name: 'evening lights' })).toBeInTheDocument();
    expect(screen.queryByTestId('patterns-error')).not.toBeInTheDocument();
  });

  it('shows an error with a working retry', async () => {
    mocks.client.getCandidates.mockRejectedValue(new Error('core unreachable'));
    mocks.client.listPatterns.mockRejectedValue(new Error('core unreachable'));
    mocks.client.getEpisodes.mockRejectedValue(new Error('core unreachable'));

    render(<PatternsPageContent />);

    expect(await screen.findByTestId('patterns-error')).toHaveTextContent(/core unreachable/i);

    mocks.client.getCandidates.mockResolvedValue([candidate]);
    mocks.client.listPatterns.mockResolvedValue([known]);
    mocks.client.getEpisodes.mockResolvedValue([episode]);
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));

    await waitFor(() => expect(screen.queryByTestId('patterns-error')).not.toBeInTheDocument());
    expect(await screen.findByTestId('section-candidates')).toBeInTheDocument();
  });

  it('surfaces a failed correction instead of swallowing it', async () => {
    mocks.client.getCandidates.mockResolvedValue([candidate]);
    mocks.client.namePattern.mockRejectedValue(new Error('Could not reach the core'));

    render(<PatternsPageContent />);
    await screen.findByTestId('section-candidates');

    fireEvent.change(screen.getByLabelText(/name this pattern/i), {
      target: { value: 'evening lights' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    expect(await screen.findByTestId('patterns-action-error')).toHaveTextContent(
      /Could not reach the core/i,
    );
  });

  it('names a candidate through the core client', async () => {
    mocks.client.getCandidates.mockResolvedValue([candidate]);
    mocks.client.namePattern.mockResolvedValue(known);

    render(<PatternsPageContent />);
    await screen.findByTestId('section-candidates');

    fireEvent.change(screen.getByLabelText(/name this pattern/i), {
      target: { value: 'evening lights' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    await waitFor(() =>
      expect(mocks.client.namePattern).toHaveBeenCalledWith('p1', { name: 'evening lights' }),
    );
    expect(await screen.findByTestId('patterns-action-message')).toHaveTextContent(/Pattern named/i);
  });

  it('opens the detail drawer', async () => {
    mocks.client.listPatterns.mockResolvedValue([known]);
    mocks.client.getPattern.mockResolvedValue({
      pattern: known,
      occurrences: [episode],
      whatElseChanged: [],
    });

    render(<PatternsPageContent />);
    await screen.findByTestId('section-known');

    fireEvent.click(screen.getByRole('button', { name: 'Open details' }));
    expect(await screen.findByRole('dialog', { name: 'Pattern details' })).toBeInTheDocument();
    expect(mocks.client.getPattern).toHaveBeenCalledWith('p2');
  });

  it('does not render empty sections under a hard error', async () => {
    mocks.client.getCandidates.mockRejectedValue(new Error('core unreachable'));
    mocks.client.listPatterns.mockRejectedValue(new Error('core unreachable'));
    mocks.client.getEpisodes.mockRejectedValue(new Error('core unreachable'));

    render(<PatternsPageContent />);

    expect(await screen.findByTestId('patterns-error')).toBeInTheDocument();
    expect(screen.queryByTestId('section-candidates')).not.toBeInTheDocument();
    expect(screen.queryByTestId('section-known')).not.toBeInTheDocument();
    expect(screen.queryByTestId('section-episodes')).not.toBeInTheDocument();
    expect(screen.queryByText('Needs a name')).not.toBeInTheDocument();
  });

  it('lists ignored patterns in the Ignored filter', async () => {
    const ignored: PatternInfo = { ...known, id: 'p3', name: 'old lights', status: 'ignored' };
    mocks.client.listPatterns.mockResolvedValue([ignored]);

    render(<PatternsPageContent />);
    await screen.findByTestId('section-known');

    fireEvent.click(screen.getByRole('button', { name: 'Ignored' }));
    expect(screen.getByTestId('section-ignored')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'old lights' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Restore' })).toBeInTheDocument();
    expect(screen.queryByTestId('section-known')).not.toBeInTheDocument();
    expect(screen.queryByTestId('section-episodes')).not.toBeInTheDocument();
  });

  it('names a linked candidate from the drawer with namePattern', async () => {
    const linked: EpisodeInfo = { ...episode, id: 'e2', patternId: 'p1' };
    mocks.client.getCandidates.mockResolvedValue([candidate]);
    mocks.client.getEpisodes.mockResolvedValue([linked]);
    mocks.client.getPattern.mockResolvedValue({
      pattern: candidate,
      occurrences: [linked],
      whatElseChanged: [],
    });
    mocks.client.namePattern.mockResolvedValue({ ...candidate, name: 'evening lights', status: 'named' });

    render(<PatternsPageContent />);
    await screen.findByTestId('section-episodes');

    fireEvent.click(screen.getByRole('button', { name: 'Name candidate' }));
    const dialog = await screen.findByRole('dialog', { name: 'Pattern details' });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Rename' }));
    fireEvent.change(within(dialog).getByLabelText(/new name/i), {
      target: { value: 'evening lights' },
    });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));

    await waitFor(() =>
      expect(mocks.client.namePattern).toHaveBeenCalledWith('p1', { name: 'evening lights' }),
    );
    expect(mocks.client.updatePattern).not.toHaveBeenCalled();
  });

  it('drops malformed cache entries instead of crashing', async () => {
    window.localStorage.setItem(
      CACHE_KEY,
      JSON.stringify({
        candidates: [],
        patterns: [known, null, 'junk', { id: 5 }],
        episodes: [],
        savedAt: 1_800_000_000_000,
      }),
    );
    mocks.client.getCandidates.mockRejectedValue(new Error('offline'));
    mocks.client.listPatterns.mockRejectedValue(new Error('offline'));
    mocks.client.getEpisodes.mockRejectedValue(new Error('offline'));

    render(<PatternsPageContent />);

    expect(await screen.findByTestId('patterns-offline-note')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'evening lights' })).toBeInTheDocument();
  });

  it('explains that Insights is unavailable on an older server', async () => {
    mocks.client.getAwarenessConfig.mockRejectedValue(
      new CoreError('GET /v1/awareness/config failed (404)', 404),
    );

    render(<PatternsPageContent />);

    const card = await screen.findByTestId('patterns-unavailable');
    expect(card).toHaveTextContent(/Insights isn't available on this server/i);
    expect(within(card).getByRole('link', { name: /chat/i })).toHaveAttribute('href', '/chat');
    expect(mocks.client.getCandidates).not.toHaveBeenCalled();
    expect(mocks.client.listPatterns).not.toHaveBeenCalled();
    expect(mocks.client.getEpisodes).not.toHaveBeenCalled();
  });

  it('explains that Insights is disabled without loading patterns', async () => {
    mocks.client.getAwarenessConfig.mockResolvedValue({ ...enabledConfig, enabled: false });

    render(<PatternsPageContent />);

    expect(await screen.findByTestId('patterns-disabled')).toHaveTextContent(
      /Insights is disabled on this server/i,
    );
    expect(mocks.client.getCandidates).not.toHaveBeenCalled();
    expect(mocks.client.listPatterns).not.toHaveBeenCalled();
    expect(mocks.client.getEpisodes).not.toHaveBeenCalled();
  });

  it('shows the awareness subtitle and loads patterns when enabled', async () => {
    mocks.client.getAwarenessConfig.mockResolvedValue({
      ...enabledConfig,
      maxNotesPerDay: 4,
    });
    mocks.client.getCandidates.mockResolvedValue([candidate]);
    mocks.client.listPatterns.mockResolvedValue([known]);
    mocks.client.getEpisodes.mockResolvedValue([episode]);

    render(<PatternsPageContent />);

    expect(await screen.findByTestId('section-candidates')).toBeInTheDocument();
    const subtitle = screen.getByTestId('awareness-subtitle');
    expect(subtitle).toHaveTextContent(/Europe\/Berlin/);
    expect(subtitle).toHaveTextContent(/4 notes\/day/);
    expect(subtitle).toHaveTextContent(/quiet 22:00–08:00/);
    expect(mocks.client.getAwarenessConfig).toHaveBeenCalledTimes(1);
  });
});
