'use client';

import Link from 'next/link';
import type { PaperSummary } from '@/modules/papers/lib/types';
import {
  formatDateTime,
  PaperProgressBar,
  PaperStatusBadge,
  paperStatusLabel,
} from './PaperStatus';

export interface PaperListProps {
  papers: PaperSummary[];
  onRetry: (paper: PaperSummary) => void | Promise<void>;
  retryingId?: string | null;
}

function displayTitle(paper: PaperSummary): string {
  return paper.title.trim() || paper.sourceRef.trim() || 'Untitled paper';
}

function sourceLabel(paper: PaperSummary): string {
  const kind = paper.sourceKind.trim();
  const ref = paper.sourceRef.trim();
  if (kind && ref) return `${kind} · ${ref}`;
  return kind || ref || 'paper';
}

function formatQualityTier(tier: string): string {
  return tier.replace(/[_-]+/g, ' ').trim();
}

function primaryAction(paper: PaperSummary): { label: string; href: string } | null {
  const href = `/papers/view?id=${encodeURIComponent(paper.id)}`;
  if (paper.status === 'needs_calibration') {
    return {
      label: paper.explainerReady ? 'Open explainer' : 'Calibrate & Explain',
      href,
    };
  }
  if (paper.status === 'ready') {
    return {
      label: paper.explainerReady ? 'Open explainer' : 'View',
      href,
    };
  }
  return null;
}

function QualityAndWarningBadges({ paper }: { paper: PaperSummary }) {
  const warningCount = paper.warnings?.length ?? 0;
  if (!paper.qualityTier && warningCount === 0) return null;
  return (
    <>
      {paper.qualityTier ? (
        <span
          className="inline-flex items-center rounded-full border border-[var(--card-border)] bg-[var(--background)] px-2 py-0.5 text-[10px] font-medium capitalize text-[var(--muted)]"
          title={`Extraction quality: ${formatQualityTier(paper.qualityTier)}`}
        >
          {formatQualityTier(paper.qualityTier)}
        </span>
      ) : null}
      {warningCount > 0 ? (
        <span
          className="inline-flex items-center gap-1 rounded-full border border-amber-500/30 bg-amber-500/10 px-2 py-0.5 text-[10px] font-medium text-amber-800 dark:text-amber-200"
          title={paper.warnings?.join(' • ')}
        >
          <span aria-hidden="true">!</span>
          {warningCount} {warningCount === 1 ? 'warning' : 'warnings'}
        </span>
      ) : null}
    </>
  );
}

