# Movement Enhancements — Design

Date: 2026-11-29
Status: approved for implementation by owner instruction ("all 3 … proceed")
Branch: `feat/movement`

## Intent

The movement archive records walks and runs natively (Android foreground service,
1 Hz GPS, upload to the core) and only lets the owner inspect them **after** a
session ends. This project closes the loop while the walk is happening and adds
the missing "before" step:

1. **Now** — live positional awareness: where am I, which way am I facing,
   how far have I gone, at what pace.
2. **Plan** — build a route before walking it (start, end, and shaping points),
   save it, then follow it with live guidance.
3. **History** — a cleaner, more dynamic archive UI where attributes are one
   tap away and the map is interactive.

All three keep the product's privacy stance: no third-party tiles, no Google
Maps, no analytics, coordinates never written to audit logs.

## Users and moments

- **Mid-walk check** — "Am I still on my usual loop? How far in am I?" Pull the
  phone out, open Movement → Now, see a dot, a trail, live stats, and a heading.
- **Before leaving** — "I want to walk 5 km through the park, not the shortest
  way." Open Plan, tap the park path, drag a point to the core host the exact path,
  save it as "Park loop", walk it while the line and next turn stay on screen.
- **After the walk** — "Was I faster on the second half?" Open History, expand
  the card's attributes, open the session, tap the route or a split to see the
  numbers at that point; scrub the chart and watch the dot move.

## Goals

- Live map + live stats during recording on the Android app, gracefully
  degrading to browser geolocation outside it.
- Route planning with 2–25 ordered waypoints, road/path snapping, drag-to-adjust,
  saved routes, and a follow view with live progress, next-step text, off-route
  warning, and arrival detection.
- A History/Now/Plan shell with a more tactile UI: segmented filters, expandable
  session cards, clickable summary stats, map popups, route direction chevrons,
  and chart-linked playback.
- Everything testable with Vitest (JS) and pytest (core); Android Kotlin changes
  are compile-checked by review only (no JDK/SDK in this environment).

## Non-goals

- Turn-by-turn voice navigation, rerouting, or Google-Maps-grade lane guidance.
- Background web tracking (browser page hidden); native recording remains the
  only guaranteed background path.
- Offline map downloads, elevation-aware routing, or multi-day route planning.
- Social sharing, accounts, or cloud sync of planned routes.

## Anti-goals

- A route planner that silently draws straight lines and calls it a walking
  route without telling the user.
- A live view that lies about position when the signal is stale.
- UI that hides recording controls behind more taps than today.
- Any change to the existing session-ingest contract or raw-sample retention.

## Shared decisions

| Decision | Choice | Why |
|---|---|---|
| Map | Existing MapLibre GL 6 + self-hosted PMTiles | No new third-party requests; style/CSP unchanged |
| Live source in Android | Native `position` plugin event at fix rate | Reuses the recorder's fused GPS, no duplicate permission flow |
| Live source elsewhere | `navigator.geolocation.watchPosition` | Browser/PWA parity for dev and desktop |
| Live backfill | `GET /v1/movement/sessions/{id}/samples` on mount/foreground | Covers events missed while the WebView was frozen |
| Routing | Server-side proxy to an OSRM-compatible foot router (default FOSSGIS `routed-foot`, configurable) | Keeps CSP `connect-src 'self'`, hides provider config, self-hostable |
| Routing fallback | Client-side straight-line route with a visible "unsnapped" badge | Still usable offline; honest about the limitation |
| Planned routes | New `movement_planned_routes` table + `/v1/movement/routes` API | Same core storage/auth as sessions and places |
| UI navigation | `Now / Plan / History` tabs in `MovementShell`, hash state | One static page, keeps deep links, no new Next route |
| Direction cues | GeoJSON chevron polygons along the line | No sprite/glyph dependency in the sprite-free style |

CSP note: route planning never calls a routing host from the browser; only the
core does. The `movementCsp()` allow-list therefore stays `'self'` + core.

---

## Feature A — Now (live positional awareness)

### Experience

While recording:

- Full-width map, auto-follow camera at ~16.5 zoom, live breadcrumb trail.
- Position dot + accuracy ring + heading triangle; heading comes from GPS
  bearing when available, otherwise from the last movement vector.
- Live tiles: elapsed, distance, current pace (rolling 30 s, smoothed), points.
- State pill: `Recording`, `Paused`, `Waiting for GPS`, `No signal` (stale fix
  older than 10 s).
- Controls: Pause / Resume / Finish. Finish stops the session, refreshes the
  archive, and opens the new session detail.
- Follow pauses when the user drags the map; a "Re-center" chip appears.
- If the WebView was backgrounded or the page reloaded, the view backfills the
  current session's samples from the core and resumes from live events.

While idle:

- Map shows the last known browser location (if permission granted) or a
  calm empty state with the setup checklist and a primary Start button.
- "Find me" requests a one-shot position; denied/unavailable states are
  explained and never block starting a walk.
- Recording setup moves here behind a "Setup" disclosure, so recording
  controls are the first thing seen.

### Technical

