# Movement Phases 2–3 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Phase 2 — 3D terrain on the Movement map (Mapterhorn terrarium PMTiles, same static Caddy serving, runtime `setTerrain` toggle). Phase 3 — personal overview/heatmap (new bulk `routes.geojson` core endpoint, cumulative distance-at-cursor from the core) plus phone device QA for the whole pack.

**Architecture:** Terrain is a display-only `raster-dem` PMTiles source (no server process, no stats impact); the deployed style gains the source, MapLibre terrain is toggled at runtime so 2D stays default. Phase 3 adds two core read endpoints computed from stored points (no schema change, no new captured data) and an overview view that reuses the existing `MovementMap` generalized to multi-feature collections, with a native MapLibre `heatmap` layer mode.

**Tech Stack:** Next.js 16.4.6, React 19.3, maplibre-gl ^6.19.0, pmtiles ^4.5.0, uPlot; FastAPI core (`apps/orchestrator`), SQLite; PMTiles CLI (extract tooling only); Mapterhorn planet PMTiles (terrarium, z0–12); Vitest, pytest.

**Spec:** `modules/movement/docs/movement-design.md` (non-goals: nothing estimated, no snapping/geocoding) + Phase 1 plan `modules/movement/docs/frontend-pack-plan.md` (this plan continues on the same branch/PR after Phase 1).

## Global Constraints

- "Nothing is estimated": terrain never feeds stats; cumulative distance comes from the core pipeline pass, never frontend-guessed; missing values `—`.
- Same-origin only; no new hosts/fonts/tiles at runtime. Terrain PMTiles served from the existing Caddy `/map/*.pmtiles` handler (no Caddy change).
- Privacy: map bbox/hosts only in untracked env on the server (`scripts/check-pii.sh` clean before every commit; no coordinates in repo, tests, screenshots, or commits). Test extracts use a public city-centre fixture bbox passed via shell env, never committed.
- MapLibre client-only (`ssr:false` dynamic), worker pinned `/maplibre/maplibre-gl-worker.js`; WebGL2-unavailable or missing DEM source → flat 2D/fallback exactly as today.
- Phase 2 tasks first (P2-T1..T5), then Phase 3 tasks (P3-T1..T5). Overview reuses the Phase 2 terrain toggle via the shared `MovementMap`.
- Bulk endpoint defaults to `status=recorded` only — candidate/dismissed sessions never appear as real activity. All endpoints stay `require_device` + user-scoped like existing movement handlers.

## Review Focus

- Terrain source present in style but PMTiles missing/404 on server: map must stay usable flat (no permanent fallback flip from a DEM fetch error if avoidable; if MapLibre `error` flips it, toggle must hide gracefully).
- Tauri origin rewriting: `tiles: [...]` arrays are NOT rewritten by today's `rewriteSources` — a relative DEM `tiles` URL would resolve against the Tauri bundle. This is the Phase 2 gating bug.
- Bulk endpoint on a large archive: total-points budget enforced server-side; per-route stride derived from each session's `point_count`.
- Cumulative distance drift: core value must match pipeline distance semantics (gated segments), or be explicitly the plain geodesic cumulative — implementer reads `pipeline.py` gating and states the choice in the report; frontend must not recompute it.
- Overview with hundreds of sessions: payload bounded by server caps; heatmap derives points from the same capped payload (no second fetch).

---

## Phase 2 — Terrain

### Task 1 (P2-T1): `tiles[]` origin rewriting in mapStyle

**Files:**
- Modify: `src/components/movement/mapStyle.ts:102-148` (`rewriteSources`, `rewriteMapStyle`)
- Test: `src/components/movement/map-style.test.ts` (rewrite describe ~`:102-139`)

**Interfaces:**
- Consumes: style sources possibly carrying `tiles: string[]` (raster-dem) instead of/in addition to `url`.
- Produces: every string in a source's `tiles` array passed through existing `resolveMapAssetUrl(url, origin)`; `url` handling unchanged.

