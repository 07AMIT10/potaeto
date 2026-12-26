'use client';

import { useCallback, useEffect, useMemo, useState } from 'react';
import Link from 'next/link';
import { CoreProvider, useCore } from '@/components/providers/CoreProvider';
import { GoalCard } from '@/modules/polestar/components/GoalCard';
import { GoalComposer } from '@/modules/polestar/components/GoalComposer';
import { JourneyTimeline } from '@/modules/polestar/components/JourneyTimeline';
import { NorthStarCard } from '@/modules/polestar/components/NorthStarCard';
import { PlanTimeline } from '@/modules/polestar/components/PlanTimeline';
import { ProgressComposer } from '@/modules/polestar/components/ProgressComposer';
import { PolestarApi } from '@/modules/polestar/lib/api';
import type {
  GoalInput,
  GoalSummary,
  ProgressInput,
  Timeline,
} from '@/modules/polestar/lib/types';

const EMPTY_TIMELINE: Timeline = { goals: [], milestones: [], events: [] };

type Tab = 'goals' | 'plan' | 'journey';

const TABS: Array<{ id: Tab; label: string }> = [
  { id: 'goals', label: 'Goals' },
  { id: 'plan', label: 'Plan' },
  { id: 'journey', label: 'Journey' },
];

function PolestarPageContent() {
  const { client, booted, online, agent } = useCore();
  const api = useMemo(() => new PolestarApi(client), [client]);

  const [tab, setTab] = useState<Tab>('goals');
  const [timeline, setTimeline] = useState<Timeline>(EMPTY_TIMELINE);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [showComposer, setShowComposer] = useState(false);
  const [progressGoal, setProgressGoal] = useState<GoalSummary | null>(null);
  const [busy, setBusy] = useState(false);
  const [composerError, setComposerError] = useState<string | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      setTimeline(await api.getTimeline());
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to load Polestar');
    } finally {
      setLoading(false);
    }
  }, [api]);

  useEffect(() => {
    if (agent) void load();
  }, [agent, load]);

  async function createGoal(input: GoalInput) {
    setBusy(true);
    setComposerError(null);
    try {
      await api.createGoal(input);
      setShowComposer(false);
      await load();
    } catch (err) {
      setComposerError(err instanceof Error ? err.message : 'Could not create the goal');
    } finally {
      setBusy(false);
    }
  }

  async function saveProgress(goal: GoalSummary, input: ProgressInput) {
    setBusy(true);
    setComposerError(null);
    try {
      await api.logProgress(goal.id, input);
      setProgressGoal(null);
      await load();
    } catch (err) {
      setComposerError(err instanceof Error ? err.message : 'Could not save progress');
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
            ? 'Pair this device with Potaeto to set goals and review your journey.'
            : 'Reconnect to review your goals and progress.'}
        </p>
        <div className="mt-6 flex flex-col items-center gap-3">
          <Link href="/pair" className="btn-primary px-6 py-3">
            Pair this device
          </Link>
          <Link href="/" className="btn-secondary px-6 py-3">
            Back home
          </Link>
        </div>
      </main>
    );
  }

  return (
    <main className="min-h-screen flex flex-col max-w-5xl mx-auto w-full px-3 sm:px-6 py-4 sm:py-6 pt-safe pb-safe">
      <nav className="flex items-center justify-between gap-3 pb-4 sm:pb-6 border-b border-[var(--card-border)] mb-4 sm:mb-6">
        <div className="flex min-w-0 items-center gap-2">
          <Link
            href="/"
            className="text-xl font-bold text-potato-600 hover:opacity-80 transition-opacity"
          >
            Potaeto
          </Link>
          <span className="text-[var(--muted)]">/</span>
          <span className="truncate text-sm font-semibold text-[var(--foreground)]">
            Polestar
          </span>
        </div>
        <div className="flex items-center gap-2">
          <Link href="/chat" className="btn-secondary text-xs px-3 py-1.5">
            💬 Open Chat
          </Link>
          <button
            type="button"
            className="btn-primary text-xs px-3 py-1.5"
            onClick={() => {
              setComposerError(null);
              setShowComposer((open) => !open);
            }}
          >
            New goal
          </button>
        </div>
      </nav>

      <section className="mb-5 flex flex-col gap-2 sm:flex-row sm:items-end sm:justify-between">
        <div>
          <h1 className="text-2xl font-bold tracking-tight text-[var(--foreground)]">
            Polestar
          </h1>
          <p className="text-sm text-[var(--muted)]">
            A small set of goals, the why behind them, and the honest road there.
          </p>
        </div>
      </section>

      {showComposer && (
        <div className="mb-5">
          <GoalComposer
            onSubmit={(input) => void createGoal(input)}
            onCancel={() => setShowComposer(false)}
            parents={timeline.goals}
            busy={busy}
            error={composerError}
          />
        </div>
      )}

      {progressGoal && (
        <div className="mb-5">
          <ProgressComposer
            goal={progressGoal}
            milestones={timeline.milestones.filter(
              (milestone) => milestone.goalId === progressGoal.id,
            )}
            onSubmit={(input) => void saveProgress(progressGoal, input)}
            onCancel={() => setProgressGoal(null)}
            busy={busy}
            error={composerError}
          />
        </div>
      )}

      <div
        role="tablist"
        aria-label="Polestar views"
        className="mb-4 flex gap-1 rounded-xl border border-[var(--card-border)] bg-[var(--card)] p-1"
      >
        {TABS.map((entry) => (
          <button
            key={entry.id}
            type="button"
            role="tab"
            aria-selected={tab === entry.id}
            onClick={() => setTab(entry.id)}
            className={`flex-1 rounded-lg px-3 py-1.5 text-sm font-semibold transition-colors ${
              tab === entry.id
                ? 'bg-potato-500 text-white'
                : 'text-[var(--muted)] hover:text-potato-600'
            }`}
          >
            {entry.label}
          </button>
        ))}
      </div>

      {error && (
        <div
          role="alert"
          className="card mb-4 flex items-center justify-between gap-3 p-4 text-sm text-red-600"
        >
          <span>{error}</span>
          <button
            type="button"
            className="btn-secondary text-xs px-3 py-1.5"
            onClick={() => void load()}
          >
            Try again
          </button>
        </div>
      )}

      {loading ? (
        <div className="flex flex-1 items-center justify-center py-16" aria-label="Loading Polestar">
          <div className="flex gap-1.5">
            <span className="typing-dot" />
            <span className="typing-dot" style={{ animationDelay: '150ms' }} />
            <span className="typing-dot" style={{ animationDelay: '300ms' }} />
          </div>
        </div>
      ) : (
        <>
          {tab === 'goals' && (
            <section aria-label="Goals" className="space-y-4">
              <NorthStarCard goals={timeline.goals} />
              {timeline.goals.length === 0 ? (
                <div className="card p-6 text-center">
                  <p className="text-sm text-[var(--muted)]">
                    Polestar is empty. Start with one goal you actually care about.
                  </p>
                  <button
                    type="button"
                    className="btn-primary mt-3 px-4 py-2 text-sm"
                    onClick={() => setShowComposer(true)}
                  >
                    Create your first goal
                  </button>
                </div>
              ) : (
                <div className="grid gap-3 sm:grid-cols-2">
                  {timeline.goals.map((goal) => (
                    <GoalCard
                      key={goal.id}
                      goal={goal}
                      onLogProgress={(selected) => {
                        setComposerError(null);
                        setProgressGoal(selected);
                      }}
                    />
                  ))}
                </div>
              )}
            </section>
          )}
          {tab === 'plan' && (
            <PlanTimeline
              goals={timeline.goals}
              milestones={timeline.milestones}
            />
          )}
          {tab === 'journey' && (
            <JourneyTimeline
              events={timeline.events}
              goals={timeline.goals}
            />
          )}
        </>
      )}
    </main>
  );
}

export default function PolestarPage() {
  return (
    <CoreProvider>
      <PolestarPageContent />
    </CoreProvider>
  );
}
