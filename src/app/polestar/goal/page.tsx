'use client';

import { Suspense, useCallback, useEffect, useMemo, useState } from 'react';
import Link from 'next/link';
import { useSearchParams } from 'next/navigation';
import { CoreProvider, useCore } from '@/components/providers/CoreProvider';
import { JourneyTimeline } from '@/modules/polestar/components/JourneyTimeline';
import { ProgressComposer } from '@/modules/polestar/components/ProgressComposer';
import { RelatedNotes } from '@/modules/polestar/components/RelatedNotes';
import { NotesApi } from '@/modules/notes';
import type { Note } from '@/modules/notes';
import { PolestarApi } from '@/modules/polestar/lib/api';
import {
  formatDate,
  formatDaysRemaining,
  formatProgress,
  horizonLabel,
  milestoneStatusLabel,
  progressFraction,
  statusLabel,
} from '@/modules/polestar/lib/format';
import type { GoalDetail, ProgressInput } from '@/modules/polestar/lib/types';

function GoalDetailView() {
  const searchParams = useSearchParams();
  const goalId = searchParams?.get('id') ?? '';
  const { client, booted, online, agent } = useCore();
  const api = useMemo(() => new PolestarApi(client), [client]);
  const notesApi = useMemo(() => new NotesApi(client), [client]);

  const [detail, setDetail] = useState<GoalDetail | null>(null);
  const [relatedNotes, setRelatedNotes] = useState<Note[]>([]);
  const [loading, setLoading] = useState(Boolean(goalId));
  const [error, setError] = useState<string | null>(null);
  const [showProgress, setShowProgress] = useState(false);
  const [busy, setBusy] = useState(false);
  const [composerError, setComposerError] = useState<string | null>(null);

  const load = useCallback(async () => {
    if (!goalId) {
      setLoading(false);
      setDetail(null);
      setRelatedNotes([]);
      return;
    }
    setLoading(true);
    setError(null);
    try {
      const [nextDetail, noteList] = await Promise.all([
        api.getGoal(goalId),
        notesApi
          .list({ anchorType: 'goal', anchorId: goalId, status: 'all', limit: 20 })
          .catch(() => ({ notes: [] as Note[] })),
      ]);
      setDetail(nextDetail);
      setRelatedNotes(noteList.notes);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to load this goal');
    } finally {
      setLoading(false);
    }
  }, [api, goalId, notesApi]);

  useEffect(() => {
    if (agent) void load();
  }, [agent, load]);

  useEffect(() => {
    if (detail?.goal.title) {
      document.title = `${detail.goal.title} · Polestar`;
    }
  }, [detail?.goal.title]);

  async function saveProgress(input: ProgressInput) {
    if (!goalId) return;
    setBusy(true);
    setComposerError(null);
    try {
      await api.logProgress(goalId, input);
      setShowProgress(false);
      await load();
    } catch (err) {
      setComposerError(err instanceof Error ? err.message : 'Could not save progress');
    } finally {
      setBusy(false);
    }
  }

  async function completeMilestone(milestoneId: string) {
    setBusy(true);
    setComposerError(null);
    try {
      await api.completeMilestone(milestoneId);
      await load();
    } catch (err) {
      setComposerError(
        err instanceof Error ? err.message : 'Could not complete the milestone',
      );
    } finally {
      setBusy(false);
    }
  }

  if (!booted) {
    return (
      <main className="min-h-screen flex flex-col items-center justify-center px-6">
        <div className="flex gap-1.5">
          <span className="typing-dot" />
          <span className="typing-dot" style={{ animationDelay: '150ms' }} />
          <span className="typing-dot" style={{ animationDelay: '300ms' }} />
        </div>
      </main>
    );
  }

  if (!agent) {
    return (
      <main className="min-h-screen flex flex-col items-center justify-center px-6 text-center">
        <span className="text-5xl mb-4" aria-hidden>
          🥔
        </span>
        <h1 className="text-2xl font-bold text-potato-600">
          {online ? 'Device not paired' : "You're offline"}
        </h1>
        <p className="mt-2 max-w-sm text-[var(--muted)]">
          {online
            ? 'Pair this device to open this goal and its milestones.'
            : 'Reconnect to inspect this goal.'}
        </p>
        <Link href="/pair" className="btn-primary mt-6 px-6 py-3">
          Pair this device
        </Link>
      </main>
    );
  }

  return (
    <main className="min-h-screen flex flex-col max-w-3xl mx-auto w-full px-3 sm:px-6 py-4 sm:py-6 pt-safe pb-safe">
      <nav className="flex items-center justify-between gap-3 pb-4 sm:pb-6 border-b border-[var(--card-border)] mb-4 sm:mb-6">
        <div className="flex min-w-0 items-center gap-2">
          <Link
            href="/"
            className="text-xl font-bold text-potato-600 hover:opacity-80 transition-opacity"
          >
            Potaeto
          </Link>
          <span className="text-[var(--muted)]">/</span>
          <Link
            href="/polestar"
            className="text-sm font-semibold text-[var(--muted)] hover:text-potato-600"
          >
            Polestar
          </Link>
        </div>
        <Link href="/polestar" className="btn-secondary text-xs px-3 py-1.5">
          ← All goals
        </Link>
      </nav>

      {!goalId ? (
        <div className="card p-6 text-center">
          <p className="text-sm text-[var(--muted)]">
            No goal selected. Open one from the Polestar list.
          </p>
          <Link href="/polestar" className="btn-primary mt-3 px-4 py-2 text-sm">
            Browse goals
          </Link>
        </div>
      ) : loading ? (
        <div className="flex flex-1 items-center justify-center py-16" aria-label="Loading goal">
          <div className="flex gap-1.5">
            <span className="typing-dot" />
            <span className="typing-dot" style={{ animationDelay: '150ms' }} />
            <span className="typing-dot" style={{ animationDelay: '300ms' }} />
          </div>
        </div>
      ) : error || !detail ? (
        <div role="alert" className="card p-6 text-center">
          <p className="text-sm text-red-600">{error ?? 'Goal not found'}</p>
          <button
            type="button"
            className="btn-secondary mt-3 px-4 py-2 text-sm"
            onClick={() => void load()}
          >
            Try again
          </button>
        </div>
      ) : (
        <div className="space-y-5">
          <header className="card p-5">
            <div className="flex flex-wrap items-start justify-between gap-3">
              <div className="min-w-0">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="rounded-full bg-potato-500/10 px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-potato-600">
                    {horizonLabel(detail.goal.horizon)}
                  </span>
                  <span
                    className={`rounded-full px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide ${
                      detail.goal.status === 'achieved'
                        ? 'bg-emerald-500/10 text-emerald-700'
                        : 'bg-sky-500/10 text-sky-700'
                    }`}
                  >
                    {statusLabel(detail.goal.status)}
                  </span>
                </div>
                <h1 className="mt-2 text-2xl font-bold tracking-tight text-[var(--foreground)]">
                  {detail.goal.title}
                </h1>
                {detail.goal.why && (
                  <p className="mt-1 text-sm text-[var(--muted)]">{detail.goal.why}</p>
                )}
              </div>
              <div className="text-right text-xs text-[var(--muted)]">
                <div>{formatDate(detail.goal.targetDate)}</div>
                <div
                  className={
                    detail.summary.daysRemaining !== null &&
                    detail.summary.daysRemaining < 0
                      ? 'font-medium text-red-600'
                      : ''
                  }
                >
                  {formatDaysRemaining(detail.summary.daysRemaining)}
                </div>
              </div>
            </div>

            <div className="mt-4">
              <div className="mb-1 flex items-center justify-between text-xs text-[var(--muted)]">
                <span>
                  {detail.summary.milestoneDone}/{detail.summary.milestoneTotal}{' '}
                  milestones
                </span>
                <span className="font-semibold text-potato-600">
                  {formatProgress(detail.summary.progressPct)}
                </span>
              </div>
              <div
                className="h-2 overflow-hidden rounded-full bg-[var(--card-border)]"
                role="progressbar"
                aria-label={`Progress for ${detail.goal.title}`}
                aria-valuemin={0}
                aria-valuemax={100}
                aria-valuenow={Math.round(detail.summary.progressPct)}
              >
                <div
                  className="h-full rounded-full bg-potato-500"
                  style={{
                    width: `${progressFraction(detail.summary.progressPct) * 100}%`,
                  }}
                />
              </div>
            </div>

            <div className="mt-4 flex flex-wrap gap-2">
              <button
                type="button"
                className="btn-primary px-4 py-2 text-sm"
                onClick={() => {
                  setComposerError(null);
                  setShowProgress((open) => !open);
                }}
              >
                Log progress
              </button>
              <Link href="/polestar" className="btn-secondary px-4 py-2 text-sm">
                Back to plan
              </Link>
            </div>

            {showProgress && (
              <div className="mt-4">
                <ProgressComposer
                  goal={detail.goal}
                  milestones={detail.milestones}
                  onSubmit={(input) => void saveProgress(input)}
                  onCancel={() => setShowProgress(false)}
                  busy={busy}
                  error={composerError}
                />
              </div>
            )}
          </header>

          <section aria-label="Milestones" className="card p-5">
            <h2 className="text-sm font-bold tracking-tight text-[var(--foreground)]">
              Milestones
            </h2>
            {detail.milestones.length === 0 ? (
              <p className="mt-2 text-sm text-[var(--muted)]">
                No milestones yet. Ask Potaeto to add the first small step.
              </p>
            ) : (
              <ul className="mt-3 divide-y divide-[var(--card-border)]">
                {detail.milestones.map((milestone) => (
                  <li
                    key={milestone.id}
                    className="flex flex-wrap items-center justify-between gap-2 py-2.5"
                  >
                    <div className="min-w-0">
                      <p
                        className={`text-sm font-medium ${
                          milestone.status === 'done'
                            ? 'text-[var(--muted)] line-through'
                            : 'text-[var(--foreground)]'
                        }`}
                      >
                        {milestone.title}
                      </p>
                      <p className="text-[11px] text-[var(--muted)]">
                        {formatDate(milestone.dueDate)} · weight{' '}
                        {milestone.weight.toLocaleString()} ·{' '}
                        {milestoneStatusLabel(milestone.status)}
                      </p>
                    </div>
                    {milestone.status === 'pending' && (
                      <button
                        type="button"
                        className="btn-secondary px-3 py-1.5 text-xs"
                        onClick={() => void completeMilestone(milestone.id)}
                        disabled={busy}
                      >
                        Mark done
                      </button>
                    )}
                  </li>
                ))}
              </ul>
            )}
          </section>

          <section aria-label="Progress events" className="space-y-3">
            <h2 className="text-sm font-bold tracking-tight text-[var(--foreground)]">
              Journey
            </h2>
            <JourneyTimeline events={detail.events} goals={[detail.summary]} />
          </section>

          <RelatedNotes notes={relatedNotes} />
        </div>
      )}
    </main>
  );
}

function GoalDetailFallback() {
  return (
    <main className="min-h-screen flex flex-col items-center justify-center px-6">
      <div className="flex gap-1.5">
        <span className="typing-dot" />
        <span className="typing-dot" style={{ animationDelay: '150ms' }} />
        <span className="typing-dot" style={{ animationDelay: '300ms' }} />
      </div>
      <span className="sr-only">Loading goal…</span>
    </main>
  );
}

export default function GoalDetailPage() {
  return (
    <CoreProvider>
      <Suspense fallback={<GoalDetailFallback />}>
        <GoalDetailView />
      </Suspense>
    </CoreProvider>
  );
}