- [ ] **Step 1: Failing test** — style with raster-dem source `{tiles:["pmtiles:///map/terrain.pmtiles/{z}/{x}/{y}", "/map/dem2/{z}/{x}/{y}"]}` + origin `https://core.example` → tiles become `pmtiles://https://core.example/map/terrain.pmtiles/{z}/{x}/{y}` and `https://core.example/map/dem2/{z}/{x}/{y}` (placeholder braces preserved — rewriting is prefix-only via existing helper).
- [ ] **Step 2: Run to verify fail.**
- [ ] **Step 3: Implement** — in `rewriteSources`, when `source.tiles` is an array, map each string entry through `resolveMapAssetUrl`; leave non-strings untouched. Keep the function pure/non-mutating.
- [ ] **Step 4: Run tests** — `npx vitest run src/components/movement/map-style.test.ts` PASS.
- [ ] **Step 5: Commit** — `fix(movement): rewrite raster-dem tiles URLs to core origin`

### Task 2 (P2-T2): DEM source in deployed basemap style

**Files:**
- Modify: `deploy/map/style.json` (sources after `:16`)
- Test: `src/components/movement/map-style.test.ts` — add a source-file assertion in the existing pattern (~`:214-229` reads source files): parse `deploy/map/style.json`, assert `sources.dem` exists with `type:"raster-dem"`, `encoding:"terrarium"`, `tileSize:512`, `maxzoom:12`, tiles containing a `pmtiles:///map/…terrain….pmtiles/{z}/{x}/{y}` entry, and an attribution mentioning Copernicus/Mapterhorn.

**Interfaces:**
- Produces: source id `dem` used by P2-T4 (`map.setTerrain({source:"dem", …})`). No root-level `"terrain"` key (runtime toggle only, 2D stays default).

- [ ] **Step 1: Failing test** (as above).
- [ ] **Step 2: Implement** — add to `sources`: `"dem": {"type":"raster-dem","encoding":"terrarium","tileSize":512,"maxzoom":12,"tiles":["pmtiles:///map/terrain.pmtiles/{z}/{x}/{y}"],"attribution":"Terrain: Mapterhorn / Copernicus DEM GLO-30 (DLR, Airbus via EU/ESA) © OpenStreetMap"}`. Do not add hillshade/terrain layers in this task.
- [ ] **Step 3: Run tests** PASS.
- [ ] **Step 4: Commit** — `feat(movement): add self-hosted DEM source to basemap style`

### Task 3 (P2-T3): Terrain extract script + docs

**Files:**
- Create: `scripts/movement-map-terrain-extract.sh`
- Modify: `modules/movement/docs/map.md` (terrain section)
- Test: shell verification steps below (repo has no shell-test harness for the vector extract script; mirror its conventions exactly)

**Interfaces:**
- Consumes: bbox from the SAME untracked env as `scripts/movement-map-extract.sh` (read that script first and reuse its env-var names/file; do not invent a second bbox source). Source archive constant: `https://download.mapterhorn.com/planet.pmtiles`.
- Produces: `/opt/potaeto/maps/terrain.pmtiles` (env-overridable output like the vector script), via `pmtiles extract <source> <out> --bbox=… --maxzoom=12`, then `pmtiles verify` + `pmtiles show`; `--dry-run` prints the extract size without downloading (pass through pmtiles `--dry-run`); refuses to run with unset bbox; atomic `.partial` write like the vector script; no coordinates printed beyond what pmtiles itself prints in dry-run on the operator's machine (never committed).

- [ ] **Step 1:** Read `scripts/movement-map-extract.sh` fully; mirror structure/flags/env handling.
- [ ] **Step 2: Implement script.**
- [ ] **Step 3: Verify** — install pmtiles CLI into `/tmp/opencode/bin` if absent (release binary from protomaps/go-pmtiles GitHub), then: (a) unset bbox → script refuses, exit≠0; (b) `MOVEMENT_MAP_BBOX=<public fixture bbox via env>` + `--dry-run` → prints extract size, downloads nothing; (c) real small extract to `/tmp` output path with a tight public bbox (e.g. 0.2° box) → `verify`/`show` succeed, file is a few MB. Record all three outputs in report; fixture bbox itself may appear in the report file (workspace only, never committed — report lives in git-ignored SDD workspace).
- [ ] **Step 4: Docs** — `modules/movement/docs/map.md`: terrain extract command, same Caddy handler serves it (no Caddy change), attribution strings, size guidance (z12 cap; metro-scale ≈ single-digit MB — state as estimate), and the standing warning to audit `vector_layers` (incl. `physical_line` removal in Protomaps v4) before any vector re-extract.
- [ ] **Step 5: Commit** — `feat(movement): add terrain PMTiles extract script and docs` (script + docs only; no binary committed).

