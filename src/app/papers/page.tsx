'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import Link from 'next/link';
import { PaperList } from '@/modules/papers/components/PaperList';
import { PapersNav } from '@/modules/papers/components/PapersNav';
import { formatBytes, PaperProgressBar } from '@/modules/papers/components/PaperStatus';
import { PapersApi } from '@/modules/papers/lib/api';
import {
  DEFAULT_MAX_PDF_BYTES,
  isActivePaperStatus,
  type PaperSearchHit,
  type PaperSummary,
  type PapersConfig,
} from '@/modules/papers/lib/types';

const EXAMPLE_PAPERS = [
  { id: '1706.03762', label: 'Attention Is All You Need' },
  { id: '1512.03385', label: 'Deep Residual Learning' },
];

const POLL_BASE_MS = 1800;
const POLL_MAX_MS = 15000;

const FOCUS =
  'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-potato-400 focus-visible:ring-offset-2 focus-visible:ring-offset-[var(--background)]';

export default function PapersPage() {
  const [api] = useState(() => new PapersApi());
  const [papers, setPapers] = useState<PaperSummary[]>([]);
  const [loading, setLoading] = useState(true);
  const [listError, setListError] = useState<string | null>(null);
  const [pollStale, setPollStale] = useState(false);
  const [config, setConfig] = useState<PapersConfig | null>(null);
  const [configError, setConfigError] = useState<string | null>(null);
  const [configDismissed, setConfigDismissed] = useState(false);

  const [input, setInput] = useState('');
  const [adding, setAdding] = useState(false);
  const [addError, setAddError] = useState<string | null>(null);

  const [searchQuery, setSearchQuery] = useState('');
  const [searching, setSearching] = useState(false);
  const [searchError, setSearchError] = useState<string | null>(null);
  const [searchHits, setSearchHits] = useState<PaperSearchHit[] | null>(null);
  const searchSeqRef = useRef(0);

  const [selectedFile, setSelectedFile] = useState<File | null>(null);
  const [uploading, setUploading] = useState(false);
  const [uploadError, setUploadError] = useState<string | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);

  const [retryingId, setRetryingId] = useState<string | null>(null);
  const listInFlightRef = useRef(false);
  const pollFailuresRef = useRef(0);
  const addingRef = useRef(false);
  const uploadingRef = useRef(false);

  const maxPdfBytes = config?.caps.maxPdfBytes ?? DEFAULT_MAX_PDF_BYTES;

  const refreshList = useCallback(
    async (silent = false): Promise<boolean> => {
      if (listInFlightRef.current) return true;
      listInFlightRef.current = true;
      if (!silent) setListError(null);
      try {
        const rows = await api.listPapers();
        setPapers(rows);
        pollFailuresRef.current = 0;
        setPollStale(false);
        return true;
      } catch (err) {
        if (!silent) {
          setListError(
            err instanceof Error ? err.message : 'Could not load your papers. Try again.',
          );
        } else {
          pollFailuresRef.current += 1;
          if (pollFailuresRef.current >= 2) {
            setPollStale(true);
          }
        }
        return false;
      } finally {
        listInFlightRef.current = false;
        if (!silent) setLoading(false);
      }
    },
    [api],
  );

  useEffect(() => {
    void refreshList(false);
  }, [refreshList]);

  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const cfg = await api.getConfig();
        if (!cancelled) setConfig(cfg);
      } catch (err) {
        if (!cancelled) {
          setConfigError(
            err instanceof Error ? err.message : 'Provider status is unavailable.',
          );
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [api]);

  const anyActive = papers.some((paper) => isActivePaperStatus(paper.status));
  useEffect(() => {
    if (!anyActive) return;
    let cancelled = false;
    let timer: number | undefined;

    const schedule = () => {
      if (cancelled) return;
      if (typeof document !== 'undefined' && document.hidden) return;
      const delay = Math.min(
        POLL_MAX_MS,
        POLL_BASE_MS * Math.pow(2, Math.min(pollFailuresRef.current, 4)),
      );
      timer = window.setTimeout(() => {
        if (cancelled || (typeof document !== 'undefined' && document.hidden)) return;
        void refreshList(true).finally(() => {
          schedule();
        });
      }, delay);
    };

    const onVisibility = () => {
      if (typeof document === 'undefined') return;
      if (document.hidden) {
        if (timer !== undefined) window.clearTimeout(timer);
        timer = undefined;
      } else {
        void refreshList(true).finally(() => {
          schedule();
        });
      }
    };

    schedule();
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      cancelled = true;
      if (timer !== undefined) window.clearTimeout(timer);
      document.removeEventListener('visibilitychange', onVisibility);
    };
  }, [anyActive, refreshList]);

  useEffect(() => {
    const trimmed = searchQuery.trim();
    if (!trimmed) {
      searchSeqRef.current += 1;
      setSearchHits(null);
      setSearchError(null);
      setSearching(false);
      return;
    }
    const seq = ++searchSeqRef.current;
    setSearching(true);
    setSearchError(null);
    const timer = window.setTimeout(() => {
      void (async () => {
        try {
          const hits = await api.searchPapers(trimmed, 12);
          if (searchSeqRef.current !== seq) return;
          setSearchHits(hits);
        } catch (err) {
          if (searchSeqRef.current !== seq) return;
          setSearchHits([]);
          setSearchError(
            err instanceof Error ? err.message : 'Search failed. Try again.',
          );
        } finally {
          if (searchSeqRef.current === seq) setSearching(false);
        }
      })();
    }, 250);
    return () => window.clearTimeout(timer);
  }, [api, searchQuery]);

  const submitPaper = useCallback(
    async (raw: string) => {
      const value = raw.trim();
      if (!value || addingRef.current) return;
      addingRef.current = true;
      setAdding(true);
      setAddError(null);
      try {
        const created = await api.addPaper(value);
        setInput('');
        setPapers((prev) => [
          created,
          ...prev.filter((paper) => !created.id || paper.id !== created.id),
        ]);
      } catch (err) {
        setAddError(
          err instanceof Error
            ? err.message
            : 'Could not add that paper. Check the identifier and try again.',
        );
      } finally {
        addingRef.current = false;
        setAdding(false);
      }
    },
    [api],
  );

  const handleFileChange = (event: React.ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0] ?? null;
    setUploadError(null);
    if (!file) {
      setSelectedFile(null);
      return;
    }
    const isPdf = file.type === 'application/pdf' || file.name.toLowerCase().endsWith('.pdf');
    if (!isPdf) {
      setSelectedFile(null);
      setUploadError('Please choose a PDF file (.pdf).');
      return;
    }
    if (file.size === 0) {
      setSelectedFile(null);
      setUploadError('That PDF is empty. Choose a non-empty PDF file.');
      return;
    }
    if (file.size > maxPdfBytes) {
      setSelectedFile(null);
      setUploadError(
        `That PDF is ${formatBytes(file.size)}; the maximum upload size is ${formatBytes(maxPdfBytes)}.`,
      );
      return;
    }
    setSelectedFile(file);
  };

  const clearSelectedFile = () => {
    setSelectedFile(null);
    setUploadError(null);
    if (fileInputRef.current) fileInputRef.current.value = '';
  };

  const handleUpload = async () => {
    if (!selectedFile || uploadingRef.current) return;
    uploadingRef.current = true;
    setUploading(true);
    setUploadError(null);
    try {
      const created = await api.uploadPdf(selectedFile);
      setSelectedFile(null);
      if (fileInputRef.current) fileInputRef.current.value = '';
      setPapers((prev) => [
        created,
        ...prev.filter((paper) => !created.id || paper.id !== created.id),
      ]);
    } catch (err) {
      setUploadError(
        err instanceof Error ? err.message : 'Could not upload that PDF. Try again.',
      );
    } finally {
      uploadingRef.current = false;
      setUploading(false);
    }
  };

  const handleRetry = async (paper: PaperSummary) => {
    if (retryingId) return;
    setRetryingId(paper.id);
    setListError(null);
    try {
      const updated = await api.retryIngest(paper.id);
      setPapers((prev) =>
        prev.map((item) =>
          item.id === paper.id
            ? (updated ?? {
                ...item,
                status: 'queued',
                error: null,
                progress: 0,
                message: 'Retrying…',
              })
            : item,
        ),
      );
      if (!updated) void refreshList(true);
    } catch (err) {
      setListError(err instanceof Error ? err.message : 'Could not retry the paper.');
    } finally {
      setRetryingId(null);
    }
  };

  const configAlert =
    Boolean(configError) || Boolean(config && !config.configured);
  const configText = configError
    ? `Provider status unavailable: ${configError}`
    : config
      ? config.configured
        ? `Paper model ready · ${config.provider || 'provider'}${
            config.textModel ? ` · ${config.textModel}` : ''
          }`
        : `Paper model not configured${config.provider ? ` (${config.provider})` : ''}${
            config.error ? `: ${config.error}` : ''
          }`
      : '';

  const trimmedQuery = searchQuery.trim();

  return (
    <main className="papers-touch mx-auto flex min-h-dvh w-full max-w-3xl flex-col px-3 pt-safe pb-safe sm:px-6">
      <PapersNav />

      <section className="mb-4 flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <h1 className="text-2xl font-bold tracking-tight text-[var(--foreground)]">
            Research Papers
          </h1>
          <p className="mt-0.5 text-sm text-[var(--muted)]">
            Turn a paper into an adaptive interactive explainer
          </p>
        </div>
        {configText && !configDismissed ? (
          <div
            role={configAlert ? 'alert' : 'status'}
            data-testid="papers-provider-pill"
            className={`flex max-w-full items-start gap-2 rounded-xl border px-3 py-1.5 text-xs ${
              configAlert
                ? 'border-amber-500/40 bg-amber-500/10 text-amber-800 dark:text-amber-200'
                : 'border-emerald-500/30 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300'
            }`}
          >
            <span className="min-w-0 break-words">{configText}</span>
            <button
              type="button"
              aria-label="Dismiss provider status"
              className="shrink-0 px-1 text-sm leading-none opacity-70 hover:opacity-100"
              onClick={() => setConfigDismissed(true)}
            >
              ×
            </button>
          </div>
        ) : null}
      </section>

      <section className="card mb-4 p-4 sm:p-5" aria-label="Add a paper">
        <form
          className="flex flex-col gap-2 sm:flex-row"
          onSubmit={(event) => {
            event.preventDefault();
            void submitPaper(input);
          }}
        >
          <label htmlFor="paper-input" className="sr-only">
            arXiv ID, DOI, or paper URL
          </label>
          <input
            id="paper-input"
            type="text"
            value={input}
            onChange={(event) => setInput(event.target.value)}
            placeholder="1706.03762 or https://arxiv.org/abs/..."
            disabled={adding}
            className="input-field min-w-0 flex-1 text-sm"
            autoComplete="off"
          />
          <button
            type="submit"
            className={`btn-primary px-4 py-2.5 text-sm ${FOCUS}`}
            disabled={adding || !input.trim()}
          >
            {adding ? 'Adding…' : 'Add paper'}
          </button>
        </form>

        <div className="mt-2 flex flex-wrap items-center gap-1.5 text-xs">
          <span className="text-[var(--muted)]">Examples:</span>
          {EXAMPLE_PAPERS.map((example) => (
            <button
              key={example.id}
              type="button"
              disabled={adding}
              title={example.label}
              onClick={() => {
                setInput(example.id);
                void submitPaper(example.id);
              }}
              className={`rounded-full border border-[var(--card-border)] bg-[var(--background)] px-2.5 py-1 font-mono text-[11px] text-[var(--foreground)] transition-colors hover:border-potato-300 disabled:opacity-50 ${FOCUS}`}
            >
              {example.id}
            </button>
          ))}
        </div>

        <div className="mt-3 border-t border-[var(--card-border)] pt-3">
          <div className="flex flex-wrap items-center gap-2">
            <input
              ref={fileInputRef}
              type="file"
              accept="application/pdf,.pdf"
              className="sr-only"
              aria-label="Upload PDF"
              disabled={uploading}
              onChange={handleFileChange}
            />
            <button
              type="button"
              className={`btn-secondary px-3 py-1.5 text-xs ${FOCUS}`}
              disabled={uploading}
              onClick={() => fileInputRef.current?.click()}
            >
              Upload PDF
            </button>
            {selectedFile ? (
              <>
                <span
                  className="min-w-0 max-w-full truncate text-xs text-[var(--foreground)]"
                  title={selectedFile.name}
                >
                  Selected: {selectedFile.name} ({formatBytes(selectedFile.size)})
                </span>
                <button
                  type="button"
                  className={`btn-primary px-3 py-1.5 text-xs ${FOCUS}`}
                  disabled={uploading}
                  onClick={() => void handleUpload()}
                >
                  {uploading ? 'Uploading…' : 'Upload paper'}
                </button>
                <button
                  type="button"
                  className={`btn-ghost px-2 py-1 text-xs ${FOCUS}`}
                  disabled={uploading}
                  onClick={clearSelectedFile}
                >
                  Remove
                </button>
              </>
            ) : (
              <span className="text-xs text-[var(--muted)]">
                PDF up to {formatBytes(maxPdfBytes)}
              </span>
            )}
          </div>
          {uploading ? (
            <div className="mt-2">
              <PaperProgressBar value={0} label="Uploading PDF" indeterminate />
              <p role="status" className="mt-1 text-xs text-[var(--muted)]">
                Uploading and queueing the PDF…
              </p>
            </div>
          ) : null}
          {uploadError ? (
            <div
              role="alert"
              className="mt-2 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-red-500/30 bg-red-500/10 px-3 py-2 text-sm text-red-700 dark:text-red-300"
            >
              <span>{uploadError}</span>
              <button
                type="button"
                className="text-xs underline underline-offset-2"
                onClick={() => setUploadError(null)}
              >
                Dismiss
              </button>
            </div>
          ) : null}
        </div>
      </section>

      {papers.length > 0 || trimmedQuery ? (
        <div className="mb-3 flex items-center gap-2">
          <label htmlFor="paper-search" className="sr-only">
            Search papers
          </label>
          <input
            id="paper-search"
            type="search"
            value={searchQuery}
            onChange={(event) => setSearchQuery(event.target.value)}
            placeholder="Search your papers…"
            aria-label="Search papers"
            className="input-field min-w-0 flex-1 py-2 text-sm"
            autoComplete="off"
          />
          {searchQuery ? (
            <button
              type="button"
              className={`btn-ghost shrink-0 px-3 py-2 text-xs ${FOCUS}`}
              onClick={() => setSearchQuery('')}
            >
              Clear
            </button>
          ) : null}
        </div>
      ) : null}

      {pollStale ? (
        <div
          role="status"
          data-testid="papers-poll-stale"
          className="mb-3 flex flex-wrap items-center justify-between gap-2 rounded-xl border border-amber-500/30 bg-amber-500/10 px-3 py-2 text-xs text-amber-800 dark:text-amber-200"
        >
          <span>Status updates are delayed — retrying automatically.</span>
          <button
            type="button"
            className="underline underline-offset-2"
            onClick={() => void refreshList(true)}
          >
            Refresh now
          </button>
        </div>
      ) : null}

      {addError ? (
        <div
          role="alert"
          className="mb-4 flex flex-wrap items-center justify-between gap-2 rounded-xl border border-red-500/30 bg-red-500/10 px-3 py-2 text-sm text-red-700 dark:text-red-300"
        >
          <span>Couldn&apos;t add paper: {addError}</span>
          <button
            type="button"
            className="text-xs underline underline-offset-2"
            onClick={() => setAddError(null)}
          >
            Dismiss
          </button>
        </div>
      ) : null}

      {listError ? (
        <div
          role="alert"
          className="mb-4 flex flex-wrap items-center justify-between gap-2 rounded-xl border border-red-500/30 bg-red-500/10 px-3 py-2 text-sm text-red-700 dark:text-red-300"
        >
          <span>{listError}</span>
          <span className="flex items-center gap-2">
            <button
              type="button"
              className="btn-secondary px-3 py-1 text-xs"
              onClick={() => {
                setLoading(true);
                void refreshList(false);
              }}
            >
              Try again
            </button>
            <button
              type="button"
              className="text-xs underline underline-offset-2"
              onClick={() => setListError(null)}
            >
              Dismiss
            </button>
          </span>
        </div>
      ) : null}

      {trimmedQuery ? (
        <section aria-label="Search results" data-testid="papers-search-results" className="space-y-2">
          {searching ? (
            <p role="status" className="text-xs text-[var(--muted)]">
              Searching…
            </p>
          ) : searchError ? (
            <div
              role="alert"
              className="rounded-xl border border-red-500/30 bg-red-500/10 px-3 py-2 text-sm text-red-700 dark:text-red-300"
            >
              {searchError}
            </div>
          ) : searchHits && searchHits.length > 0 ? (
            <ul className="space-y-2">
              {searchHits.map((hit, idx) => (
                <li key={`${hit.paperId}-${idx}`}>
                  <Link
                    href={`/papers/view?id=${encodeURIComponent(hit.paperId)}`}
                    className={`card block p-3.5 transition-shadow hover:shadow-md ${FOCUS}`}
                  >
                    <h2
                      title={hit.title || hit.paperId}
                      className="truncate text-sm font-semibold text-[var(--foreground)]"
                    >
                      {hit.title || hit.paperId}
                    </h2>
                    {hit.snippet ? (
                      <p className="mt-1 line-clamp-2 text-xs text-[var(--muted)]">{hit.snippet}</p>
                    ) : null}
                  </Link>
                </li>
              ))}
            </ul>
          ) : searchHits ? (
            <div className="card p-5 text-center text-sm text-[var(--muted)]">
              No matches found for &ldquo;{trimmedQuery}&rdquo;.
            </div>
          ) : null}
        </section>
      ) : loading ? (
        <div className="space-y-3" aria-label="Loading papers" data-testid="papers-loading">
          {[0, 1].map((index) => (
            <div
              key={index}
              className="card animate-pulse p-4 motion-reduce:animate-none sm:p-5"
              aria-hidden="true"
            >
              <div className="h-4 w-2/3 rounded bg-[var(--card-border)]" />
              <div className="mt-2 h-3 w-1/2 rounded bg-[var(--card-border)]" />
              <div className="mt-4 h-1.5 w-full rounded-full bg-[var(--card-border)]" />
            </div>
          ))}
          <span className="sr-only">Loading papers…</span>
        </div>
      ) : (
        <PaperList
          papers={papers}
          onRetry={(paper) => void handleRetry(paper)}
          retryingId={retryingId}
        />
      )}

      <footer className="mt-12 border-t border-[var(--card-border)] py-6 text-center text-xs text-[var(--muted)]">
        Potaeto Papers · Parsed locally on your Potaeto core, explained offline
      </footer>
    </main>
  );
}