- Kotlin `MovementPlugin`: new `position` event (payload: `sessionId`, `seq`,
  `tMs`, `lat`, `lon`, `eleM`, `speedMps`, `headingDeg`, `accuracyM`), emitted
  from `WalkRecorderService.onFix` at every accepted fix. No Rust event-listener
  changes needed (base `Plugin.registerListener` is generic).
- JS bridge: `MovementPosition` type, `onPosition` listener, normalization that
  drops non-finite / out-of-range values. Browser fallback normalizes the same
  shape with `source: 'browser'`.
- `useLiveTrack` hook:
  - subscribes to native positions when `isMovementNativeAvailable()` and a
    session is recording;
  - otherwise (explicitly enabled) watches browser geolocation;
  - appends fixes, dropping teleports (>12 m/s implied between fixes), and
    exposes `{points, last, distanceM, elapsedS, paceSecKm, stale}`;
  - polls/backfills samples on mount + `visibilitychange`.
- `NowView` renders `LiveMapCanvas` + stats + controls. Map layer set:
  track line, accuracy polygon, dot, heading triangle, all GeoJSON; follow is a
  camera effect, not a layer.
- `MovementMapCanvas` gains optional `live` props (track, last fix, follow) so
  detail view and live view share one renderer.
- Permission/staleness copy is explicit; no fake location.

### Edge cases

- GPS permission revoked mid-walk → stale pill + native error surfaced; trail
  remains.
- No fix yet → skeleton dot hidden, "Waiting for GPS" pill, timer still runs.
- WebView reloaded mid-walk → `get_state` returns session id; backfill restores
  the trail.
- Paused session → dot keeps updating (raw fixes continue) but stats freeze;
  pill says Paused.
- Finish succeeds → navigate to `/movement/session?id=…`; refresh fails →
  stay on Now with a retry toast.

---

## Feature B — Plan (route planning and guidance)

### Experience

Plan tab:

- Map fills the section; "Tap the map to add your start, then your destination."
- Every further tap appends a shaping point; the route re-snaps on foot paths.
- Start/end/via markers are draggable; tapping a marker selects it; Undo and
  Clear are always visible.
- Summary bar: distance, estimated walking time, "Snapped" or "Direct line"
  badge. If routing fails, the line is drawn direct between points and the badge
  says why (offline / router unavailable).
- Save: name field (default `Walk · 29 Nov`), Save; saved routes list below,
  each row with name, distance, duration, and a small SVG trace. Tap → open
  guidance; long-press/ellipsis → Rename/Delete.
- "Walk this" opens guidance full-width.

Guidance:

- Planned line (teal) + traveled line (orange) + live dot; auto-follow.
- Top card: next instruction ("In 120 m, turn left onto Park Lane"), with
  fallbacks to "Continue on the path".
- Bottom stats: remaining distance, elapsed, distance off route.
- Off-route: >40 m from the line for >10 s → amber banner "You're 60 m off the
  route"; clears when back within 25 m.
- Arrival: within 25 m of the destination → "You're here" and total time.
- Recording is opt-in: a small "Record" button starts the native session;
  then a "Finish" button appears. Guidance itself works without recording.
- Exit asks nothing; route stays saved.

### Technical

Core:

- Migration `0021_planned_routes.sql`:
  `movement_planned_routes(id, user_id, name, profile, waypoints_json,
  geometry_json, steps_json, distance_m, duration_s, created_at, updated_at)`.
- `PlannedRouteRepo` (BaseRepo pattern): create/get/list/rename/delete, user
  scoped, geometry validated (LineString, ≥2 positions, finite, size cap).
- API under `/v1/movement/routes`:
  - `POST /plan` → validates 2–25 waypoints, rate-limits, proxies to
    `MOVEMENT_ROUTER_URL` (default `https://routing.openstreetmap.de/routed-foot`,
    env override) with `route/v1/foot/{lon,lat;…}?overview=full&geometries=geojson&steps=true`,
    8 s timeout. Response: geometry, distanceM, durationS, steps, snapped
    waypoints, provider. 502 `router_unavailable` on failure.
  - `GET /routes`, `POST /routes`, `GET/PATCH/DELETE /routes/{id}`.
- Step shape: `{index, distanceM, durationS, name, type, modifier, location}`;
  instruction text is generated client-side (no new dependency).
- Privacy: no coordinates or names in audit entries; request logging stays at
  the existing level.

Web:

- `src/lib/movement/geo.ts` (pure, tested): haversine, path length, nearest
  point on polyline, cumulative distances, route progress, off-route distance,
  chevron polygons, simple instruction text, straight-line fallback builder.
- `PlannerMapCanvas` (client-only, same MapLibre bootstrap as session map):
  click-to-add, draggable markers, selected marker highlight, route line,
  fit-to-route, follow toggle.
- `RoutePlanner` component: waypoint state, debounced plan request with abort,
  save/rename/delete, saved-route list, empty/error states.
- `RouteGuide` component: live track, traveled slice of the route, next-step
  card, off-route banner, arrival, optional recording controls.
- API client + types additions in `src/lib/movement/api.ts` / `types.ts`.

### Edge cases

