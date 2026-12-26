'use client';

import Link from 'next/link';
import {
  formatDepthTier,
  formatGoal,
  isActivePaperStatus,
  type CalibrationVector,
  type PaperStatus,
  type PaperSummary,
} from '@/modules/papers/lib/types';

const STATUS_LABELS: Record<PaperStatus, string> = {
  queued: 'Queued',
  acquiring: 'Acquiring',
  parsing: 'Parsing',
  analyzing: 'Analyzing',
  needs_calibration: 'Needs calibration',
  compiling: 'Compiling',
  ready: 'Ready',
  failed: 'Failed',
};

const STATUS_STYLES: Record<PaperStatus, string> = {
  queued: 'bg-slate-500/10 text-slate-600 dark:text-slate-300 border-slate-500/25',
  acquiring: 'bg-sky-500/10 text-sky-700 dark:text-sky-300 border-sky-500/25',
  parsing: 'bg-cyan-500/10 text-cyan-700 dark:text-cyan-300 border-cyan-500/25',
  analyzing: 'bg-violet-500/10 text-violet-700 dark:text-violet-300 border-violet-500/25',
  needs_calibration:
    'bg-amber-500/10 text-amber-700 dark:text-amber-300 border-amber-500/25',
  compiling: 'bg-indigo-500/10 text-indigo-700 dark:text-indigo-300 border-indigo-500/25',
  ready: 'bg-emerald-500/10 text-emerald-700 dark:text-emerald-300 border-emerald-500/25',
  failed: 'bg-red-500/10 text-red-700 dark:text-red-300 border-red-500/25',
};

export function paperStatusLabel(status: PaperStatus): string {
  return STATUS_LABELS[status] ?? status;
}

