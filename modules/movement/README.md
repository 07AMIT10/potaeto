# Movement

Repository docs: [Architecture](../../docs/ARCHITECTURE.md) · [Patterns](../../docs/PATTERNS.md) · [Module guide](../../docs/MODULE_GUIDE.md) · [Module catalog](../../docs/MODULES.md).

Movement owns the private activity archive: phone/watch capture, idempotent
session ingest, GPX/TCX import, the deterministic metrics pipeline, places and
route labels, analytics, planned walking routes, self-hosted maps, and read-only
agent tools.

## Owned surfaces

- Backend: `apps/orchestrator/app/modules/movement/`
- Backend tests: `apps/orchestrator/tests/test_movement_*.py`
- Frontend: `src/modules/movement/`, `src/app/movement/` (`page.tsx`, `session/page.tsx`)
- Native recorder: `src-tauri/plugins/tauri-plugin-movement/`
- Map assets/ops: `deploy/map/style.json`, `deploy/Caddyfile` `/map/*`,
  `scripts/movement-map-extract.sh`, `scripts/movement-map-terrain-extract.sh`
- Manifest: `modules/movement/module.toml` (depends on `wearables`; no frontend deps)

## Public API

Backend exports (`apps/orchestrator/app/modules/movement/__init__.py`):

- `movement_settings()` — runtime settings (raw dir, map style, timezone, foot router).
- Domain values: `Session`, `Point`, `Split`, `Event`, `Place`, `PlannedRoute`,
  `Derived`, `deg_to_e7`, `e7_to_deg`.

### HTTP API (`/v1/movement`, device auth via `require_device`)

- **Ingest:** `POST /sessions` (idempotent pending envelope),
  `POST /sessions/{id}/points` (≤1000 points/chunk, idempotent on `seq`),
  `POST /sessions/{id}/events` (≤1000 events, payload ≤4 KiB),
  `POST /sessions/{id}/complete` (run pipeline, dedupe, promote/discard).
- **Review:** `GET /sessions` (filters `from/to/kind/status/place_id/q`,
  pagination), `GET /sessions/{id}` (laps, events, place), `PATCH /sessions/{id}`
  (note/kind/route_label/status/place), `DELETE /sessions/{id}` (hard delete,
  idempotent, audited ids only), `POST /sessions/{id}/recompute`.
- **Analytics:** `GET /summary?period=week|month|year|all` (or explicit
  `from/to`, `tz`), `GET /trend?weeks=&tz=`, `GET /records?tz=`.
- **Tracks/export:** `GET /sessions/{id}/route.geojson` (full line +
  endpoints), `GET /routes.geojson` (bulk overview FeatureCollection),
  `GET /sessions/{id}/samples` (decimated chart series, ≤10k points, optional
  cumulative `distance_m`), `GET /sessions/{id}/export.gpx` (metadata-stripped).
- **Places:** `GET/POST /places`, `PATCH/DELETE /places/{id}`.
- **Import:** `POST /import` (multipart GPX/TCX, ≤5 MB, dedupe by hash/overlap).
- **Planned routes:** `POST /routes/plan` (server-side OSRM foot proxy, 2–25
  waypoints), `GET/POST /routes`, `GET/PATCH/DELETE /routes/{id}`.

### Frontend API/UI

- `src/modules/movement/lib/api.ts` — `MovementApi` wrapping the core client,
  normalizing snake_case wire rows into camelCase types.
- `src/modules/movement/lib/types.ts` — sessions, splits, events, places,
  samples, routes, planned routes, records/trends/summaries.
- `src/modules/movement/lib/geo.ts`, `format.ts`, `useLiveTrack.ts` — pure geo
  utilities (haversine, path progress, chevrons, instructions, straight-line
  fallback), formatting, and live-track state (native positions or browser
  geolocation, teleport dropping, backfill).
- Components (`src/modules/movement/components/`): `MovementShell` (hash tabs
  Now/Plan/History), `NowView` + `CaptureSetup` + `MovementMap`, `PlanView` +
  `RoutePlanner`/`RouteGuide`/`PlannerMapCanvas`, `HistoryView` + `SessionCard`
  + `WeekStrip` + `UnsureInbox`, `SessionDetail` + `SessionChart` + `SplitsTable`
  + `PlacePicker`, `MovementOverview`, `MovementRouteCard`.