- Router down/offline → direct-line fallback, save still allowed, badge honest.
- Waypoints <2 → Save/Plan disabled with helper text.
- Duplicate consecutive points → collapsed before request.
- Dragging a marker during an in-flight plan → abort previous request.
- Route deleted while guiding → keep the in-memory route, show "unsaved".
- Live position not on route (started at home, drove to start) → progress clamps
  to 0 and off-route banner shows until reaching the line.
- Very long route (>50 km) → plan allowed, guidance warns distance only.

---

## Feature C — History and shell overhaul

### Experience

Shell:

- Sticky header: `Now | Plan | History` segmented tabs with counts/badges
  (live dot on Now while recording, saved-route count on Plan). Hash deep links
  (`#now`, `#plan`, `#history`), default History.
- Setup moves to Now; History loses the setup block, gaining vertical space.
- Consistent page header, refined footer, safe areas kept.

History:

- Hero summary: three clickable tiles (Moving time, Distance, Active days) with
  a caption naming the selected period; tapping a tile scrolls to / highlights
  the matching weekly bar and sets the WeekStrip selection.
- WeekStrip: bars are buttons; selected week is highlighted; sessions list
  filters to that week; "All weeks" resets. Week bar tooltips include
  distance/moving time on hover/focus.
- Filters: segmented control with counts (`All 12 · Walks 9 · Runs 3 ·
  Unsure 2`), animated active pill; Dismissed moves to a collapsed section.
- Session cards: whole card is a link (as today) plus an expand chevron button
  (`aria-expanded`) revealing a stat grid: moving time, elapsed, pace, ascent,
  steps, cadence, source, confidence, time of day. Expand does not navigate.
  Hover lift, active press, focus ring; reduced-motion honored.
- Empty/loading/error states: friendlier copy and skeletons that match the new
  card shape.

Session detail:

- Sticky summary strip with four stat tiles; tiles are buttons that scroll to
  map/splits/chart and pulse the target section.
- Route map: direction chevrons every ~150 m; tap the line → popup with the
  nearest sample (elapsed, distance so far, pace, elevation); chart cursor still
  moves the marker; new Play button animates the marker along the route at
  ~10× and syncs the chart cursor.
- Chart: metric toggle (Speed / Elevation) with accessible pressed state;
  keeps uPlot cursor behavior.
- Splits: each row is a button; selecting highlights that kilometre on the map
  and shows its stats; selecting again clears.
- Places/notes actions unchanged; delete keep the existing alertdialog pattern.

### Technical

- `MovementShell` becomes the tab host; `NowView`, `PlanView`, `HistoryView`
  are separate components. History keeps the current data-fetch/filter logic
  (request-generation guard) but extracts the list/card rendering.
- `SessionCard` gains `expanded` state + stat grid; route polling not added
  (no per-card geometry fetch).
- `MovementMapCanvas` additions (backwards compatible): `chevrons`,
  `selectedSegment`, `onRouteClick(sampleIndex)`, `playbackPoint`, `live`.
  Popup uses `setText`/DOM content only, never `setHTML` with data.
- `SessionDetail` owns playback (rAF), pixel-ratio-safe map resize, and
  segment selection; splits pass cumulative distance ranges.
- Styling uses existing CSS variables/classes (`card`, `btn-*`,
  `input-field`, `potato-*`) plus Tailwind; no new UI dependency.

### Accessibility

- Tabs use `role="tablist"`/`aria-selected` and arrow-key support.
- Expand buttons carry `aria-expanded` + `aria-controls`.
- Charts/maps remain supplementary; every map-only datum is available as text.
- Color is never the only signal (badges carry text, off-route banner text).

---

## Testing strategy

- **Unit (Vitest):** geo math, chevrons, instruction text, live-track reducer
  (teleport/stale), route planner fallback, API normalizers.
- **Component (Testing Library):** tab switching/hash, filter counts, card
  expand, Now recording/paused/stale states with a mocked bridge, planner
  add/drag/save/error flows with a mocked API, guidance progress/off-route/
  arrival, detail metric toggle + split selection (map canvas mocked).
- **Core (pytest):** repository CRUD + ownership scoping, plan endpoint success/
  validation/provider failure (httpx mock), route save/list/patch/delete,
  migration applies cleanly.
- **Build gates:** `npm run test`, `npm run build` (Next static export),
  `npm run lint` on touched files, `ruff check` + `pytest` for the core.
- **Manual:** Android live event cannot be compiled here (no JDK/SDK); ship the
  Kotlin change with a small, reviewable surface and verify the JS side with a
  mocked native event. Note this explicitly in the handoff.

## Rollout

- No feature flag: new tabs are additive; existing archive URLs keep working.
- Planned routes are new tables/endpoints; no backfill.
- If the routing host is unreachable, the UI degrades to direct lines; no
  recording path touches the router.

## Open decisions settled by the builder

- Period selection drives the summary copy; the underlying `/summary` request
  keeps its current default until the user picks a week (client-side filter for
  week selection, no new summary API).
- Route thumbnails are client-drawn SVG from stored geometry; no tile or
  screenshot service.
- Instruction text maps OSRM maneuver types to short imperative strings; full
  `osrm-text-instructions` parity is out of scope.
