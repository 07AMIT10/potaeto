# Movement Enhancements — Implementation Plan

Date: 2026-11-29
Spec: `docs/superpowers/specs/2026-11-29-movement-enhancements-design.md`
Branch: `feat/movement`

## Ground rules

- Only the files listed per task may change; shared-file edits are sequenced.
- Every task ends with its own tests passing before handoff.
- No commits. No PII. No new runtime dependencies.
- Core tests run from `apps/orchestrator` with `.venv/bin/pytest`.
- Web tests: `npx vitest run <paths>`; build gate `npm run build`.

## Phase 1 — foundations (parallel)

### T1. Core: planned routes storage + API + router proxy

Files:
- `apps/orchestrator/app/db/migrations/0021_planned_routes.sql`
- `apps/orchestrator/app/movement/types.py` (PlannedRoute dataclass)
- `apps/orchestrator/app/db/repositories/movement.py` (append `PlannedRouteRepo`)
- `apps/orchestrator/app/movement/settings.py` (router URL/timeout)
- `apps/orchestrator/app/api/movement.py` (append route endpoints + proxy)
- `apps/orchestrator/tests/test_movement_routes_api.py` (new)

Acceptance:
- Migration applies on an empty DB and is idempotent via the runner.
- `POST /v1/movement/routes/plan` validates 2–25 waypoints, proxies OSRM,
  maps to geometry/distance/duration/steps/snapped waypoints, 502 on provider
  failure, rate-limited, no coordinates in audit.
- Saved-route CRUD scoped by user; rename caps at 80 chars; delete idempotent.
- pytest: new file + existing movement tests green.

### T2. Android: live position event + JS bridge

Files:
- `src-tauri/plugins/tauri-plugin-movement/android/src/main/java/com/potaeto/movement/MovementPlugin.kt`
- `.../WalkRecorderService.kt` (emit in `onFix`)
- `src/lib/native/movement.ts` (type, normalizer, listener)
- `src/lib/native/movement.test.ts` (new)

Acceptance:
- New `position` plugin event at every accepted fix: sessionId, seq, tMs, lat,
  lon, eleM, speedMps, headingDeg, accuracyM (nullable where absent).
- No Rust change required; base `registerListener` handles it.
- JS normalizer drops non-finite/out-of-range payloads, never throws.
- Browser runtime still rejects with `MovementUnavailableError`.
- Kotlin is review-only (no JDK in this environment) — state that.

### T3. Geo utilities

Files:
- `src/lib/movement/geo.ts` (new)
- `src/lib/movement/geo.test.ts` (new)

API: haversineM, pathLengthM, cumulativeDistancesM, nearestOnPath,
slicePath, bearingDeg, chevronFeatures, instructionText, straightLineRoute,
progressPercent. Pure, no DOM, `[lon, lat]` order, typed against
`MovementRoute`/new step shape from the spec. Tests cover each edge.

## Phase 2 — feature views (parallel, depends on T1–T3)

### T4. Now: `useLiveTrack` + `NowView` + live map

Files:
- `src/lib/movement/useLiveTrack.ts` (+ test)
- `src/components/movement/NowView.tsx` (+ test)
- `src/components/movement/LiveMapCanvas.tsx` (or additive props in
  `MovementMapCanvas.tsx` + `MovementMap.tsx`; additive only) (+ style test)
- `src/components/movement/live/*` helpers if needed

Acceptance:
- Native subscription + browser fallback + sample backfill + teleport filter.
- Stale (>10 s), waiting, paused, recording states; live stats; follow/recenter.
- Finish stops, refetches archive, navigates to the new session.
- Setup checklist rendered here (reuse `CaptureSetup` without editing it).
- Tests mock the bridge, geolocation, and map canvas; no WebGL in Vitest.

### T5. Plan: planner, saved routes, guidance

Files:
- `src/lib/movement/api.ts` (append route methods; keep existing untouched)
- `src/lib/movement/types.ts` (append planned-route/step types)
- `src/components/movement/plan/PlannerMapCanvas.tsx`
- `src/components/movement/plan/RoutePlanner.tsx` (+ test)
- `src/components/movement/plan/RouteGuide.tsx` (+ test)
- `src/components/movement/plan/RouteThumb.tsx` (+ test)
- `src/components/movement/PlanView.tsx` (+ test)

Acceptance:
- Tap to add 2–25 waypoints, drag markers, undo/clear, debounced plan with
  abort, distance/time, snapped/direct badge, save/list/rename/delete.
- Guidance: live dot, traveled/remaining, next instruction, off-route >40 m for
  10 s, arrival <25 m; optional start/finish recording.
- Offline fallback is visible and still saveable.
- Tests mock fetch and the map canvas; API normalizer tests added.

### T6. History UI: cards, week strip, filters

Files:
- `src/components/movement/HistoryView.tsx` (new; extracted list/state)
- `src/components/movement/SessionCard.tsx` (expandable attributes)
- `src/components/movement/WeekStrip.tsx` (clickable weeks + distance title)
- `src/components/movement/movement.test.tsx` (update)
- `src/components/movement/session-card` tests if extracted
- `src/components/movement/MovementShell.tsx` only if unavoidable (tabs land in T7)

Acceptance:
- Segmented filters with counts; selected week filters sessions and highlights;
  "All weeks" resets; summary tiles highlight matching week.
