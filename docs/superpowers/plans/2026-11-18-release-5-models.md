# Model Picker — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the native model `<select>` with a searchable, provider-aware picker that shows latest models, freshness, refresh, loading, error, and save-failure states.

**Architecture:** Preserve the existing catalog API, add release/featured metadata and a fetched-at/stale envelope, add a `?refresh=true` path, then replace the header `<select>` with a portaled searchable panel/bottom sheet.

**Tech Stack:** FastAPI, pytest; Next.js 16, React 19, TypeScript, Vitest.

**Spec:** `docs/superpowers/specs/2026-11-18-release-5-mobile-recovery-design.md`

## Global Constraints

- Do not expose provider API keys or raw provider payloads to the client.
- Every catalog response keeps the existing fields; new fields are additive.
- The picker must work with hundreds of models on a 360 px phone.
- No new UI dependency; use React + Tailwind.
- Save failures must be visible; no silent catch.
- TDD; commit after each task.

## Review Focus

- 500+ models: search stays responsive and the list scrolls inside the sheet.
- Duplicate model IDs across providers: the active selection includes the provider.
- Stale/offline catalog: show the last-updated time and a refresh action; never an empty control.
- Refresh failure: keep the existing list and show an error.
- Phone + keyboard: the sheet stays above the keyboard and the search input remains visible.
- Long model names: truncate with a readable provider label.

---

### Task 1: Add release and featured metadata

**Files:**
- Modify: `apps/orchestrator/app/providers/base.py:106-118`
- Modify: `apps/orchestrator/app/catalog/normalize.py:80-227`
- Modify: `apps/orchestrator/app/api/models.py:41-64`
- Test: `apps/orchestrator/tests/test_providers.py` (normalizer section)
- Test: `apps/orchestrator/tests/test_api.py` (catalog shape)

**Interfaces:**
- Produces on `ModelInfo`:

```python
released_at: str | None = None   # ISO-8601 date or datetime, UTC
featured: bool = False
```

- Produces on `ModelInfoResponse`: `released_at`, `featured`.

- [ ] **Step 1: Write the failing normalizer tests**

```python
def test_opencode_release_date_and_featured():
    info = opencode_model_to_info({
        "id": "m", "name": "M", "release_date": "2026-10-01",
        "go": {"featured": True},
    })
    assert info.released_at == "2026-10-01"
    assert info.featured is True

def test_openrouter_created_date():
    info = openrouter_model_to_info({"id": "m", "name": "M", "created": 1760000000})
    assert info.released_at is not None
    assert info.featured is False
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_providers.py -q -k "release_date or created_date"`

Expected: FAIL — `ModelInfo` has no fields.

- [ ] **Step 3: Implement**

- `ModelInfo` adds `released_at` and `featured`.
- `opencode_model_to_info`: `release_date` first, then `created`; `featured = bool(go.get("featured"))` when `go` is a dict.
- `openrouter_model_to_info`: convert `created` Unix seconds to UTC ISO; `featured=False`.
- `_models_dev_models`: `release_date` or `last_updated`.
- `ModelInfoResponse.from_info` includes both.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_providers.py tests/test_api.py -q`

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add apps/orchestrator/app/providers/base.py apps/orchestrator/app/catalog/normalize.py apps/orchestrator/app/api/models.py apps/orchestrator/tests/test_providers.py apps/orchestrator/tests/test_api.py
git commit -m "feat(models): expose release and featured metadata"
```

---

### Task 2: Catalog freshness and refresh

**Files:**
- Modify: `apps/orchestrator/app/catalog/cache.py`
- Modify: `apps/orchestrator/app/api/models.py:106-168`
- Modify: `apps/orchestrator/app/providers/openrouter.py` (cache invalidation)
- Test: `apps/orchestrator/tests/test_models_usage.py`
- Test: `apps/orchestrator/tests/test_providers.py` (cache section)

**Interfaces:**
- Produces:

```python
@dataclass
class CatalogSnapshot:
    models: list[ModelInfo]
    fetched_at: str | None
    stale: bool
```

- `CatalogCache.get_snapshot(name: str) -> CatalogSnapshot | None`
- `CatalogCache.get_stale_snapshot(name: str) -> CatalogSnapshot | None`
- `Provider.invalidate_cache() -> None` (optional method; OpenRouter implements it)
- `ModelCatalogResponse` adds `fetched_at: str | None`, `stale: bool`.
- `GET /v1/models?refresh=true` invalidates provider/cache entries before fetching.