### Task 4 (P2-T4): Runtime terrain toggle (2D default)

**Files:**
- Modify: `src/components/movement/MovementMapCanvas.tsx` (props `:106-114`, load handler, new effect), `src/components/movement/MovementMap.tsx` (props `:157-168`, toggle UI near attribution `:314-321`, pass-through `:307-313`)
- Test: `src/components/movement/session.test.tsx` (MapLibre mock `:31-54` — add `setTerrain` recorder)

**Interfaces:**
- Consumes: style source id `dem` (P2-T2); `loaded.style.sources` inspection in `MovementMap`.
- Produces: `terrainEnabled?: boolean` (default false) on both `MovementMapProps` and `MovementMapCanvasProps`; `MovementMap` renders a `3D` toggle button ONLY when the loaded style actually has a `dem` source; Canvas effect: enabled + `map.getSource('dem')` → `map.setTerrain({source:'dem',exaggeration:1.4})` and pitch to 60 if currently <30; disabled → `map.setTerrain(null)` and pitch 0. If source missing at effect time, no-op (never throws, never triggers fallback).

- [ ] **Step 1: Failing tests** — (a) style without dem → no toggle rendered; (b) style with dem → toggle present, click → mock `setTerrain` called with `{source:'dem',exaggeration:1.4}`; click again → `setTerrain(null)`; (c) enabled but mock `getSource('dem')` undefined → no throw/no setTerrain.
- [ ] **Step 2: Run to verify fail.**
- [ ] **Step 3: Implement** per Interfaces. Toggle button styling matches attribution chip; `aria-pressed`; min touch target where layout allows. Note: overlay button sits inside the map container div in `MovementMap` (not inside Canvas).
- [ ] **Step 4: Run tests** — full movement suite PASS (Phase 1 follow/replay tests unaffected).
- [ ] **Step 5: Commit** — `feat(movement): add 3D terrain toggle to session map`

### Task 5 (P2-T5): Phase 2 verification

- [ ] **Step 1:** `npx vitest run src/components/movement/ src/lib/movement/` + `npx tsc --noEmit` PASS.
- [ ] **Step 2:** `npm run build` PASS (real node_modules in worktree; if symlink restored, build in main checkout instead and note it).
- [ ] **Step 3:** Visual (in final QA wave): serve built PWA with a test DEM: place test `terrain.pmtiles` (P2-T3 fixture) + a fixture style copy (dem-only background style under `out/map/` for the screenshot only — shipped style unchanged) → screenshot detail with terrain ON (pitched relief visible) and OFF; desktop + mobile. Record limitation that shipped-style+vector+terrain combined rendering is device-QA verified.

---

## Phase 3 — Overview heatmap + exact cursor distance

### Task 6 (P3-T1): Cumulative distance in samples response (core)

**Files:**
- Modify: `apps/orchestrator/app/api/movement.py` (`SampleResponse` ~`:684-691`, `get_samples` ~`:1533-1564`), reuse geodesic/gating helpers from `apps/orchestrator/app/movement/pipeline.py` (read `_speed_series`/`_elevation_gain` region first)
- Test: `apps/orchestrator/tests/test_movement_analytics_api.py` (samples tests ~`:515-605`)

**Interfaces:**
- Produces: every sample row gains `distance_m: float` — cumulative metres at that sample's `seq`, computed over the full stored sequence in the same pass that returns decimated rows (not by summing decimated segments). Monotonic non-decreasing; first stored point = 0.0.
- **Semantics ruling to state in report:** match pipeline gating (accuracy/speed/jump gates) if a reusable helper exists; otherwise plain geodesic cumulative over stored seq order, explicitly reported. Frontend never recomputes.

- [ ] **Step 1: Failing tests** — fixture points at known lat increments (1e-4° ≈ 11.1 m): assert cumulative values at seq 0/1/2; stride=2 returns cumulative at even seqs (full-res cumulative, not decimated-sum); values monotonic.
- [ ] **Step 2: Run to verify fail** — `pytest apps/orchestrator/tests/test_movement_analytics_api.py -k sample` (venv: symlink main checkout `apps/orchestrator/.venv` into worktree if absent; PATH prefix incl. node bin not needed for pytest).
- [ ] **Step 3: Implement** minimal: load full sequence via existing repo call (respect `MAX_POINTS_LIMIT`), compute cumulative array, index by seq for returned rows.
- [ ] **Step 4: Run tests** PASS (existing samples tests still pass; smoothed-speed behaviour untouched).
- [ ] **Step 5: Commit** — `feat(movement): include cumulative distance in samples response`

