# Movement Frontend Pack Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Ship the frontend-only Movement enhancements on existing core data: long-session stride fix, cursor readout (speed/pace/elevation), pause/gap event markers, animated replay with scrub + chart sync, optional camera follow, speed-coloured route, and map-click place creation — in the shared Next.js UI that serves both web and the Tauri Android app.

**Architecture:** One shared `cursorIndex` playhead in `SessionDetail` drives chart (uPlot), map marker (MapLibre GeoJSON source), and readout; replay is a rAF clock advancing that playhead by wall-time × rate. Speed colour is a MapLibre `line-gradient` (`lineMetrics` + `line-progress`) over a line built from decimated samples, so speed↔vertex alignment is exact by construction. No core API change, no Android (Kotlin) change in this plan.

**Tech Stack:** Next.js 16.4.6 (check `node_modules/next/dist/docs/` before coding), React 19.3, maplibre-gl ^6.19.0, pmtiles ^4.5.0, uPlot ^1.6.32, Vitest + Testing Library.

**Spec:** `modules/movement/docs/movement-design.md` (non-goals honoured: no estimated values, no snapping, no geocoding) + 2026-12-15 research synthesis (adopted-items table; rejected items Valhalla/OSRM map-matching, Photon/Nominatim, Martin, Planetiler, deck.gl, Leaflet/OpenLayers/Cesium stay rejected).

## Global Constraints

- "Nothing is estimated": missing values render `—`, never zero or a guessed number (`src/lib/movement/format.ts:5-6` doctrine).
- Recorded line is truth: gradients/replay never alter route geometry, distance, or ascent; colour is display-only.
- Same-origin only: no new external hosts, fonts, tiles, or analytics (`movementCsp`, `MovementMap.tsx:48-64` unchanged unless a task says otherwise).
- MapLibre stays client-only (`next/dynamic`, `ssr:false`), worker pinned at `/maplibre/maplibre-gl-worker.js`; WebGL2-unavailable keeps the SVG grid fallback.
- Speed shown on chart/route is the core's 21s-smoothed stored speed; label derived pace as smoothed where copy implies precision.
- Repo privacy rule (`docs/PII_POLICY.md`): run `scripts/check-pii.sh` before every commit; no bbox/hosts/PII in code, tests, or commits.
- This plan is Phase 1 of 3. Phase 2 (terrain DEM asset/track: separate plan) and Phase 3 (bulk `routes.geojson` heatmap endpoint + exact cumulative distance in samples response: separate plan) are NOT in this plan.

## Review Focus

- Session longer than 3000 samples at 1 Hz (>~50 min): today chart/cursor silently stop at the tail; any replay/colour work must cover the whole session or explicitly say it does not.
- GPX/TCX import with no device speed (all `speedMps=null`): route must fall back to single orange, never a rainbow of nulls-as-zero.
- Paused/gap intervals (irregular `tMs`): replay must advance by time, not `index++`, or pauses play at wrong speed.
- Replay in background tab / component unmount / StrictMode double-mount: rAF loop must stop; no leaked loops, no map-after-remove calls.
- User pans/zooms mid-replay: camera follow must not fight the user; follow defaults off and yields permanently on `dragstart`.
- All-null elevation import: readout shows `—` for elevation; ascent stays whatever core computed (0), unchanged.

---

### Task 1: Preflight + stride auto-fit for long sessions

**Files:**
- Modify: `src/components/movement/SessionDetail.tsx:218-234` (`load()` Promise.allSettled block), `:164` state area
- Test: `src/components/movement/session.test.tsx` (existing samples fixtures `:149`, cursor tests `:449-523`)

**Interfaces:**
- Consumes: `MovementApi.samples(id, {stride, maxPoints})` (`src/lib/movement/api.ts:497-514`, returns `{samples, stride}`); `detail.pointCount` (`MovementSessionDetail.pointCount`).
- Produces: `samplesStride: number` state in `SessionDetail` (retained for Tasks 4/6); samples fetched with fitting stride.

