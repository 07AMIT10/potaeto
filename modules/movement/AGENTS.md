# Movement — Agent Guide

## Read order

1. Repository root `AGENTS.md`, `docs/ARCHITECTURE.md`, `docs/PATTERNS.md`.
2. This file, then module `README.md`, `DESIGN.md`, `PATTERNS.md`.
3. Relevant backend code (`api.py`, `repo.py`, `pipeline.py`, `importers.py`,
   `analytics.py`, `wearable_fusion.py`, `tools.py`, `settings.py`) and/or
   frontend/native code (`src/modules/movement/`,
   `src-tauri/plugins/tauri-plugin-movement/`).
4. Relocated docs under `modules/movement/docs/` (especially `capture.md` and
   `map.md` before touching native capture or map hosting).

## Owned paths and boundaries

- Owned: `apps/orchestrator/app/modules/movement/`,
  `apps/orchestrator/tests/test_movement_*.py`, `src/modules/movement/`,
  `src/app/movement/`, `src-tauri/plugins/tauri-plugin-movement/`,
  `modules/movement/`; map assets `deploy/map/style.json`, map scripts under
  `scripts/movement-*.sh`, Caddy `/map` rules in `deploy/Caddyfile`.
- Declared dependencies (`module.toml`): backend `wearables` only; frontend
  `frontend_depends_on=[]`. Import `wearables` only via its public root
  (`from app.modules.wearables import ...`). `index.ts` is the public frontend
  entry (currently exports the native bridge loader/types for `journal`).
- Do not edit kernel hubs (`app/main.py`, `agent/factory.py`, `agent/prompts.py`,
  `src/app/page.tsx`, `src/app/layout.tsx`), generated catalogs/overlays, other
  modules, or frozen baseline migrations (`0018`/`0019`/`0021`). Register module
  wiring in `module.py`; add new schema under
  `apps/orchestrator/app/modules/movement/migrations/NNNN_*.sql`.

## Commands

```bash
python3 scripts/modules.py test movement
python3 scripts/modules.py test movement --backend
(cd apps/orchestrator && uv run --extra dev pytest tests/test_movement_api.py -q)
(cd apps/orchestrator && uv run --extra dev pytest tests/test_movement_pipeline.py -q)
npx vitest run src/modules/movement
(cd src-tauri && cargo check)
python3 scripts/modules.py check
python3 scripts/check_boundaries.py
bash scripts/check-pii.sh
```

Run module tests while iterating and the boundary/check scripts before claiming
completion. Native Android/JVM capture has no host unit suite beyond the JS
bridge tests; it needs the on-device checklist in `docs/capture.md`.

## Common recipes

- **Add/change an endpoint:** add request/response models + validation and
  rate limit in `api.py`; keep SQL in `repo.py`; scope every query by
  `ctx.user_id`; map foreign/missing to `404`; add `test_movement_api.py` /
  `test_movement_analytics_api.py` coverage. If it returns derived numbers, use
  `analytics.py` (timezone-aware local days).
- **Change the metrics pipeline:** update pinned constants in `settings.py`,
  bump `PIPELINE_VERSION` when results change, keep `compute()` pure, add
  fixture/tolerance tests in `test_movement_pipeline.py`, and verify
  `complete`/`recompute` preserve raw samples and dismissal state.
- **Schema change:** add a module migration; update `types.py`, `repo.py`, and
  repository/upgrade tests; keep `movement_samples`/`events` append-only and
  raw files content-addressed mode `0600`.
- **Tools/cards:** implement in `tools.py` with the `{"ok": ...}` error envelope,
  hard caps, no coordinates/raw points, and user scoping. Background use stays
  impossible (`_tools` returns `{}` unless `include_movement`). Card payloads
  must match the kernel `movement_route` contract.
- **Frontend view:** put API/types in `lib/` and components in
  `components/`; use client-only dynamic imports for MapLibre/uPlot, keep CSP
  self/core-only, normalize snake_case wire data at the API boundary, and add
  Vitest tests mocking network/map/native bridge.
- **Native plugin:** keep commands/events in sync with
  `src/modules/movement/native/movement.ts` and plugin README; never store
  tokens in plain prefs or log coordinates; run `cargo check` and document
  manual device verification.

## Privacy and definition of done

- Never log/audit coordinates, place names, route labels, notes, tokens, raw
  tracks, or private home-area bbox values. Never commit `.env.map`, downloaded
  map extracts, imported GPX/TCX files, or device identifiers. Use neutral
  placeholders in docs/tests.
- Done when: behavior matches `DESIGN.md`/`PATTERNS.md`, module backend +
  frontend tests pass, `modules.py check`/`check_boundaries.py`/`check-pii.sh`
  pass, new thresholds/algorithm changes are versioned and tested, and
  `README.md`/`DESIGN.md`/`docs/` are updated for API, schema, pipeline, or map
  contract changes.