export function PaperList({ papers, onRetry, retryingId = null }: PaperListProps) {
  if (papers.length === 0) {
    return (
      <section className="card p-6 text-center sm:p-8" data-testid="papers-empty-state">
        <span className="mb-2 block text-3xl" aria-hidden="true">
          📄
        </span>
        <h2 className="text-base font-semibold text-[var(--foreground)]">No papers yet</h2>
        <p className="mx-auto mt-1 max-w-md text-sm text-[var(--muted)]">
          Paste an arXiv ID or URL, a DOI, or upload a PDF above. Potaeto parses the paper and
          turns it into an adaptive interactive explainer.
        </p>
        <p className="mt-3 text-xs text-[var(--muted)]">
          Try <span className="font-mono text-[var(--foreground)]">1706.03762</span> or{' '}
          <span className="font-mono text-[var(--foreground)]">10.1038/nature14539</span>.
        </p>
      </section>
    );
  }

  return (
    <ul className="space-y-3" aria-label="Research papers" data-testid="papers-list">
      {papers.map((paper) => {
        const title = displayTitle(paper);
        const href = `/papers/view?id=${encodeURIComponent(paper.id)}`;
        const action = primaryAction(paper);
        const active = !['ready', 'needs_calibration', 'failed'].includes(paper.status);
        const stageMessage = paper.message || paper.stage;

        if (active && paper.id) {
          return (
            <li key={paper.id || `${title}-${paper.sourceRef}`}>
              <Link
                href={href}
                aria-label={`View progress: ${title}`}
                className="card block p-4 transition-all hover:border-potato-300 hover:shadow-md focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-potato-400 focus-visible:ring-offset-2 focus-visible:ring-offset-[var(--background)] sm:p-5"
              >
                <div className="flex flex-wrap items-start justify-between gap-2">
                  <div className="min-w-0 flex-1">
                    <h2
                      title={title}
                      className="truncate text-base font-semibold text-[var(--foreground)]"
                    >
                      {title}
                    </h2>
                    {paper.authors.length > 0 ? (
                      <p
                        className="mt-0.5 truncate text-xs text-[var(--muted)]"
                        title={paper.authors.join(', ')}
                      >
                        {paper.authors.join(', ')}
                      </p>
                    ) : null}
                    <div className="mt-1.5 flex flex-wrap items-center gap-x-2 gap-y-1 text-[11px] text-[var(--muted)]">
                      <span className="inline-flex max-w-full items-center truncate rounded-full border border-[var(--card-border)] bg-[var(--background)] px-2 py-0.5 font-mono">
                        {sourceLabel(paper)}
                      </span>
                      <QualityAndWarningBadges paper={paper} />
                      {paper.createdAt ? (
                        <span title={paper.createdAt}>{formatDateTime(paper.createdAt)}</span>
                      ) : null}
                    </div>
                  </div>
                  <PaperStatusBadge status={paper.status} />
                </div>

                <div className="mt-3">
                  <div className="mb-1 flex items-center justify-between gap-2 text-[11px] text-[var(--muted)]">
                    <span className="truncate">
                      {stageMessage || paperStatusLabel(paper.status)}
                    </span>
                    <span className="shrink-0 tabular-nums">{Math.round(paper.progress)}%</span>
                  </div>
                  <PaperProgressBar
                    value={paper.progress}
                    label={`${title} processing progress`}
                    indeterminate={paper.progress <= 0}
                  />
                </div>
                <p className="mt-2 text-right text-[11px] font-medium text-potato-600">
                  View progress <span aria-hidden="true">→</span>
                </p>
              </Link>
            </li>
          );
        }

        return (
          <li key={paper.id || `${title}-${paper.sourceRef}`}>
            <article className="card p-4 transition-shadow hover:shadow-md sm:p-5" aria-label={title}>
              <div className="flex flex-wrap items-start justify-between gap-2">
                <div className="min-w-0 flex-1">
                  <h2 className="truncate text-base font-semibold text-[var(--foreground)]" title={title}>
                    {paper.id ? (
                      <Link
                        href={href}
                        title={title}
                        className="block truncate transition-colors hover:text-potato-600 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-potato-400 focus-visible:ring-offset-2 focus-visible:ring-offset-[var(--background)]"
                      >
                        {title}
                      </Link>
                    ) : (
                      title
                    )}
                  </h2>
                  {paper.authors.length > 0 ? (
                    <p
                      className="mt-0.5 truncate text-xs text-[var(--muted)]"
                      title={paper.authors.join(', ')}
                    >
                      {paper.authors.join(', ')}
                    </p>
                  ) : null}
                  <div className="mt-1.5 flex flex-wrap items-center gap-x-2 gap-y-1 text-[11px] text-[var(--muted)]">
                    <span className="inline-flex max-w-full items-center truncate rounded-full border border-[var(--card-border)] bg-[var(--background)] px-2 py-0.5 font-mono">
                      {sourceLabel(paper)}
                    </span>
                    <QualityAndWarningBadges paper={paper} />
                    {paper.createdAt ? (
                      <span title={paper.createdAt}>{formatDateTime(paper.createdAt)}</span>
                    ) : null}
                  </div>
                </div>
                <PaperStatusBadge status={paper.status} />
              </div>

              {paper.status !== 'failed' ? (
                <div className="mt-3">
                  <div className="mb-1 flex items-center justify-between gap-2 text-[11px] text-[var(--muted)]">
                    <span className="truncate">{stageMessage || paperStatusLabel(paper.status)}</span>
                    <span className="shrink-0 tabular-nums">{Math.round(paper.progress)}%</span>
                  </div>
                  <PaperProgressBar
                    value={paper.progress}
                    label={`${title} processing progress`}
                    indeterminate={active && paper.progress <= 0}
                  />
                </div>
              ) : (
                <div
                  role="alert"
                  className="mt-3 rounded-lg border border-red-500/30 bg-red-500/10 px-3 py-2 text-sm text-red-700 dark:text-red-300"
                >
                  <p>{paper.error || 'Processing failed.'}</p>
                </div>
              )}

              {(action || paper.status === 'failed') && (
                <div className="mt-3 flex flex-wrap items-center justify-end gap-2">
                  {paper.status === 'failed' ? (
                    <button
                      type="button"
                      className="btn-secondary px-3 py-1.5 text-xs"
                      disabled={retryingId === paper.id}
                      aria-label={`Retry processing ${title}`}
                      onClick={() => void onRetry(paper)}
                    >
                      {retryingId === paper.id ? 'Retrying…' : 'Retry'}
                    </button>
                  ) : null}
                  {action ? (
                    <Link
                      href={action.href}
                      className="btn-primary px-4 py-1.5 text-xs"
                      aria-label={`${action.label}: ${title}`}
                    >
                      {action.label}
                    </Link>
                  ) : null}
                </div>
              )}
            </article>
          </li>
        );
      })}
    </ul>
  );
}