- [ ] **Step 1: Write the failing test**

```python
def test_catalog_reports_fetched_at_and_stale(client, auth_headers, monkeypatch):
    # first request writes cache; second with a failing provider returns stale=True
    ...
    assert body["fetched_at"] is not None
    assert body["stale"] is False
```

- [ ] **Step 2: Run the test to verify it fails**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_models_usage.py -q -k "fetched_at"`

Expected: FAIL — fields missing.

- [ ] **Step 3: Implement**

- `CatalogCache` returns `CatalogSnapshot` with `fetched_at` from the row and `stale` from the TTL.
- `_provider_models(provider, db, refresh)` returns `CatalogSnapshot`; on refresh call `provider.invalidate_cache()` and `CatalogCache(db).invalidate(name)`.
- On failure, return the stale snapshot with `stale=True`; if none, `CatalogSnapshot([], None, True)`.
- `list_models` accepts `refresh: bool = Query(False)`; combine provider snapshots: `fetched_at` = oldest non-null; `stale` = any provider stale.
- OpenRouter `invalidate_cache()` clears `self._cache` and its timestamp.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_models_usage.py tests/test_providers.py -q`

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add apps/orchestrator/app/catalog/cache.py apps/orchestrator/app/api/models.py apps/orchestrator/app/providers/openrouter.py apps/orchestrator/tests/test_models_usage.py apps/orchestrator/tests/test_providers.py
git commit -m "feat(models): expose freshness and support refresh"
```

---

### Task 3: Client types and `listModels(refresh)`

**Files:**
- Modify: `src/lib/core/types.ts:105-122`
- Modify: `src/lib/core/client.ts:179-198`
- Test: `src/lib/core/client.test.ts`

**Interfaces:**
- `CatalogModel` adds `releasedAt?: string | null`, `featured?: boolean`.
- `ModelCatalog` adds `fetchedAt?: string | null`, `stale?: boolean`.
- `CoreClient.listModels(refresh = false): Promise<ModelCatalog>` appends `?refresh=true`.

- [ ] **Step 1: Write the failing client test**

```ts
it('requests a refreshed catalog and maps freshness', async () => {
  mockFetch.mockResolvedValue(jsonResponse({
    models: [{ provider: 'p', id: 'm', name: 'M', released_at: '2026-10-01', featured: true }],
    active_model: 'm', active_provider: 'p', fetched_at: '2026-11-18T00:00:00Z', stale: false,
  }));
  const catalog = await client.listModels(true);
  expect(mockFetch).toHaveBeenCalledWith(expect.stringContaining('?refresh=true'), expect.anything());
  expect(catalog.models[0].releasedAt).toBe('2026-10-01');
  expect(catalog.stale).toBe(false);
});
```

- [ ] **Step 2: Run the test to verify it fails**

Run: `npx vitest run src/lib/core/client.test.ts -t "refreshed catalog"`

Expected: FAIL — fields/argument missing.

- [ ] **Step 3: Implement the mapping**

Map `released_at` → `releasedAt`, `featured`, `fetched_at` → `fetchedAt`, `stale`. Keep the existing fields.

- [ ] **Step 4: Run the test to verify it passes**

Run: `npx vitest run src/lib/core/client.test.ts`

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/lib/core/types.ts src/lib/core/client.ts src/lib/core/client.test.ts
git commit -m "feat(client): map model release and freshness metadata"
```

---

### Task 4: Searchable model picker shell

**Files:**
- Modify: `src/components/ModelPicker.tsx`
- Test: `src/components/ModelPicker.test.tsx`

**Interfaces:**
- `ModelPicker` keeps the same import/usage in `ChatUI`.
- New internal state: `open`, `query`, `loading`, `error`, `savingError`.
- Trigger: `<button data-testid="model-picker-trigger" aria-haspopup="dialog">` showing `provider · name`.
- Panel: portaled to `document.body`, `role="dialog"`, `aria-label="Choose a model"`, fixed bottom sheet on phones, anchored popover on `sm+`.
- Search input: `data-testid="model-search"`, placeholder “Search models…”.
- Sections: “Latest” (top 8 by `releasedAt ?? ''` descending), “All” grouped by provider.
- Refresh button: `data-testid="model-refresh"`, label “Refresh”; shows `Updated <relative>` from `fetchedAt`.
- Empty/error states inside the panel; never return `null` for an error.