- Card expand shows the full stat grid without navigating; a11y expanded state;
  hover/press/focus states; skeletons updated.
- Existing filter-race guard and data fetching preserved.

## Phase 3 — integration (parallel)

### T7. Shell tabs

Files: `src/components/movement/MovementShell.tsx`, `src/app/movement/page.tsx`,
`src/components/movement/MovementShell.test.tsx` (or movement.test.tsx).

Acceptance: `Now | Plan | History` tabs with hash deep links, aria tablist,
arrow keys, live badge while recording, saved-route badge; setup moved to Now;
History is default; existing archive behavior intact. CSP for the movement page
includes the core origin (map is now on the default tab).

### T8. Session detail interactions

Files: `src/components/movement/SessionDetail.tsx`,
`src/components/movement/MovementMapCanvas.tsx` (additive), `MovementMap.tsx`,
`src/components/movement/session.test.tsx`, `SplitsTable.tsx`, `SessionChart.tsx`.

Acceptance: chevrons every ~150 m; tap route → nearest-sample popup; playback
button animates marker + chart cursor; metric toggle; split rows highlight the
segment on the map and clear on second click; all existing tests updated.

## Phase 4 — verification loop

- `npx vitest run src/components/movement src/lib/movement src/lib/native/movement.test.ts`
- `npm run build`
- `npm run lint` (touched files at minimum)
- `cd apps/orchestrator && .venv/bin/pytest tests/test_movement_routes_api.py tests/test_movement_repo.py tests/test_movement_places_api.py -q`
- `.venv/bin/ruff check app/api/movement.py app/db/repositories/movement.py app/movement tests/test_movement_routes_api.py`
- Review diffs for PII, CSP leaks, dead code; fix failures and rerun until green.
- Native Kotlin: manual review only; document the missing toolchain.

## Handoff

Summarize shipped behavior, test/build results, files, and the one known
limitation (on-device Android validation). Do not commit without owner.

## Verification results (2026-11-29)

- Web: `npx vitest run` — **113 files, 1103 tests passed** (the full suite is
  green; the unrelated ChatUI retry test is intermittently slow under load and
  passes on rerun).
- Web: `NEXT_PUBLIC_CORE_URL= npm run build` — **passed**, 19/19 static pages;
  `npx tsc --noEmit` clean.
- ESLint on touched files — **0 errors**, 8 `react-hooks/set-state-in-effect`
  warnings (effects that reset derived UI state).
- Core: **1424 passed, 4 skipped** with the optional TTS `numpy` extras
  excluded; movement suite **126 passed**; new route API file **47 passed**.
- Core: real OSRM FOSSGIS foot response mapped end-to-end (1.05 km, 6 steps,
  camelCase payload) with the production mapping function.
- Browser smoke test (headless Chrome + synthetic mock core):
  History renders and card attributes expand; Plan adds 2 waypoints,
  snaps a 242 m route, saves, and opens guidance; session detail renders
  chevrons, sample popup on route tap, split highlight, Speed/Elevation toggle,
  and Play; Now shows idle guidance and Find-me states.
- PII scan clean; `git diff --check` clean.

Branch note: this work is ported onto latest `main`; main's archive
search/pagination and migrations `0019`/`0020` are retained, and the planned
routes migration is numbered `0021`. Kotlin was compiled in the Android debug
build and exercised on-device below.

## On-device verification (2026-11-30)

Device: Android 16, arm64 test phone. Debug APK built with the repo's
Tauri 2 Android project (Kotlin compiled), installed over the existing debug
signature, and driven through the WebView DevTools socket with a synthetic core
and Android's `cmd location` test provider.

- **Build**: `npx tauri android build --debug --target aarch64` succeeded; APK
  installed and launched with 0 FATAL/ANR entries.
- **Live Now**: mocked 1 Hz GPS produced 20 m → 260 m in 30 s; MapLibre rendered
  real OSM streets (The Mall, St James's Park, Buckingham Palace), live trail,
  dot, heading arrow, accuracy ring, stats and follow camera.
- **Pause/resume**: distance froze at 270 m through a 4 s pause and resumed to
  350 m. The completed session uploaded with 400 m (mock core applies the same
  teleport/accuracy rules as the pipeline).
- **Screen lock/background**: a 15 s lock kept the foreground service recording;
  the WebView resumed and backfilled the trail.
- **Plan**: tapping the street map added 2 waypoints, snapped a 73 m route,
  saved it, and updated the shell badge; the planner now centers on the last
  saved route or latest walk instead of `[0, 0]`.
- **Guidance**: native recording inside guidance showed progress 3 → 12,
  "In 262 m, turn left onto The Mall", remaining distance, off-route at **88 m**
  after moving away, and cleared to **0 m** after returning to the line.
- **Detail**: street basemap, route line, start/end, chevrons, tap-to-sample
  popup (elapsed/distance/pace/elevation), split highlight, Speed/Elevation
  toggle and Play all work on-device.
- **Issues found on-device and fixed**: paused fixes kept inflating distance;
  the planner opened over the Gulf of Guinea; the sample popup used MapLibre's
  white default (white background with the app's light text, unreadable on the
  map). The popup is now a themed dark card with light values, while the
  basemap stays light. `img-src` now also allows the core origin so a
  self-hosted raster basemap can render without a third-party host.
- The mock core, saved London route, and test GPS provider are test-only and
  outside the repository; the app's original cookie-based core configuration is
  restored after testing.
