'use client';

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useCore } from '@/components/providers/CoreProvider';
import type {
  CatalogModel,
  ModelCatalog,
  ProviderUsageSummary,
} from '@/lib/core/types';

function describe(model: CatalogModel): string {
  const parts = [
    model.contextLength ? `${Math.round(model.contextLength / 1000)}k ctx` : null,
    model.supportsTools ? 'tools' : 'no tools',
    model.retention,
  ].filter(Boolean);
  return `${model.name}${parts.length ? ` — ${parts.join(' · ')}` : ''}`;
}

function formatTokens(total: number): string {
  if (total >= 1_000_000) {
    return `${(total / 1_000_000).toFixed(1)}M`;
  }
  if (total >= 1_000) {
    return `${(total / 1_000).toFixed(1)}k`;
  }
  return `${total}`;
}

/** Compact relative age for the catalog's ``fetched_at`` timestamp. */
function relativeTime(iso: string | null): string | null {
  if (!iso) return null;
  const then = Date.parse(iso);
  if (Number.isNaN(then)) return null;
  const minutes = Math.floor((Date.now() - then) / 60_000);
  if (minutes < 1) return 'just now';
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours}h ago`;
  return `${Math.floor(hours / 24)}d ago`;
}

function modelKey(model: CatalogModel): string {
  return `${model.provider}:${model.id}`;
}

/**
 * Searchable, provider-aware model picker.
 *
 * The catalog comes from the authenticated core; the choice is persisted
 * server-side so it survives a restart. On phones the panel is a bottom sheet;
 * from `sm` up it is an anchored popover. The trigger always renders (online)
 * so an empty or failing catalog is visible rather than silently hidden.
 */
export function ModelPicker() {
  const { client, online } = useCore();
  const [models, setModels] = useState<CatalogModel[]>([]);
  const [activeKey, setActiveKey] = useState('');
  const [activeLabel, setActiveLabel] = useState('');
  /** Split provider/name so the phone trigger can show both on two lines. */
  const [activeParts, setActiveParts] = useState<{ provider: string; name: string } | null>(
    null
  );
  const [fetchedAt, setFetchedAt] = useState<string | null>(null);
  const [stale, setStale] = useState(false);
  const [usage, setUsage] = useState<ProviderUsageSummary | null>(null);

  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState('');
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [refreshError, setRefreshError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [savingError, setSavingError] = useState<string | null>(null);
  const searchRef = useRef<HTMLInputElement>(null);

  const applyCatalog = useCallback((catalog: ModelCatalog) => {
    setModels(catalog.models);
    setFetchedAt(catalog.fetchedAt ?? null);
    setStale(Boolean(catalog.stale));
    if (!catalog.activeModel) {
      setActiveKey('');
      setActiveLabel('');
      setActiveParts(null);
      return;
    }
    const match =
      catalog.models.find(
        (model) =>
          model.id === catalog.activeModel &&
          model.provider === catalog.activeProvider
      ) ?? catalog.models.find((model) => model.id === catalog.activeModel);
    setActiveKey(match ? modelKey(match) : '');
    // Never clear the name just because the id is missing from the catalog.
    setActiveLabel(match ? `${match.provider} · ${match.name}` : catalog.activeModel);
    setActiveParts(
      match
        ? { provider: match.provider, name: match.name }
        : { provider: '', name: catalog.activeModel }
    );
  }, []);

  useEffect(() => {
    if (!online) return;
    let cancelled = false;
    (async () => {
      setLoading(true);
      setError(null);
      try {
        const catalog = await client.listModels();
        if (!cancelled) applyCatalog(catalog);
      } catch {
        if (!cancelled) setError('Could not load the model catalog.');
      } finally {
        if (!cancelled) setLoading(false);
      }
      try {
        const usageData = await client.getModelUsage();
        if (!cancelled && usageData) setUsage(usageData);
      } catch {
        // Usage is decorative; the catalog state above is what matters.
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [applyCatalog, client, online]);

  useEffect(() => {
    if (!open) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setOpen(false);
    };
    document.addEventListener('keydown', onKeyDown);
    return () => document.removeEventListener('keydown', onKeyDown);
  }, [open]);

  useEffect(() => {
    if (!open) return;
    searchRef.current?.focus();
  }, [open]);

  const refresh = async () => {
    setRefreshError(null);
    setLoading(true);
    try {
      const catalog = await client.listModels(true);
      applyCatalog(catalog);
      setError(null);
    } catch {
      // Keep the existing list; the user can retry.
      setRefreshError('Could not refresh the catalog. Showing the last known list.');
    } finally {
      setLoading(false);
    }
  };

  const choose = async (model: CatalogModel) => {
    setSaving(true);
    setSavingError(null);
    try {
      await client.setActiveModel(model.id, model.provider);
      setActiveKey(modelKey(model));
      setActiveLabel(`${model.provider} · ${model.name}`);
      setActiveParts({ provider: model.provider, name: model.name });
      setOpen(false);
    } catch {
      setSavingError('Could not save that model. Your previous selection is unchanged.');
    } finally {
      setSaving(false);
    }
  };

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return models;
    return models.filter(
      (model) =>
        model.name.toLowerCase().includes(q) ||
        model.id.toLowerCase().includes(q) ||
        model.provider.toLowerCase().includes(q)
    );
  }, [models, query]);

  const latest = useMemo(
    () =>
      [...filtered]
        .sort((a, b) => (b.releasedAt ?? '').localeCompare(a.releasedAt ?? ''))
        .slice(0, 8),
    [filtered]
  );

  const groups = useMemo(() => {
    const byProvider = new Map<string, CatalogModel[]>();
    for (const model of filtered) {
      const bucket = byProvider.get(model.provider) ?? [];
      bucket.push(model);
      byProvider.set(model.provider, bucket);
    }
    for (const bucket of byProvider.values()) {
      bucket.sort((a, b) => a.name.localeCompare(b.name));
    }
    return [...byProvider.entries()].sort(([a], [b]) => a.localeCompare(b));
  }, [filtered]);

  const totalTokens = usage ? usage.total_tokens_in + usage.total_tokens_out : 0;
  const hasUsage = usage && (totalTokens > 0 || usage.call_count > 0);
  const updated = relativeTime(fetchedAt);
  const triggerLabel =
    activeLabel ||
    (loading && models.length === 0
      ? 'Loading models…'
      : models.length === 0
        ? 'Choose a model…'
        : 'Choose a model');

  const renderRow = (model: CatalogModel) => {
    const key = modelKey(model);
    const isActive = key === activeKey;
    return (
      <button
        key={`${key}-${model.name}`}
        type="button"
        data-testid="model-row"
        aria-current={isActive ? 'true' : undefined}
        disabled={saving}
        onClick={() => void choose(model)}
        title={describe(model)}
        className={`w-full min-w-0 rounded-lg px-2 py-1.5 text-left transition-colors hover:bg-[var(--card-border)]/40 focus:ring-1 focus:ring-potato-400 outline-none disabled:opacity-60 ${
          isActive ? 'bg-potato-400/10' : ''
        }`}
      >
        <span className="block truncate text-xs text-[var(--foreground)]">
          {model.name}
        </span>
        <span className="block truncate text-[10px] text-[var(--muted)]">
          {model.provider}
          {model.featured ? ' · Featured' : ''}
          {model.contextLength
            ? ` · ${Math.round(model.contextLength / 1000)}k ctx`
            : ''}
        </span>
      </button>
    );
  };

  const panel =
    open && typeof document !== 'undefined' ? (
      <>
        <div
          data-testid="model-picker-backdrop"
          aria-hidden="true"
          onClick={() => setOpen(false)}
          className="fixed inset-0 z-40 bg-black/40 sm:bg-black/10"
        />
        <div
          role="dialog"
          aria-modal="true"
          aria-label="Choose a model"
          className="fixed inset-x-0 bottom-0 z-50 flex max-h-[75dvh] flex-col overflow-hidden rounded-t-2xl border border-[var(--card-border)] bg-[var(--card)] shadow-2xl sm:inset-x-auto sm:bottom-auto sm:left-auto sm:right-4 sm:top-16 sm:max-h-[70dvh] sm:w-[28rem] sm:rounded-2xl"
        >
          <div className="sticky top-0 z-10 shrink-0 space-y-1.5 border-b border-[var(--card-border)] bg-[var(--card)] p-2.5">
            <div className="flex items-center gap-2">
              <input
                ref={searchRef}
                data-testid="model-search"
                type="search"
                value={query}
                onChange={(event) => setQuery(event.target.value)}
                placeholder="Search models…"
                aria-label="Search models"
                autoComplete="off"
                className="min-w-0 flex-1 rounded-lg border border-[var(--card-border)] bg-[var(--background)] px-2 py-1.5 text-xs text-[var(--foreground)] outline-none focus:ring-1 focus:ring-potato-400"
              />
              <button
                type="button"
                data-testid="model-refresh"
                disabled={loading}
                onClick={() => void refresh()}
                className="shrink-0 rounded-lg border border-[var(--card-border)] px-2 py-1.5 text-xs text-[var(--foreground)] hover:bg-[var(--card-border)]/40 disabled:opacity-60"
              >
                Refresh
              </button>
            </div>
            <p className="flex items-center gap-1.5 px-0.5 text-[10px] text-[var(--muted)]">
              <span>
                {loading
                  ? 'Refreshing…'
                  : updated
                    ? `Updated ${updated}`
                    : 'Update time unavailable'}
              </span>
              {stale && (
                <span
                  data-testid="model-cached"
                  className="shrink-0 rounded-full border border-[var(--card-border)] px-1.5 py-0.5 text-[9px] uppercase tracking-wide"
                  title="Served from the last known catalog"
                >
                  Cached
                </span>
              )}
            </p>
          </div>

          <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain p-1.5">
            {error && (
              <p
                data-testid="model-picker-error"
                role="alert"
                className="px-2 py-3 text-xs text-red-400"
              >
                {error}
              </p>
            )}
            {refreshError && (
              <p
                data-testid="model-refresh-error"
                role="alert"
                className="px-2 py-2 text-xs text-red-400"
              >
                {refreshError}
              </p>
            )}
            {savingError && (
              <p
                data-testid="model-save-error"
                role="alert"
                className="px-2 py-2 text-xs text-red-400"
              >
                {savingError}
              </p>
            )}
            {loading && models.length === 0 && (
              <p
                data-testid="model-picker-loading"
                className="px-2 py-3 text-xs text-[var(--muted)]"
              >
                Loading models…
              </p>
            )}
            {!loading && models.length === 0 && !error && (
              <p
                data-testid="model-picker-empty"
                className="px-2 py-3 text-xs text-[var(--muted)]"
              >
                No models available.
              </p>
            )}
            {filtered.length === 0 && models.length > 0 && (
              <p
                data-testid="model-picker-empty"
                className="px-2 py-3 text-xs text-[var(--muted)]"
              >
                No models match “{query}”.
              </p>
            )}

            {latest.length > 0 && (
              <section data-testid="model-section-latest" aria-label="Latest models">
                <h4 className="px-1.5 pb-1 pt-1 text-[10px] font-bold uppercase tracking-wider text-[var(--muted)]">
                  Latest
                </h4>
                <div className="space-y-0.5">{latest.map(renderRow)}</div>
              </section>
            )}

            {groups.length > 0 && (
              <section data-testid="model-section-all" aria-label="All models">
                <h4 className="px-1.5 pb-1 pt-2 text-[10px] font-bold uppercase tracking-wider text-[var(--muted)]">
                  All
                </h4>
                {groups.map(([provider, items]) => (
                  <div key={provider} className="mb-1">
                    <h5
                      className="truncate px-1.5 py-0.5 text-[10px] font-semibold text-[var(--muted)]"
                      title={provider}
                    >
                      {provider}
                    </h5>
                    <div className="space-y-0.5">{items.map(renderRow)}</div>
                  </div>
                ))}
              </section>
            )}
          </div>
        </div>
      </>
    ) : null;

  if (!online) return null;

  return (
    <div className="flex items-center gap-1.5 min-w-0">
      <button
        type="button"
        data-testid="model-picker-trigger"
        aria-haspopup="dialog"
        aria-expanded={open}
        aria-label={activeLabel ? `Model: ${activeLabel}` : 'Choose a model'}
        onClick={() => setOpen((value) => !value)}
        title={activeLabel || 'Choose a model'}
        className="flex min-w-0 max-w-[10.5rem] items-center justify-between gap-1 rounded-lg border border-[var(--card-border)] bg-[var(--card)] px-2 py-1 text-left text-xs text-[var(--foreground)] outline-none focus:ring-1 focus:ring-potato-400 sm:max-w-[13rem]"
      >
        <span className="min-w-0 flex-1">
          {activeParts ? (
            <>
              <span
                data-testid="model-picker-trigger-name"
                className="block truncate text-[11px] font-medium leading-tight"
              >
                {activeParts.name}
              </span>
              {activeParts.provider ? (
                <span
                  data-testid="model-picker-trigger-provider"
                  className="block truncate text-[9px] leading-tight text-[var(--muted)]"
                >
                  {activeParts.provider}
                </span>
              ) : null}
            </>
          ) : (
            <span data-testid="model-picker-trigger-name" className="block truncate">
              {triggerLabel}
            </span>
          )}
        </span>
        <span aria-hidden className="shrink-0 text-[9px] opacity-60">
          ▾
        </span>
      </button>
      {hasUsage && (
        <span
          data-testid="model-usage-badge"
          className="hidden sm:inline-flex whitespace-nowrap shrink-0 items-center gap-1 rounded-full border border-[var(--card-border)] bg-[var(--card)] px-2 py-0.5 text-[10px] text-[var(--muted)]"
          title={`In: ${usage.total_tokens_in.toLocaleString()} · Out: ${usage.total_tokens_out.toLocaleString()} · Total: ${totalTokens.toLocaleString()} tokens · Calls: ${usage.call_count}${usage.total_cost > 0 ? ` · Cost: $${usage.total_cost.toFixed(4)}` : ''}`}
        >
          <span className="font-mono">{formatTokens(totalTokens)} tok</span>
          {usage.total_cost > 0 && (
            <span className="text-[9px] opacity-80">${usage.total_cost.toFixed(2)}</span>
          )}
        </span>
      )}
      {panel ? createPortal(panel, document.body) : null}
    </div>
  );
}