### Task 7 (P3-T2): Bulk routes endpoint (core)

**Files:**
- Modify: `apps/orchestrator/app/api/movement.py` (new handler after `get_route_geojson` ~`:1530`); reuse `SessionRepo.list`/`list_points` patterns from existing handlers
- Test: `apps/orchestrator/tests/test_movement_analytics_api.py` (auth/foreign patterns ~`:152`, `:607-632`)

**Interfaces:**
- Produces: `GET /v1/movement/routes.geojson` (top-level — NOT under `/sessions/` to avoid `{id}` collision) with query: `status` (default `recorded`), `from`/`to` (local dates, same semantics as list), `kind` optional, `max_points_per_route` (default 500, hard cap 2000), total budget constant (e.g. 200_000 points across all routes).
- Response: GeoJSON `FeatureCollection` of LineString features `[lon,lat]` (drop elevation for payload size) with properties `{activity_id, started_at, kind, point_count}` where `point_count` = points actually returned for that route; foreign members `{"session_count": N, "truncated": bool, "total_points": M}`. Per-route stride = `ceil(session.point_count / max_points_per_route)` via `list_points(stride=…, limit=…)`. Sessions beyond the total budget: stop adding, `truncated=true`. No coords for candidate/dismissed unless explicitly requested via `status` (same vocabulary as list endpoint).
- Handler uses the same `require_device` + `user_id` scoping as neighbours; foreign data indistinguishable (existing audit rule).

- [ ] **Step 1: Failing tests** — two recorded sessions + one candidate + one foreign user's session: default response contains exactly the two recorded with capped points; `status=candidate` returns only candidate; per-route cap respected with stride>1 for a large session; truncation flag set when budget exceeded (small budget via cap params/monkeypatched constant as existing tests do); unauthenticated → existing auth error shape.
- [ ] **Step 2: Run to verify fail.**
- [ ] **Step 3: Implement** handler per Interfaces.
- [ ] **Step 4: Run tests** PASS.
- [ ] **Step 5: Commit** — `feat(movement): add bulk routes.geojson endpoint for overview`

### Task 8 (P3-T3): Frontend API + types for distance and bulk routes

**Files:**
- Modify: `src/lib/movement/types.ts` (`MovementSample:144-150`, route feature props `:171-175`), `src/lib/movement/api.ts` (sample normalizer ~`:249`, route normalizer `:253-306`, new `routesGeoJson` beside `routeGeoJson:486-494`)
- Test: `src/lib/movement/api.test.ts` (normalizer patterns ~`:396-435`)

**Interfaces:**
- Produces: `MovementSample.distanceM: number | null` (null if core omits field — older core tolerance; never fabricated); `MovementBulkRoutes { collection: MovementRoute; sessionCount: number; truncated: boolean; totalPoints: number }`; `MovementApi.routesGeoJson(params?: {status?, from?, to?, kind?, maxPointsPerRoute?})`.

- [ ] **Step 1: Failing tests** — sample row with `distance_m` → `distanceM`; row without → `null`; bulk response normalizes features (activityId/startedAt/kind/point_count→returned count prop) and foreign members.
- [ ] **Step 2: Run to verify fail.**
- [ ] **Step 3: Implement** per Interfaces, following `routeGeoJson` patterns.
- [ ] **Step 4: Run tests** PASS.
- [ ] **Step 5: Commit** — `feat(movement): client types for cumulative distance and bulk routes`

### Task 9 (P3-T4): Overview view with lines + heatmap modes

**Files:**
- Create: `src/components/movement/MovementOverview.tsx`
- Modify: `src/components/movement/MovementShell.tsx` (view toggle List/Overview), `src/components/movement/MovementMap.tsx` (optional samples/cursor props become optional-with-defaults; fallback multi-polyline), `src/components/movement/MovementMapCanvas.tsx` (multi-feature bounds, `heatmap` prop + layer, points derivation)
- Test: `src/components/movement/movement.test.tsx`, `session.test.tsx` (mock extensions)