- Public frontend entry `src/modules/movement/index.ts` exports
  `loadMovementBridge` and bridge types (consumed by `journal`).
- Native bridge `src/modules/movement/native/movement.ts`: lazy, web-safe Tauri
  plugin calls (`configure`, `arm`, `disarm`, `sync_armed`, `start`, `stop`,
  `pause`, `resume`, `get_state`, permission/settings helpers) and `state` /
  `position` events.

### Agent tools (`tools.py`, interactive-only via `include_movement`)

Read-only and capped: `movement_list`, `movement_get`, `movement_summary`,
`movement_compare`, `movement_trend`, `movement_records`, `movement_places`,
`movement_route`. Tools inject `user_id`, return compact scalars/cards (never
raw points or coordinates), and return stable error envelopes instead of raising.
The kernel appends the movement prompt only when the sentinel `movement_route`
tool is registered.

## Key concepts

- **Silent archive:** movement data reaches a chat reply only through explicit
  interactive tool calls; background agents never get movement tools and the
  system prompt carries no movement data.
- **Immutable raw ledger:** points/events are append-only in SQLite; derived
  numbers/laps are recomputable and versioned by `pipeline_ver`.
- **Outcomes and dedupe:** automatic sessions can be `recorded`, `candidate`
  (Unsure inbox), or discarded; explicit tap/manual/import sessions follow the
  explicit-intent rule. Overlapping duplicates use precedence
  `tap/manual > import > auto`.
- **Self-hosted maps:** MapLibre GL + Protomaps PMTiles served by Caddy from
  `/opt/potaeto/maps`; the regional bounding box is untracked configuration and
  never enters the repo.
- **Wearable fusion:** missing steps/cadence/HR/elevation can be filled from
  public `wearables` data/chunks without overwriting phone values.

## Commands

```bash
python3 scripts/modules.py test movement                   # backend + frontend
python3 scripts/modules.py test movement --backend
(cd apps/orchestrator && uv run --extra dev pytest tests/test_movement_api.py -q)
(cd apps/orchestrator && uv run --extra dev pytest tests/test_movement_pipeline.py -q)
npx vitest run src/modules/movement
(cd src-tauri && cargo check)
python3 scripts/check_boundaries.py
bash scripts/check-pii.sh
```

`scripts/movement-spike.sh` is the on-device capture measurement helper; see
`docs/capture.md`. Imported raw files and the phone recorder require an
on-device/HIL checklist, not unit tests alone.

## Docs index

- [DESIGN.md](DESIGN.md) — architecture, schema, pipeline, flows, API, flags.
- [PATTERNS.md](PATTERNS.md) — module-specific patterns, invariants, pitfalls.
- [AGENTS.md](AGENTS.md) — how an agent should work in this module.
- [docs/movement-design.md](docs/movement-design.md) — original v1 design and capture/UX rationale.
- [docs/movement-plan.md](docs/movement-plan.md) — v1 implementation plan.
- [docs/movement-enhancements-design.md](docs/movement-enhancements-design.md) — Now/Plan/History shell design.
- [docs/movement-enhancements-plan.md](docs/movement-enhancements-plan.md) — enhancements implementation plan and verification notes.
- [docs/frontend-pack-plan.md](docs/frontend-pack-plan.md) — frontend playback/route/card work plan.
- [docs/phases-2-3-plan.md](docs/phases-2-3-plan.md) — terrain, overview heatmap, cursor distance plan.
- [docs/capture.md](docs/capture.md) — automatic capture detector, permissions, spike procedure.
- [docs/map.md](docs/map.md) — self-hosted PMTiles/DEM/style/Caddy runbook and bbox privacy rule.

> Files under `docs/` are dated historical designs/specs/plans for this module; many retain pre-module paths (for example `app/...` or `src/lib/...`). Treat the current code, this README, and `DESIGN.md` as authoritative; use dated files for rationale, invariants, and rollout history.