- [ ] **Step 1: Write the failing tests**

```tsx
it('searches models and shows latest first', async () => {
  const { client } = mockCatalog([
    { provider: 'a', id: 'old', name: 'Old Model', releasedAt: '2025-01-01' },
    { provider: 'b', id: 'new', name: 'New Model', releasedAt: '2026-10-01', featured: true },
  ]);
  render(<CoreProvider client={client}><ModelPicker /></CoreProvider>);
  fireEvent.click(await screen.findByTestId('model-picker-trigger'));
  expect(screen.getByTestId('model-search')).toBeInTheDocument();
  expect(screen.getAllByText('New Model')[0]).toBeInTheDocument();
  fireEvent.change(screen.getByTestId('model-search'), { target: { value: 'old' } });
  expect(screen.queryByText('New Model')).not.toBeInTheDocument();
});
```

```tsx
it('shows a refresh error without clearing the list', async () => {
  // initial success, refresh rejects; assert error text + existing model still visible
});
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `npx vitest run src/components/ModelPicker.test.tsx`

Expected: FAIL — no trigger/search.

- [ ] **Step 3: Implement the picker**

- Replace the `<select>` with the trigger + panel.
- Fetch on mount as today; add `refresh()` that calls `client.listModels(true)`.
- `filtered = models.filter(...)` over `name`, `id`, `provider`.
- `latest = [...models].sort((a,b) => (b.releasedAt ?? '').localeCompare(a.releasedAt ?? '')).slice(0, 8)`.
- Provider-aware active: `activeKey = `${catalog.activeProvider}:${catalog.activeModel}``; if no match, show `activeModel` without clearing.
- `choose` sets a local `savingError` on failure; keep the previous selection.
- Mobile classes: fixed `inset-x-0 bottom-0 max-h-[75dvh] rounded-t-2xl overflow-y-auto`; `sm:` anchored menu.
- Close on Escape, backdrop, and after selection.
- Keep `data-testid="model-usage-badge"` on `sm+`.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `npx vitest run src/components/ModelPicker.test.tsx`

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/components/ModelPicker.tsx src/components/ModelPicker.test.tsx
git commit -m "feat(ui): add searchable model picker with latest and refresh"
```

---

### Task 5: Loading, error, and mobile states

**Files:**
- Modify: `src/components/ModelPicker.tsx`
- Modify: `src/components/ModelPicker.test.tsx`

**Interfaces:**
- Add `data-testid="model-picker-loading"`, `model-picker-error`, `model-picker-empty`, `model-refresh-error`.
- Display “Updated just now / Xm ago / Xh ago / Xd ago” from `fetchedAt`.
- Show `stale` with a “Cached” badge and a Refresh button.

- [ ] **Step 1: Write the failing tests**

```tsx
it('shows cached state and last-updated time', async () => {
  // catalog stale: true, fetchedAt: now - 2h
  expect(await screen.findByText(/cached/i)).toBeInTheDocument();
  expect(screen.getByText(/2h ago/i)).toBeInTheDocument();
});
```

- [ ] **Step 2: Run to verify it fails**
- [ ] **Step 3: Implement the states and relative-time formatter**
- [ ] **Step 4: Run to verify it passes**
- [ ] **Step 5: Commit**

```bash
git commit -am "feat(ui): add model freshness and error states"
```

---

### Task 6: Regression and phone verification

- [ ] `npx vitest run src/components/ModelPicker.test.tsx src/lib/core/client.test.ts`
- [ ] `cd apps/orchestrator && uv run --extra dev pytest tests/test_providers.py tests/test_models_usage.py tests/test_api.py -q`
- [ ] `npm run build && node scripts/check-static-export.mjs`
- [ ] On the phone: open the picker with 500+ models, search, select a duplicate ID from another provider, refresh while offline, and confirm the list stays usable.
- [ ] Commit any test-only fixes.

## Self-Review

- **Spec coverage:** Tasks 1–2 add metadata/freshness/refresh; Task 3 maps it; Tasks 4–5 build the searchable UI and states; Task 6 verifies.
- **Type consistency:** `CatalogSnapshot`, `released_at`, `featured`, `fetched_at`, `stale` are introduced once and reused.
- **Review Focus:** Each risk has a test or phone check.