**Interfaces:**
- Consumes: P3-T3 `routesGeoJson`; `MovementMap` with `route=<bulk collection>`, `samples=[]`, `cursorIndex=null`, new optional `heatmap?: boolean`.
- Produces: Overview section (in MovementShell, toggle labelled `Overview`) loading recorded routes; mode toggle `Lines | Heatmap`; Canvas: when `heatmap` true, a `heatmap` layer over Point features derived from all LineString coords (weight 1) replaces line visibility; bounds fit across ALL features (generalize `lineCoordinates`/reduce); SVG fallback draws one `<polyline>` per feature and fits merged bounds (single-polyline joins between sessions are a bug). Terrain toggle (P2-T4) works here too via shared `MovementMap`. Empty (`session_count=0`) and load-failure states render explicit notes like the detail page's ancillary pattern; `truncated` shows a "showing capped routes" note.

- [ ] **Step 1: Failing tests** — (a) Canvas mock: multi-feature collection → bounds include second feature's coords; heatmap on → `addLayer` type `heatmap` with derived point source, line layer hidden/absent per design; (b) fallback: two features → two polylines (testids), no connecting segment; (c) Overview component: renders loading→routes, truncated note, empty note, failure note; mode toggle flips `heatmap` prop passed to map (mock assertion).
- [ ] **Step 2: Run to verify fail.**
- [ ] **Step 3: Implement** per Interfaces. Keep detail-page behaviour byte-identical when `heatmap` undefined/false (existing session tests are the regression gate).
- [ ] **Step 4: Run tests** — full movement suite PASS.
- [ ] **Step 5: Commit** — `feat(movement): personal overview with all-routes lines and heatmap`

### Task 10 (P3-T5): Distance at cursor in session detail

**Files:**
- Modify: `src/components/movement/SessionChart.tsx` (readout `:187-206` region), possibly `src/lib/movement/format.ts` reuse (`distance()` exists — check signature)
- Test: `src/components/movement/session.test.tsx` (cursor readout tests from Phase 1)

**Interfaces:**
- Consumes: `cursorSample.distanceM` (P3-T3). Produces: readout gains distance segment via existing formatter when non-null (`—` when null — old-core tolerance). Elapsed/speed/pace/elevation segments unchanged.

- [ ] **Step 1: Failing test** — sample with `distanceM: 1250` → readout contains `1.25 km` (per formatter); null → `—` segment.
- [ ] **Step 2: Run to verify fail.**
- [ ] **Step 3: Implement** one segment addition.
- [ ] **Step 4: Run tests** PASS.
- [ ] **Step 5: Commit** — `feat(movement): show core distance at chart cursor`

### Task 11 (P3-T6): Final verification + phone device QA

- [ ] **Step 1:** Core: `pytest apps/orchestrator/tests/test_movement_analytics_api.py` (or movement-filtered subset if full python suite is prohibitive — state which) PASS. Frontend: movement vitest + `tsc` PASS. `npm run build` PASS.
- [ ] **Step 2:** Browser visual QA (parallel lane): built PWA + fixture core (temp DB seeded via core API with ≥3 sessions incl. candidate) → screenshots: overview lines, overview heatmap, detail with distance readout; desktop + mobile; console clean except expected style-404 fallback if no local basemap.
- [ ] **Step 3:** Phone device QA (time-boxed, adb device present): with `ANDROID_HOME=$HOME/Android/Sdk` (+ JDK from system if present) attempt `npx tauri android build --debug` (or `tauri android dev --host` if build path blocked) in the worktree; if APK builds: `adb install -r`, launch, `adb exec-out screencap` screenshots of movement list/detail/overview on the real WebView, tap-scrub sanity via `adb input`. If the Android toolchain blocks (missing JDK/SDK components), record the exact blocker + the manual checklist for the owner — do not sink unbounded time. Never install over/sign anything against production identities beyond the existing dev app id already configured in `src-tauri/gen/android`.
- [ ] **Step 4:** `scripts/check-pii.sh` clean; push branch (updates PR #27); `agent-memory journal`.

## Out of scope (explicit)

Vector basemap re-extract / Protomaps v4 style migration (`physical_line` audit remains an ops warning until someone re-extracts). MapLibre 6.19→6.22 upgrade. Manual laps, HR capture, barometer, FIT import. Any routing/planning/geocoding backend. Public/shared heatmap (overview is owner-private, recorded-only by default). Committing any `.pmtiles` binary.