export function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return '0 B';
  if (bytes < 1024) return `${Math.trunc(bytes)} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

export function formatDateTime(value: string | null | undefined): string {
  if (!value) return '';
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return value;
  try {
    return parsed.toLocaleDateString(undefined, {
      year: 'numeric',
      month: 'short',
      day: 'numeric',
    });
  } catch {
    return value;
  }
}

export function PaperStatusBadge({ status }: { status: PaperStatus }) {
  return (
    <span
      data-testid="paper-status-badge"
      className={`inline-flex shrink-0 items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-[11px] font-semibold ${STATUS_STYLES[status]}`}
    >
      {isActivePaperStatus(status) ? (
        <span
          aria-hidden="true"
          className="h-1.5 w-1.5 rounded-full bg-current motion-safe:animate-pulse motion-reduce:animate-none"
        />
      ) : null}
      {paperStatusLabel(status)}
    </span>
  );
}

export function PaperProgressBar({
  value,
  label,
  indeterminate = false,
}: {
  value: number;
  label: string;
  indeterminate?: boolean;
}) {
  const clamped = Math.max(0, Math.min(100, Number.isFinite(value) ? value : 0));
  if (indeterminate) {
    return (
      <div
        role="progressbar"
        aria-label={label}
        aria-valuetext="In progress"
        className="h-1.5 w-full overflow-hidden rounded-full bg-[var(--card-border)]"
      >
        <div className="h-full w-1/3 rounded-full bg-potato-500 motion-safe:animate-pulse motion-reduce:animate-none" />
      </div>
    );
  }
  return (
    <div
      role="progressbar"
      aria-label={label}
      aria-valuemin={0}
      aria-valuemax={100}
      aria-valuenow={Math.round(clamped)}
      className="h-1.5 w-full overflow-hidden rounded-full bg-[var(--card-border)]"
    >
      <div
        className="h-full rounded-full bg-potato-500 transition-all duration-500 motion-reduce:transition-none"
        style={{ width: `${clamped}%` }}
      />
    </div>
  );
}

const PIPELINE_STAGES: ReadonlyArray<{ id: string; label: string }> = [
  { id: 'acquiring', label: 'Acquiring' },
  { id: 'parsing', label: 'Parsing' },
  { id: 'analyzing', label: 'Analyzing' },
  { id: 'ready', label: 'Ready' },
];

function stageIndexFor(status: PaperStatus, stage?: string): number {
  const normalizedStage = (stage ?? '').toLowerCase();
  if (normalizedStage === 'acquiring' || normalizedStage === 'queued') return 0;
  if (normalizedStage === 'parsing') return 1;
  if (normalizedStage === 'analyzing') return 2;
  if (normalizedStage === 'ready' || normalizedStage === 'compiling') return 3;
  switch (status) {
    case 'queued':
    case 'acquiring':
      return 0;
    case 'parsing':
      return 1;
    case 'analyzing':
      return 2;
    case 'needs_calibration':
    case 'compiling':
    case 'ready':
      return 3;
    case 'failed':
      return 0;
    default:
      return 0;
  }
}

/**
 * Ingest pipeline progress: Acquiring -> Parsing -> Analyzing -> Ready.
 * Shows each stage's state plus the server-reported message/progress.
 */
export function PaperPipelineProgress({ paper }: { paper: PaperSummary }) {
  const failed = paper.status === 'failed';
  const currentIndex = stageIndexFor(paper.status, paper.stage);
  const completedAll = paper.status === 'ready';
  return (
    <section
      aria-label="Paper processing progress"
      className="card p-4 sm:p-5"
      data-testid="paper-pipeline-progress"
    >
      <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
        <div>
          <h2 className="text-sm font-semibold text-[var(--foreground)]">
            {failed
              ? 'Processing failed'
              : paper.status === 'needs_calibration'
                ? 'Paper is ready for calibration'
                : 'Preparing your paper'}
          </h2>
          <p className="mt-0.5 text-xs text-[var(--muted)]">
            {paper.message || paper.stage || paperStatusLabel(paper.status)}
          </p>
        </div>
        <PaperStatusBadge status={paper.status} />
      </div>

      <ol className="mb-3 grid grid-cols-4 gap-2" aria-label="Pipeline stages">
        {PIPELINE_STAGES.map((stage, index) => {
          const done = completedAll || index < currentIndex;
          const current = !completedAll && index === currentIndex;
          const stageFailed = failed && index === currentIndex;
          return (
            <li
              key={stage.id}
              aria-current={current ? 'step' : undefined}
              className="flex flex-col gap-1.5"
            >
              <span
                className={`h-1.5 rounded-full ${
                  stageFailed
                    ? 'bg-red-500'
                    : done
                      ? 'bg-potato-500'
                      : current
                        ? 'bg-potato-300 motion-safe:animate-pulse motion-reduce:animate-none'
                        : 'bg-[var(--card-border)]'
                }`}
                aria-hidden="true"
              />
              <span
                className={`text-[11px] font-medium ${
                  done || current || stageFailed
                    ? 'text-[var(--foreground)]'
                    : 'text-[var(--muted)]'
                }`}
              >
                {done && !stageFailed ? '✓ ' : ''}
                {stage.label}
              </span>
            </li>
          );
        })}
      </ol>

      <PaperProgressBar
        value={paper.progress}
        label={`${paperStatusLabel(paper.status)} progress`}
        indeterminate={!failed && paper.progress <= 0}
      />
    </section>
  );
}

/** Calibration chips reused by the viewer and compile summary. */
export function CalibrationChips({ vector }: { vector: CalibrationVector }) {
  return (
    <div className="flex flex-wrap items-center gap-1.5" data-testid="calibration-chips">
      <span className="inline-flex items-center rounded-full border border-potato-300/60 bg-potato-50 px-2.5 py-0.5 text-[11px] font-semibold text-potato-700 dark:border-potato-700/50 dark:bg-potato-900/30 dark:text-potato-300">
        {formatGoal(vector.goal)}
      </span>
      <span className="inline-flex items-center rounded-full border border-[var(--card-border)] bg-[var(--card)] px-2.5 py-0.5 text-[11px] font-semibold text-[var(--foreground)]">
        {formatDepthTier(vector.depthTier)}
      </span>
      <span className="inline-flex items-center rounded-full border border-[var(--card-border)] bg-[var(--card)] px-2.5 py-0.5 text-[11px] text-[var(--muted)]">
        {vector.quickOverride ? 'Quick override' : 'Calibrated'}
      </span>
      {vector.anchorDomains.slice(0, 4).map((domain) => (
        <span
          key={domain}
          className="inline-flex items-center rounded-full border border-[var(--card-border)] bg-[var(--card)] px-2.5 py-0.5 text-[11px] text-[var(--foreground)]"
        >
          {domain.replace(/_/g, ' ')}
        </span>
      ))}
      {vector.anchorDomains.length > 4 ? (
        <span className="text-[11px] text-[var(--muted)]">
          +{vector.anchorDomains.length - 4} more
        </span>
      ) : null}
    </div>
  );
}

const COMPILE_STAGES = [
  'Drafting explanation',
  'Mapping analogies',
  'Compiling offline HTML',
  'Running QA gate',
] as const;

/**
 * Compiling state: explanatory stages without fake precision. The stage list is
 * qualitative; when the server reports an actual progress value we also show
 * its bar.
 */
export function CompilingProgress({
  paper,
  vector,
  summary,
  onCancel,
}: {
  paper?: PaperSummary | null;
  vector?: CalibrationVector | null;
  summary?: string | null;
  onCancel?: () => void;
}) {
  const hasProgress = Boolean(paper && paper.progress > 0);
  return (
    <section
      className="card p-4 sm:p-6"
      aria-label="Building explainer"
      data-testid="compiling-progress"
    >
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h2 className="text-base font-semibold text-[var(--foreground)]">
            {vector
              ? 'Calibration complete — building your explainer…'
              : 'Building your explainer…'}
          </h2>
          <p className="mt-1 text-sm text-[var(--muted)]">
            {paper?.message ||
              'We are turning the paper and your calibration into a single offline interactive page.'}
          </p>
        </div>
        <PaperStatusBadge status="compiling" />
      </div>

      {vector ? (
        <div className="mt-3 space-y-2">
          <CalibrationChips vector={vector} />
          {summary ? <p className="text-sm text-[var(--muted)]">{summary}</p> : null}
          <div className="flex flex-wrap gap-1.5 text-[11px] text-[var(--muted)]">
            {vector.skipConcepts.length > 0 ? (
              <span>Mastered/skipped: {vector.skipConcepts.join(', ')}</span>
            ) : null}
            {vector.ioedFlags.length > 0 ? (
              <span className="text-amber-700 dark:text-amber-300">
                Confidence flags: {vector.ioedFlags.join(', ')}
              </span>
            ) : null}
            {vector.misconceptions.length > 0 ? (
              <span>Misconceptions noted: {vector.misconceptions.length}</span>
            ) : null}
          </div>
        </div>
      ) : null}

      <div className="mt-4">
        <PaperProgressBar
          value={paper?.progress ?? 0}
          label="Compiling progress"
          indeterminate={!hasProgress}
        />
      </div>

      <ul className="mt-4 grid gap-2 sm:grid-cols-2">
        {COMPILE_STAGES.map((stage, index) => (
          <li
            key={stage}
            className="flex items-center gap-2 rounded-xl border border-[var(--card-border)] bg-[var(--background)] px-3 py-2 text-xs text-[var(--foreground)]"
          >
            <span
              aria-hidden="true"
              className="h-2 w-2 rounded-full bg-potato-400 motion-safe:animate-pulse motion-reduce:animate-none"
              style={{ animationDelay: `${index * 150}ms` }}
            />
            {stage}
          </li>
        ))}
      </ul>
      <p className="mt-3 text-xs text-[var(--muted)]">
        Stages are approximate — building an explainer with figures and QA can take a minute or
        two. You can leave this page; the paper will keep processing.
      </p>

      <div className="mt-4 flex flex-wrap items-center gap-2">
        <Link href="/papers" className="btn-secondary px-4 py-2 text-xs">
          ← Back to papers
        </Link>
        {onCancel ? (
          <button type="button" className="btn-ghost px-3 py-2 text-xs" onClick={onCancel}>
            Cancel
          </button>
        ) : null}
      </div>
    </section>
  );
}