- [ ] **Step 1: Read Next 16 docs relevant to this plan** — skim `node_modules/next/dist/docs/01-app` guides for client components / dynamic import; note any deprecation vs current `dynamic(ssr:false)` usage in `MovementMap.tsx:71-74`. No code change from this step unless a deprecation requires it.
- [ ] **Step 2: Baseline** — Run: `npx vitest run src/components/movement/` — Expected: all pass. Then `scripts/check-pii.sh` clean.
- [ ] **Step 3: Write failing test** — fixture session with `pointCount: 12000`; assert `api.samples` requested with `stride: 4, maxPoints: 3000` and the returned stride is retained (expose via existing render path the test already inspects; if retention is state-only, assert through Task 6's helper input instead — do not add test-only DOM).
- [ ] **Step 4: Run test to verify it fails** — Run: `npx vitest run src/components/movement/session.test.tsx` — Expected: FAIL (stride 1 requested today).
- [ ] **Step 5: Implement** — in `load()`: `const stride = Math.max(1, Math.ceil((detail.pointCount || 3000) / 3000))`; pass `{stride, maxPoints: 3000}`; `setSamplesStride(result.stride)`; keep existing `.slice(0, 3000)`. Note in a code comment: core smooths after decimation (`api/movement.py:1548-1551`), time-weighted window still applies.
- [ ] **Step 6: Run tests** — `npx vitest run src/components/movement/` PASS.
- [ ] **Step 7: Commit** — `scripts/check-pii.sh && git commit -m "fix(movement): auto-fit samples stride so long sessions keep their tail"`

### Task 2: Cursor readout — speed, pace, elevation

**Files:**
- Modify: `src/components/movement/SessionChart.tsx:183-201`
- Test: `src/components/movement/session.test.tsx:507-523` (existing `'At 1:00'` assertion at `:521`)

**Interfaces:**
- Consumes: `cursorSample: MovementSample` (`types.ts:144-150`); `format.pace(secPerKm)` and `format.duration` (`src/lib/movement/format.ts`).
- Produces: readout text only; no new props.

- [ ] **Step 1: Write failing tests** — cursor on sample `{speedMps: 2.5, eleM: 812}` → readout contains `9 km/h` (2.5×3.6), `6:40 /km` pace, `812 m`, and elapsed time; cursor on `{speedMps: null, eleM: null}` → em-dash for those fields, never `0`.
- [ ] **Step 2: Run to verify fail** — `npx vitest run src/components/movement/session.test.tsx -t cursor` FAIL.
- [ ] **Step 3: Implement** — extend the template at `SessionChart.tsx:198-200`: elapsed · speed km/h (`—` if null) · pace via `pace(1000/speedMps)` · elevation `Math.round(eleM) m` (`—` if null). Keep `data-testid="chart-cursor"`.
- [ ] **Step 4: Run tests** — PASS (update the `:521` assertion to the new format).
- [ ] **Step 5: Commit** — `feat(movement): show speed, pace and elevation at chart cursor`

### Task 3: Event markers — pause/resume/gps_gap chips synced to cursor

**Files:**
- Modify: `src/components/movement/SessionChart.tsx` (new optional props + chips row), `src/components/movement/SessionDetail.tsx:564-568` (pass `session.events`)
- Test: `src/components/movement/session.test.tsx`

**Interfaces:**
- Consumes: `MovementEvent {tMs, kind}` (`types.ts:76-80`); `onCursor(index|null)` already passed to chart.
- Produces: `SessionChartProps.events?: MovementEvent[]`. Chip click → nearest sample index by `tMs` → `onCursor(idx)`.

- [ ] **Step 1: Write failing tests** — detail fixture with a `pause` event at sample k's `tMs`: chip labelled with kind + elapsed time renders; clicking it sets chart readout to that sample (`chart-cursor` shows its elapsed time). No events → no chips row.
- [ ] **Step 2: Run to verify fail.**
- [ ] **Step 3: Implement** — chips row under the chart container (buttons, `min-h-11` touch target); nearest-index via linear scan over `points` (≤3000). Map dots deferred — chips only in this task (note in PR description).
- [ ] **Step 4: Run tests** — `npx vitest run src/components/movement/` PASS.
- [ ] **Step 5: Commit** — `feat(movement): surface pause/gap events as cursor chips on session chart`

### Task 4: Replay — play/pause/scrub/rate + imperative chart sync

**Files:**
- Modify: `src/components/movement/SessionDetail.tsx` (state `:159-188`, render `:556-568`), `src/components/movement/SessionChart.tsx` (retain `xs` in a ref; new effect after resize effect `:162-181`)
- Test: `src/components/movement/session.test.tsx` (uPlot mock `setCursor` `:90-96`; use fake timers / mocked rAF consistent with existing tests)

**Interfaces:**
- Consumes: `cursorIndex`, `handleCursor` (RAF-coalesced) `SessionDetail.tsx:176-182`; uPlot `plot.setCursor({left, top}, fireHook?)` + `plot.valToPos(val, scaleKey)` (installed `uPlot.d.ts`).
- Produces: `playing: boolean`, `rate: 1|2|5|10` state; scrub `<input type=range min=0 max=samples.length-1>` wired to `setCursorIndex` directly.

- [ ] **Step 1: Write failing tests** — (a) Play pressed → cursor advances with mocked timers and readout time increases; Pause stops it; reaching last sample stops playback; unmount while playing → rAF cancelled (no further cursor updates after unmount). (b) Scrub input change → readout + `map-cursor` testid element present. (c) External `cursorIndex` change (via scrub) calls uPlot mock `setCursor` with `fireHook=false` (assert no `onCursor` echo loop): the mock must record the second argument.
- [ ] **Step 2: Run to verify fail.**
- [ ] **Step 3: Implement playback** — rAF loop in `SessionDetail`: track last timestamp; target time += dt×rate; binary/linear search nearest sample by `tMs` (advance by time, not index); stop at end (`setPlaying(false)`); cancel on unmount and on `visibilitychange` hidden; guard StrictMode double-effect via existing `requestRef`/cleanup pattern. Controls row between map and chart: Play/Pause button (`min-h-11`), rate select, scrub range.
- [ ] **Step 4: Implement chart sync** — retain `xs` array in a ref in `SessionChart`; effect on `cursorIndex`: if plot exists and idx valid, `plot.setCursor({left: plot.valToPos(xs[idx], 'x'), top: <current cursor top or 0>}, false)`.
- [ ] **Step 5: Run tests** — PASS, incl. existing touch-cursor tests `:486-505` (pointer path still fires hook).
- [ ] **Step 6: Commit** — `feat(movement): animated replay with scrub, rate and two-way chart sync`

### Task 5: Camera follow (optional, default off)

**Files:**
- Modify: `src/components/movement/MovementMapCanvas.tsx:106-114` (props), `:267-285` (cursor effect); `src/components/movement/MovementMap.tsx:157-168,307-313` (prop drilling); `src/components/movement/SessionDetail.tsx:159 area` (state), `:556-562` (pass-through)
- Test: `src/components/movement/session.test.tsx` (MapLibre mock `:31-54` — add `easeTo`/`getBounds` fns; instances already captured)

**Interfaces:**
- Consumes: `samples`, `cursorIndex`, MapLibre `map.getBounds().contains([lon,lat])`, `map.easeTo({center, duration: 250})`, `map.on('dragstart', …)`.
- Produces: `follow: boolean` prop chain `SessionDetail → MovementMapProps.follow → MovementMapCanvasProps.follow`; a Follow toggle beside replay controls (Task 4).

- [ ] **Step 1: Write failing tests** — follow on + cursor outside mock bounds → `easeTo` called with sample lon/lat; follow on + inside bounds → no `easeTo`; `dragstart` fired → follow turns off (toggle state reflects it via callback prop `onFollowChange`).
- [ ] **Step 2: Run to verify fail.**
- [ ] **Step 3: Implement** — in cursor effect, after `setData`: if `follow && !bounds.contains(...)` then `easeTo`. Register one `dragstart` listener in the load handler calling `onFollowChange?.(false)`. SVG fallback: no-op (whole route always framed).
- [ ] **Step 4: Run tests** — PASS.
- [ ] **Step 5: Commit** — `feat(movement): optional camera follow during replay`

### Task 6: Speed-coloured route (samples-built line + line-gradient)

**Files:**
- Modify: `src/components/movement/MovementMapCanvas.tsx` — helper beside `lineCoordinates:73-81`, source creation `:176-180`, line layer `:182-193`, load effect `:170-176`
- Test: `src/components/movement/session.test.tsx` (mock captures `addSource`/`addLayer` args `:32-44`)

**Interfaces:**
- Consumes: `samples: MovementSample[]` with core-smoothed `speedMps` (may be `null`); route start/end Point features for endpoint circles (unchanged layer `:194-213`).
- Produces: pure helpers `speedGradientStops(samples): Array<[number, string]>` and `colourForSpeed(mps: number | null): string` (exported for tests); route source built from samples with `lineMetrics: true`.

- [ ] **Step 1: Write failing tests** — (a) helper: mixed speeds → stops monotonic non-decreasing in [0,1], first stop 0, last stop 1, duplicate progress (stationary samples) collapsed; all-null speeds → single-stop fallback signal (empty stops array). (b) mock assertions: `addSource('movement-route', {lineMetrics: true, …})`; line layer paint has `line-gradient`; all-null session → plain `line-color: '#ed751a'`, no gradient.
- [ ] **Step 2: Run to verify fail.**
- [ ] **Step 3: Implement helper** — cumulative haversine distance over samples → progress fractions; per-sample colour via fixed global scale (comparable across activities): `null → last non-null colour (or orange if none yet)`, stops: `0 → #64748b` (stopped), `0.8 → #2f8f83`, `1.8 → #7fb069`… define final 5-stop table in code from m/s: 0 slate, 1.4 teal `#2f8f83`, 2.5 amber `#e8a33d`, 3.5 orange `#ed751a`, 5+ red `#dc2626`; `colourForSpeed` interpolates between stops. Bin stops: emit at most one stop per colour-bucket boundary + endpoints (keep expression small), sorted, duplicates removed.
- [ ] **Step 4: Implement layer** — build route LineString from samples `[lon,lat]`; keep start/end points from `route` features as separate endpoint source data merged into same source collection. Source: `{type:'geojson', lineMetrics:true, data}`. Line paint: `'line-gradient': ['interpolate',['linear'],['line-progress'], …stops.flat()]` when stops non-empty else existing `'line-color'`. **Also add a `setData` effect on the route source** mirroring the cursor effect (`:267-285`) so samples arriving after mount rebuild the line (load effect deps are `[style]` only, `:262-265` — do not change that contract). Fallback SVG in `MovementMap.tsx` stays single orange (graceful degradation, note in PR).
- [ ] **Step 5: Run tests** — PASS; full movement suite PASS.
- [ ] **Step 6: Commit** — `feat(movement): colour route by smoothed speed via line-gradient`

### Task 7: Map-click place creation + radius/kind form

**Files:**
- Modify: `src/components/movement/MovementMapCanvas.tsx` (optional `onMapClick?(lat, lon)` prop, `map.on('click')` in load handler), `src/components/movement/MovementMap.tsx:157-168,307-313` (drilling), `src/components/movement/SessionDetail.tsx:367-390` (`createPlace`), `src/components/movement/PlacePicker.tsx:82-113`
- Test: `src/components/movement/session.test.tsx` (place tests `:356-447`), `src/components/movement/map-style.test.ts` untouched

**Interfaces:**
- Consumes: `MovementPlaceInput {name, lat, lon, radiusM?, kind?}` (`types.ts:254-260`); `api.createPlace` already accepts them (`api.ts:318-327`).
- Produces: `pendingPlacePoint: {lat, lon} | null` state in `SessionDetail`; PlacePicker create-form centre = pending point ?? session start; radius/kind inputs passed through on create.

- [ ] **Step 1: Write failing tests** — mock map click `{lngLat:{lat,lon}}` → `createPlace` called with clicked coords (not session start); radius/kind fields in create form reach `api.createPlace`; no click → existing start-based behaviour unchanged (existing tests `:356-447` still pass).
- [ ] **Step 2: Run to verify fail.**
- [ ] **Step 3: Implement** — Canvas click handler (only registered when prop present); drilling through `MovementMap`; `PlacePicker` gains optional `centreOverride` + radius/kind inputs in create form with existing defaults (150 m / `place`).
- [ ] **Step 4: Run tests** — `npx vitest run src/components/movement/` PASS.
- [ ] **Step 5: Commit** — `feat(movement): create and edit places from map click with radius/kind`

### Task 8: Verification + handoff

- [ ] **Step 1:** `npx vitest run src/components/movement/ src/lib/movement/` PASS; `npx tsc --noEmit` PASS (or project's configured typecheck); `npm run lint` PASS.
- [ ] **Step 2:** `npm run build` PASS (static export `out/` is what Tauri ships).
- [ ] **Step 3:** Visual verification (parallel QA agents, see ledger ruling): `npm run build` static `out/`, serve the PWA (`npm start` / `npx serve out`), drive headless Chrome (system `google-chrome` and/or cached Playwright Chromium under `~/.cache/ms-playwright`) against a core seeded with a *fixture* session (temp DB, no real user data in screenshots): desktop + mobile-viewport screenshots of movement list and session detail; assert replay controls/scrub/rate render, chart canvas non-blank, route renders (MapLibre basemap if a local PMTiles extract is reachable, else the SVG fallback — either is a pass if intentional), no console errors on load. Screenshot PNGs go to the SDD workspace (git-ignored), never committed.
- [ ] **Step 4:** Device QA checklist recorded in PR description (not automated): Android WebView — replay smoothness, touch scrub on chart, map-click place, WebGL2 fallback still shows SVG route. Fixes from QA are follow-up commits, not scope creep here.
- [ ] **Step 5:** `scripts/check-pii.sh` clean; `agent-memory journal` with branch/PR summary.
- [ ] **Step 6:** Final reviewer pass per execution method; note Phase 2 (terrain) and Phase 3 (heatmap core endpoint + cumulative distance) as separate plans to write, with the `physical_line` v4 basemap-refresh audit as a Phase 2 blocker.

## Out of scope (explicit)

Android Kotlin (`src-tauri/plugins/tauri-plugin-movement/**`) — no change; the APK only needs a rebuild to ship the new frontend. Core API/schema — no change in Phase 1. MapLibre 6.19→6.22 upgrade + worker `.mjs` migration — separate task after Phase 1 device QA. Manual laps, HR/cadence capture, barometer elevation — need new captured data; not adopted. Valhalla/OSRM/BRouter/Photon/Nominatim/Martin/Planetiler/deck.gl — rejected in research, do not implement.
