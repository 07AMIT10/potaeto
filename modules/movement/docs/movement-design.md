# Movement v1 — Design

**Status:** proposed
**Date:** 2026-11-23
**Product:** Potaeto
**Working name:** Movement (replaceable before UI copy is written)

## Intent

The owner walks every day and may start running. They want a private record of
those walks that lives entirely on their own hardware, and they want Potaeto to
know about them without being told.

Movement is a **silent archive**, not a coach and not a social feed. It records
walks and runs, keeps the route and the numbers, and says nothing unless asked.
When the owner does ask — in chat or by voice — Potaeto must be able to answer in
detail, with exact figures, named activities, comparisons, and a tappable route
card that opens the walk.

The success case is one sentence long: *"Po, how's my walking been?"* — and the
answer is correct, specific, and backed by a map.

## The moment

It is Sunday evening. The owner has walked six times this week. Po has said
nothing about any of them. The owner asks:

> "How far did I walk this week, compared to last?"

Po answers with the exact totals, the difference, the days walked, the longest
walk by name and date, and a route card for it. No nudge, no streak, no
"great job". If the owner asks "show me Tuesday's", the reply includes a card
that opens the route.

## Goals

1. **Automatic capture with a real route.** A walk is detected and recorded
   without touching the phone, including the GPS track.
2. **A guaranteed manual path.** Tap-to-start recording always works and is the
   highest-fidelity source.
3. **A truthful archive.** Raw data is immutable; every derived number is
   recomputable and attributable to a pipeline version.
4. **On-demand depth.** The agent can answer any question about the archive from
   tool queries — totals, trends, comparisons, specific sessions, splits,
   places, records — never from memory or estimation.
5. **A private map.** Self-hosted tiles, no third-party requests, no sharing.
6. **A review surface.** A Movement page with a calendar, session list, route
   detail, splits, and charts.
7. **Extensible.** Running is classified automatically; heart rate and watch
   imports fit the schema without a migration later.

## Non-goals (v1)

- Proactive commentary of any kind: no greetings, nudges, streaks, weekly
  recaps, or "you haven't walked today" messages.
- Writing movement data into agent memory or the system prompt automatically.
- Social features: feed, kudos, leaderboards, segments, public profiles.
- Sharing or public links. (Export/share, when added, defaults to a 500 m trim.)
- Coaching plans, training load, readiness scores, VO2max, fitness age,
  calories, HR zones.
- Heart-rate hardware and watch import. Schema fields exist; no UI or capture.
- Live tracking, navigation, offline maps on the phone.
- Multi-user or household use. All rows are `user_id`-scoped, but the product
  assumes one owner.
- Full reverse geocoding. Place names come from a small user-named places table.
- Manual activity entry and editing sessions beyond note/kind/place/label.
- Import of historical data from third-party health/activity exports.

## Constraints

- **Phone:** modern Android device (API 36+) with Google Play Services and a
  sideloaded Tauri app. OEM battery management may freeze backgrounded apps
  aggressively and free storage can be tight; onboarding explains the required
  unrestricted-battery settings and re-checks them.
- **Server:** self-hosted Linux host running FastAPI + SQLite WAL behind Caddy,
  reached over LAN or a private overlay/tunnel by the phone. Single writer,
  personal scale.
- **Frontend:** Next.js 16 static export, React 19, Tailwind. No server runtime;
  everything client-side or from the core API.
- **Privacy/OSS rule:** no personal names, emails, hostnames, home paths,
  coordinates, map bounding boxes, or device identifiers in the repo. Region
  configuration lives in untracked env/DB. `scripts/check-pii.sh` must pass.
- **No third-party runtime calls:** no public tile servers, geocoders, fonts,
  analytics, or CDNs.

### New dependencies (and why each is justified)

- Python: `geographiclib` (WGS-84 geodesic distance), `gpxpy` (GPX import).
  TCX is parsed with the standard library. FIT import arrives with watch
  support. No numpy or scipy.
- Frontend: `maplibre-gl` 6 (WebGL2, ESM-only) + `pmtiles` (route map,
  lazy-loaded), `uplot` (pace/elevation charts, ~21 KB gzip). All three are new
  to the repo.
- Nothing is added to the Rust side beyond the local Tauri plugin crate; the
  Android plugin uses platform APIs plus the Tauri Android bridge already
  present.

## Decisions already made by the owner

- Both capture modes are acceptable; automatic detection is preferred.
- The route matters. A line on a map is part of the point.
- Po stays silent unless asked.
- Answers in chat are **text plus a tappable route/map card**.
- v1 is phone-only; heart rate and watches are a later phase, recorded in scope.
- The feature belongs inside Potaeto, not a separate service.

## Decisions made by the builder (check these)

- **Auto-detected sessions are saved, not gated behind confirmation.** The owner
  said they want Po to already know. Requiring confirmation would leave the
  archive empty whenever the app is not opened. High-confidence detections are
  recorded immediately; low-confidence or ambiguous ones land in a small
  "Unsure" inbox. Any session can be dismissed or deleted.
- **Tap-to-start never asks questions.** It records at full fidelity and is
  marked `source='tap'`.
- **A persistent low-importance notification is accepted** as the price of
  automatic detection on this device. If the OEM still freezes the watcher after
  the battery exemption, automatic mode degrades to a notification-action
  prompt rather than silently failing.
- **One SQLite table set inside the existing core DB.** Per-second points are
  cheap at personal scale (~1.3 M rows and roughly 120–160 MB per year at one
  hour a day), and keeping them in the same DB makes the agent tools trivial and
  transactional.
- **No map-matching, no route snapping.** The recorded line is the truth.
- **Places, not geocoding.** The owner names a few places once (home, park,
  usual loop); sessions are labelled by nearest place within a radius.
- **Private view shows the full route.** Trimming applies only to future
  export/share, where the default is 500 m at each end.
- **Movement tools are read-only in v1.** Confirm/dismiss/delete happen in the
  Movement UI, not through the agent.
- **The layer ships with no proactive scheduler job.** Nothing in the workflow
  engine may emit movement messages.

## Architecture

```
Tauri Android app                         Home server
┌───────────────────────────┐             ┌────────────────────────────────┐
│ Kotlin movement plugin    │   chunks    │ FastAPI /v1/movement           │
│  foreground service       │ ──────────> │  ingest → immutable samples    │
│  step watcher → GNSS      │  idempotent │  metrics pipeline              │
│  Kotlin SQLite (WAL)      │             │  SQLite WAL (core DB)          │
│  uploader + acked_seq     │             │                                │
└───────────────────────────┘             │ Agent tools (read-only)        │
                                          │ ChatUI cards + /movement UI     │
                                          │ Caddy: PMTiles + static export  │
                                          └────────────────────────────────┘
```

### Capture paths

**Automatic.** A foreground service holds a low-duty step-sensor registration.
When sustained walking is detected it starts 1 Hz location, records, and at the
end uploads. Defaults (tunable after the on-device spike):

- step rate ≥ 55 spm over a 5-minute window starts a provisional recording;
- it ends after 2 minutes below 20 spm and < 0.3 m/s;
- run vs walk is classified from speed and cadence, not chosen by the user.

**Outcome rule (total order, evaluated once at completion):**

1. `discard` — automatic sessions shorter than 5 minutes **and** shorter than
   1 km. Nothing is saved; the pending row is deleted.
2. `candidate` — automatic sessions that pass (1) but whose GPS confidence is
   below 0.6, or that never reached 2 km/h for a sustained minute. These appear
   in the Unsure inbox and count in no aggregate.
3. `recorded` — everything else. Counts immediately.

A tap, manual, or imported session uses the explicit-intent rule: `recorded`
when it lasts at least 60 seconds and `discard` below that; the owner's explicit
intent overrides the automatic quality rules.

**Tap.** The owner presses start; recording begins immediately at 1 Hz and ends
on stop. Pause/resume creates events, never gaps in the raw record.

**Detection (armed).** Significant-motion and step-counter events plus a
15-minute `setAndAllowWhileIdle` watchdog. Candidate when a 30 s window has
≥ 28 steps, cadence ≥ 54 spm, and coefficient of variation ≤ 0.55. Confirm when
a 60 s window has ≥ 60 steps, cadence 60–150 spm, CV ≤ 0.45, and no pause > 5 s.
Start provisional GPS for 45 s; classify outdoor/indoor after 180 s. Shopping
and treadmill walking are real walks with poor or absent GPS, not false
positives.

**Dedupe.** Auto-detection and tap can record the same walk. On completion the
server looks for an existing `recorded`/`candidate` session whose start is within
±10 minutes and whose time overlap is > 50 %. Precedence is
`tap > import > auto`; equal precedence keeps the longer session. The loser is
hard-deleted (or the incoming session is discarded before insert) and the
surviving id is returned. Imported files are additionally deduped by
`raw_sha256` before parsing.

**Reboot.** A reboot resets `elapsedRealtimeNanos`. The pipeline detects a
backward or reset monotonic clock, inserts a `gps_gap` event, and re-anchors a
new (wall, elapsed) pair; ordering within each segment uses the monotonic clock,
and across segments uses wall time. A `BOOT_COMPLETED` receiver re-arms the
watcher (the `health` type is allowed from boot); resuming an **in-progress**
walk after boot also needs background location.

### Android service shape and permissions

- **One service, two phases.** Manifest declares
  `foregroundServiceType="health|location"`. The armed watcher starts with
  `FOREGROUND_SERVICE_TYPE_HEALTH` (its prerequisite is
  `ACTIVITY_RECOGNITION`); when a walk is confirmed the service calls
  `startForeground()` again with `HEALTH|LOCATION`. `shortService` is never used
  for this feature — the existing `KeepAliveService` timeout is what let the OEM
  freezer catch the process before.
- **Location provider:** Google Play Services' fused provider (local, no cloud)
  with a `LocationManager` fallback. This is the one GMS dependency; it does not
  send data anywhere.
- **Permissions (runtime):** `ACTIVITY_RECOGNITION`, `POST_NOTIFICATIONS`,
  `ACCESS_FINE_LOCATION` + `ACCESS_COARSE_LOCATION`, then
  `ACCESS_BACKGROUND_LOCATION` as a separate settings-page grant. Manifest also
  needs `FOREGROUND_SERVICE`, `FOREGROUND_SERVICE_HEALTH`,
  `FOREGROUND_SERVICE_LOCATION`, `RECEIVE_BOOT_COMPLETED`.
- **Why background location:** the GPS phase starts while the screen is off. If
  the owner grants only "while using the app", automatic mode degrades to a
  notification prompt and tap-to-start keeps working. The app says this plainly
  on first run instead of failing later.
- **OEM survival:** the owner must set the app's battery usage to
  *Unrestricted*, remove it from Sleeping/Deep sleeping apps, and turn off
  "Put unused apps to sleep" on some OEM Android builds. The app cannot set these;
  onboarding shows the exact screens and re-checks
  `isIgnoringBatteryOptimizations` on return.
- **Tauri lifecycle:** the Kotlin service owns recording; while armed, Rust calls
  `prevent_exit()`. The known blank-WebView-after-swipe bug is handled by
  recreating the window on resume, and the watcher is only kept alive while
  armed.

### Device durability

- One point is written every few seconds (batched), never buffered until stop.
- Each session stores an anchor pair: wall clock and `elapsedRealtimeNanos`.
  Ordering and gap detection use the monotonic clock within a segment; display
  uses UTC. A reboot resets the clock; the pipeline re-anchors (see Capture).
- On process death or service restart: resume the open session at
  `last_seq + 1`, insert a `gps_gap` event, and keep the elapsed timeline.
- Upload is chunked (`from_seq`/`to_seq`, gzip, idempotency key) and tracked with
  an `acked_seq`; retries are free and raw points are never re-sent after ack.
- Local data is deleted only after the server acknowledges the completed
  session, or after the owner deletes it on the phone.

## Data model — `app/db/migrations/0018_movement.sql`

Additive only: `CREATE TABLE IF NOT EXISTS` / `CREATE INDEX IF NOT EXISTS`.
IDs use `new_id("act")` for sessions and `new_id("plc")` for places; the `mv`
prefix is already taken by media variants.

```sql
CREATE TABLE IF NOT EXISTS movement_sessions (
    id             TEXT PRIMARY KEY,
    user_id        TEXT NOT NULL REFERENCES users(id),
    kind           TEXT NOT NULL DEFAULT 'walk'
                   CHECK (kind IN ('walk','run','other')),
    source         TEXT NOT NULL DEFAULT 'auto'
                   CHECK (source IN ('auto','tap','manual','import')),
    status         TEXT NOT NULL DEFAULT 'pending'
                   CHECK (status IN ('pending','recorded','candidate','dismissed')),
    started_at     TEXT NOT NULL,           -- UTC ISO-8601
    ended_at       TEXT NOT NULL,
    tz_offset_min  INTEGER NOT NULL DEFAULT 0,
    duration_s     INTEGER NOT NULL,        -- elapsed
    moving_s       INTEGER NOT NULL,
    distance_m     REAL NOT NULL,
    ascent_m       REAL NOT NULL DEFAULT 0,
    descent_m      REAL NOT NULL DEFAULT 0,
    avg_speed_mps  REAL,
    avg_pace_s_km  REAL,
    steps          INTEGER,
    cadence_spm    REAL,
    avg_hr         INTEGER,                 -- reserved; NULL in v1
    max_hr         INTEGER,                 -- reserved; NULL in v1
    point_count    INTEGER NOT NULL DEFAULT 0,
    confidence     REAL,
    place_id       TEXT REFERENCES movement_places(id) ON DELETE SET NULL,
    route_label    TEXT NOT NULL DEFAULT '',
    note           TEXT NOT NULL DEFAULT '',
    pipeline_ver   TEXT NOT NULL DEFAULT '1',
    raw_sha256     TEXT,                    -- imports only
    raw_format     TEXT,                    -- gpx|tcx
    device_id      TEXT,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS movement_samples (
    session_id  TEXT NOT NULL REFERENCES movement_sessions(id) ON DELETE CASCADE,
    seq         INTEGER NOT NULL,
    t_ms        INTEGER NOT NULL,           -- UTC epoch ms
    elapsed_ns  INTEGER,                    -- device monotonic
    lat_e7      INTEGER NOT NULL,
    lon_e7      INTEGER NOT NULL,
    ele_m       REAL,
    accuracy_m  REAL,
    speed_mps   REAL,
    hr          INTEGER,
    cadence_spm REAL,
    PRIMARY KEY (session_id, seq)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS movement_events (
    session_id   TEXT NOT NULL REFERENCES movement_sessions(id) ON DELETE CASCADE,
    seq          INTEGER NOT NULL,
    t_ms         INTEGER NOT NULL,
    kind         TEXT NOT NULL
                 CHECK (kind IN ('start','pause','resume','stop','gps_gap','auto_start','auto_end')),
    payload_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (session_id, seq)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS movement_laps (
    session_id  TEXT NOT NULL REFERENCES movement_sessions(id) ON DELETE CASCADE,
    idx         INTEGER NOT NULL,
    start_ms    INTEGER NOT NULL,
    end_ms      INTEGER NOT NULL,
    distance_m  REAL NOT NULL,
    duration_s  INTEGER NOT NULL,
    avg_hr      INTEGER,
    ascent_m    REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (session_id, idx)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS movement_places (
    id          TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL REFERENCES users(id),
    name        TEXT NOT NULL,
    lat_e7      INTEGER NOT NULL,
    lon_e7      INTEGER NOT NULL,
    radius_m    INTEGER NOT NULL DEFAULT 150,
    kind        TEXT NOT NULL DEFAULT 'place'
                CHECK (kind IN ('place','home','park','trail','other')),
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_movement_sessions_user_start
    ON movement_sessions(user_id, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_movement_sessions_user_status
    ON movement_sessions(user_id, status, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_movement_sessions_user_kind
    ON movement_sessions(user_id, kind, started_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_movement_sessions_raw
    ON movement_sessions(user_id, raw_sha256) WHERE raw_sha256 IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_movement_places_user
    ON movement_places(user_id, name);
```

Notes:

- SI units only (metres, seconds, m/s). Conversion happens at the view layer.
- `lat_e7`/`lon_e7` are integers (`round(deg * 1e7)`) to keep rows small and
  comparison exact.
- `movement_samples` is the raw record for captured sessions; imported files
  also keep their original bytes on disk under `<db parent>/movement/raw/<sha256>.<ext>`
  and are referenced by `raw_sha256`. Re-running the pipeline never mutates raw.
- Derived columns (`duration_s` … `avg_pace_s_km`, `point_count`) are rewritten
  by the pipeline; `pipeline_ver` records which version produced them.
- `movement_laps` holds derived splits and is rebuilt on recompute.
- Hard delete removes the session, samples, events, laps, and raw file.
  Dismissing is a status change only (`status='dismissed'`); the row stays
  available to the agent and the Dismissed view, never counts in aggregates, and
  can be restored with `status='recorded'`.
- Raw import files live under `<db parent>/movement/raw/<sha256>.<ext>` (not the
  ambiguous `data/movement/...` path), mode 0600, git-ignored and backed up.

## Metrics pipeline

Ordered, deterministic, versioned. Input is the sample stream; output is derived
session columns and laps.

1. **Normalize.** Enforce monotonic `t_ms`; convert to UTC ms; split the stream
   at gaps > 30 s without bridging distance. A backward `elapsed_ns` opens a new
   segment and a `gps_gap` event; it never reorders wall time.
2. **Gate.** Drop samples with `accuracy_m > 30`; drop implied speed > 12 m/s
   (kind-independent: walking and running never exceed it); drop a jump
   > 100 m within 5 s. Gated samples are excluded from distance but never
   deleted from raw.
3. **Distance.** Sum geodesic distances (`geographiclib`, WGS-84) between
   consecutive accepted samples in the same segment. Never sum across a
   `gps_gap`.
4. **Moving time.** Explicit pause/resume events win. Otherwise: stopped below
   0.5 m/s for ≥ 5 s, resumed above 1.0 m/s for ≥ 3 s (hysteresis). Elapsed time
   and moving time are both stored and shown.
5. **Smoothing.** A centred triangular moving average with a fixed 21 s window
   (pinned per `pipeline_ver`) for elevation, speed, and later HR display. The
   project has no numpy/scipy and does not need them for this. Distance is
   computed from gated raw points, not the smoothed series. Per-sample pace is
   never shown raw.
6. **Pace.** `avg_pace_s_km = moving_s / (distance_m / 1000)`; per-sample speed is
   shown as the same 21 s smoothed series. Pace is displayed prominently for
   runs, secondarily for walks.
7. **Elevation.** Hysteresis: add when elevation exceeds the reference by 2 m
   (barometer) or 10 m (GPS-only); reset when it falls below by the same margin.
   No barometer in v1 → 10 m threshold.
8. **Splits.** 1 km boundaries by cumulative distance with linear time
   interpolation; final partial split kept. Laps are derived, not user-authored.
9. **Classification.** `run` when sustained cadence > 150 spm **or** smoothed
   speed ≥ 2.5 m/s for at least 60 s; `walk` when cadence < 135 and speed
   < 2.0 m/s; otherwise default to `walk` (v1 simplification; no interval
   detection). One session has one kind.
10. **Confidence and outcome.** `confidence = accepted_samples / total_samples`
    (0..1). Apply the capture outcome rule: discard, candidate, or recorded.
    `confidence < 0.6` yields `candidate` for automatic sessions; tap sessions
    are recorded when ≥ 60 s. `status` is written here, not by the API layer.
    A `discard` outcome is transient and never persisted; the API deletes the
    pending row. A gap or reboot discovered during normalisation produces a
    `gps_gap` event that the API persists with the session.
11. **Place label (server-side, after the pipeline).** A place claims the session
    when at least 2 of the first 3 accepted fixes fall inside its radius; resolve
    overlaps by containment, then nearest centre, then smaller radius. Never
    inferred from online services.
12. **Recompute.** `POST /v1/movement/sessions/{id}/recompute` (device-auth) and
    an import-time run. Recompute writes derived fields and laps only; it does
    not change a session that the owner manually dismissed.

Known traps this pipeline avoids: summing raw consecutive pairs (inflates
distance), averaging per-sample pace (meaningless), bridging pauses/tunnels,
summing every positive elevation delta (10× inflation), and sample-count HR/time
aggregation instead of time-weighted.

## Places and route labels

- The owner can name a place from any session ("this is the lake") or create one
  directly. Name, centre, radius (default 150 m), kind.
- Overlapping places resolve to the nearest centre, tie-break by smaller radius.
- Deleting a place is a hard delete; sessions keep their history and
  `place_id` becomes NULL (`ON DELETE SET NULL`). Recompute re-resolves labels.
- `route_label` is free text ("morning loop") and is display-only; no route
  matching in v1.
- No geocoder, no address lookup, no external place data.

## Backend API — `app/api/movement.py`

`router = APIRouter(prefix="/v1/movement", tags=["movement"])`, registered in
`app/main.py` next to the other routers. Every route uses `require_device` /
`AuthContext` and `ctx.user_id`; no body-supplied user id. Snake_case on the
wire; the frontend normalizes to camelCase.

Ingest:

- `POST /sessions` → create a **pending** session envelope. The client supplies
  an `act_…` id (or the server creates one with `new_id("act")`). Idempotent
  upsert on the id: creating the same id again returns the existing session and
  its `acked_seq`. Nothing pending is visible in aggregates.
- `POST /sessions/{id}/points` → body `{from_seq, to_seq, points[]}` gzip;
  `INSERT … ON CONFLICT(session_id, seq) DO NOTHING` in one transaction; returns
  `{acked_through, received}`. Idempotent key is `{id}:{from_seq}-{to_seq}`.
  Rate-limited per device (`movement:{device_id}`, 60/min).
- `POST /sessions/{id}/complete` → body `{ended_at, point_count, sha256?}`;
  validates count, runs the pipeline and dedupe, promotes to
  `recorded|candidate` or deletes a discarded session, and returns
  `{status, session, surviving_id?}`.
- `POST /import` → multipart GPX/TCX; stores raw bytes, creates a session,
  runs the pipeline, dedupes by `raw_sha256` then by overlap. (FIT import
  arrives with watch support.)

Read:

- `GET /sessions?from=&to=&kind=&status=&place_id=&q=&limit=&cursor=` —
  defaults to `status=recorded`; `q` matches note, route label, and place name.
- `GET /sessions/{id}` → session, derived stats, laps, events, place, card hint.
- `GET /sessions/{id}/route.geojson?max_points=` → LineString + start/end
  points, full route (trim is deferred to the share feature).
- `GET /sessions/{id}/samples?stride=1&max_points=3000` → decimated series for
  charts only; `max_points` capped at 10 000.
- `GET /summary?period=week|month|year|all` or `?from=&to=&tz=` → totals, active
  days, longest session, averages, candidate count.
- `GET /trend?weeks=12&metric=minutes|distance|active_days&tz=` → weekly series.
- `GET /records?tz=` → longest duration, longest distance, fastest run pace over
  ≥ 1 km. Each record names its activity id and date.
- `GET /places`, `POST /places`, `PATCH /places/{id}`, `DELETE /places/{id}`
  (hard delete, idempotent, `ON DELETE SET NULL`).

Write:

- `PATCH /sessions/{id}` → note, kind, place_id, route_label, status
  (`recorded|candidate|dismissed`); dismissing is a status change only, and
  `status=recorded` restores a dismissed session. Because the repo ignores
  `None`, clearing is explicit: `place_id=""` and `route_label=""` clear the
  field; omitting them leaves it unchanged. The same convention covers
  `note=""`.
- `DELETE /sessions/{id}` → hard delete + raw file removal + one audit row with
  the id and device only. Idempotent.
- `POST /sessions/{id}/recompute`.

Export (minimum, privacy-safe):

- `GET /sessions/{id}/export.gpx` → GPX without device names, serial numbers, or
  metadata beyond time; coordinates exactly as recorded.

Owner timezone: `GET /summary`, `/trend`, `/records`, and the agent tools accept
`tz` (IANA name). When omitted they use `POTAETO_MOVEMENT_TZ`, then the server's
local zone. Weeks start on Monday. An **active day** is a local date with at
least one `recorded` session whose `moving_s ≥ 300`. Totals and trends sum
`moving_s`; the UI shows `duration_s` beside it. `pending`, `candidate`, and
`dismissed` sessions never count in totals; a candidate count is reported
separately.

Validation and limits: sample count per chunk ≤ 1000; session duration ≤ 24 h;
`limit` clamped 1..100; `max_points` 2..10000; malformed dates → 422; foreign ids
→ 404.

## Agent tools — `app/tools/movement.py`

`MovementTools(conn)` with `as_tool_map()`, registered in the agent factory
alongside the existing tool groups. Read-only in v1. The loop injects and hides
`user_id`; errors return `{"ok": False, "error": ..., "message": ...}`.

- `movement_list(from=None, to=None, kind=None, place=None, status="recorded",
  limit=10)` → compact rows: id, date, kind, duration, distance, place label,
  route label. `status` may be `recorded`, `candidate`, or `dismissed`; `all`
  includes every non-pending state.
- `movement_get(activity_id)` → full summary, splits, note, place, event flags.
  Works for any non-pending status. Never returns raw points.
- `movement_summary(period="week", tz=None)` → totals, active days, longest,
  averages, and `candidate_count`. Excludes pending, candidate, and dismissed
  from every total.
- `movement_compare(from_a, to_a, from_b, to_b, tz=None)` → two summaries +
  deltas.
- `movement_trend(weeks=12, metric="minutes", tz=None)` → weekly series.
- `movement_records(kind=None)` → personal bests with dates and activity ids.
- `movement_places()` → named places with visit counts.
- `movement_route(activity_id)` → `{"ok": true, "activity_id", ...,
  "cards": [{"type": "movement_route", ...}]}`. The card is a reference, not map
  data.
- `movement_urgency` is not a tool; candidates are surfaced by `candidate_count`
  and the Unsure inbox, never by a proactive message.

Rules:

- Date ranges accept ISO dates or relative phrases resolved by the model
  ("last week" → explicit range); the tool returns the explicit dates it used.
- Output caps: list ≤ 20 rows, note ≤ 400 chars, splits ≤ 20.
- A foreign or missing id is indistinguishable (`not_found`).
- The prompt must say that candidate sessions are unconfirmed and never included
  in totals unless the owner asks about the Unsure list.

## Prompt — `app/agent/prompts.py`

`MOVEMENT_INSTRUCTION` is included in `build_system_prompt` only when a movement
tool is registered. It tells the model:

- The archive is silent. Never mention walking, running, routes, steps, or
  activity totals unless the owner asks about them. Never open a conversation
  with them. Never add them to memory.
- Answer only from tool results. Never estimate, interpolate, or recall a number
  from earlier context when a tool can answer.
- Use explicit dates. Name the specific activity and its date.
- When describing a single activity, include a route card; when comparing, keep
  it to the numbers.
- Do not give medical, injury, or training-prescription advice. State what the
  data shows.
- Voice: two or three short sentences; the card carries the map.

**Non-interference:** movement tools are not part of the proactive workflow
engine, the daily briefing, or memory extraction. `build_tool_registry` is shared
with `TaskEngine` and the scheduler's `JobRunner`, so availability alone would
expose them to scheduled LLM/tool steps. The factory therefore takes an explicit
`include_movement` flag: chat turns pass `True`; the task engine, job runner,
and background profiles pass `False`. A test asserts the background registry
contains no movement tool.

## Frontend

New modules under `src/lib/movement/` and `src/components/movement/`:

- Types: camelCase `MovementSession`, `MovementSummary`, `MovementTrend`,
  `MovementSplit`, `MovementPlace`, `MovementRouteCard`.
- `MovementApi` built on `CoreClient`, mirroring the Notes/Polestar clients.
- `/movement` page: This week card (moving minutes, distance, active days),
  12-week consistency strip, filter chips (All / Walks / Runs / Unsure /
  Dismissed), day-grouped list, empty state, link to `/chat`. The Unsure inbox
  holds candidates; the Dismissed view offers Restore via PATCH.
- `/movement/session?id=...` detail page: MapLibre route, stat grid, splits
  table, pace/elevation chart with a cursor synced to a map marker, place
  picker, route label, note editor, dismiss/delete. Query-param routing only
  (static export), wrapped in `<Suspense>`.
- `MovementRouteCard` in chat: title, date, distance, duration, and a "View
  route" link, tappable to the session page. No thumbnail in v1 — card payloads
  never carry coordinates.
- Components: `MovementMap`, `RouteCard`, `SessionCard`, `WeekStrip`,
  `SplitsTable`, `SessionChart`, `UnsureInbox`, `PlacePicker`.
- Charts: uPlot (canvas, small, fast) with a synchronized cursor; if the
  existing app already standardises on another chart library, reuse it rather
  than adding a second one.
- Map: MapLibre GL JS loaded client-only, PMTiles protocol registered once,
  style and glyphs self-hosted. If tiles are unavailable, render the route on a
  plain grid with an explicit "map unavailable" state — never a blank card.
- Mobile-first, 360×640 baseline; no horizontal page scrolling; touch targets
  ≥ 44 px.
- `ChatUI.tsx` and shared navigation are wired at integration time by the
  controller; the module adds the card renderer and page links without
  restructuring chat.

### Chat card contract

The live SSE stream already carries `tool_result` frames as
`{id, name, result}` and `CoreClient.chatStream()` exposes them; `ChatUI`
currently ignores them. The card is therefore wired as follows:

- The movement tool returns `cards: [{type: "movement_route", activityId,
  title, subtitle, href}]` inside its result.
- `ChatUI` handles `tool_result` in its event loop (before `done`), reads
  `event.data.name` and `event.data.result` (the TS event types are stale —
  they say `tool_name`), and attaches the card to the current assistant
  message. Rendering happens immediately, not only after reload.
- `ChatBase` gains an optional `cards` field on `ChatMessage` and renders card
  children under the bubble, inside the app (a router `<Link>`, not a
  `target="_blank"` anchor that escapes the Tauri shell).
- **Durability:** cards also persist. `AgentLoop` passes the card references in
  the assistant message's `meta`; `MessageRepo.append` already accepts `meta`;
  `messages.meta_json` flows through `SyncRepo.record_change`. The frontend
  adds `meta`/`cards` to `CachedMessage` with a Dexie version bump, copies it in
  `SyncEngine.pull`, and maps it in the ChatUI history loader. A reload or a
  second device shows the same card.
- **Voice mode:** the default chat view is voice and has no transcript. When a
  movement card arrives in voice mode, a compact `MovementRouteCard` renders
  under `LiveCaptions`; classic mode renders it in the transcript. Voice and
  text paths share the same card data.

Card payloads stay small (ids and display strings, never coordinates).

## Map pipeline

- **Tiles:** Protomaps PMTiles regional extract, z0–14 or z0–15 (measured:
  ~13 MB for a 0.9°×0.85° region at z14, ~27 MB at z15). The bounding box lives
  in a git-ignored `.env.map` (consumed by the extract helper and systemd), never
  in `NEXT_PUBLIC_*` or the repo. Pin the Protomaps build date in the filename.
- **Out of region:** one extract is not enough outside its bounds. Grow the bbox
  from the union of tracks plus a 25–50 km margin, or add a second world z0–6
  source. `pmtiles merge` only works for disjoint zoom bands.
- **Serving:** Caddy `file_server` with HTTP range support,
  `Content-Type: application/vnd.pmtiles`, compression disabled for that path,
  versioned immutable cache headers, access restricted to LAN/Tailscale. The rule
  must be a dedicated `handle /map/*.pmtiles` before the SPA catch-all, with a
  separate `handle /map/*` for `style.json` and glyphs, and an explicit 404 on a
  missing file — otherwise the SPA fallback serves `index.html` for a missing
  tile. Tiles live outside the git tree and outside the core's writable data
  directory.
- **Style:** a local style JSON with self-hosted glyphs (four Protomaps
  fontstacks) and sprites (~12 MB total). No remote fonts, sprites, TileJSON, or
  attribution logo requests. MapLibre 6 is ESM-only and requires WebGL2; the
  static export loads it through a client-only dynamic import, registers the
  PMTiles protocol once, and sets a CSP with `worker-src 'self'`,
  `img-src 'self' data: blob:`, and `connect-src 'self'`.
- **Rendering:** MapLibre GL JS in the static export, client-only import;
  route as a GeoJSON line with start/end markers; hover/cursor sync with uPlot.
- **Attribution:** visible "© OpenStreetMap" link; no other third-party calls.
- **Fallback:** if the extract is missing or out of bounds, show the route on a
  neutral canvas and say the basemap is unavailable.

## Privacy and security

- No outbound network requests from Movement code. The only network destination
  is the owner's core (LAN/Tailscale). Verify by running the UI with egress
  blocked and watching the server/proxy logs.
- Coordinates, place names, route labels, and notes live only in the local DB
  and local raw files. They are never logged in audit rows; audit may reference
  ids only.
- Raw GPX export strips creator/device metadata.
- Future share/export: 500 m trim at both ends by default; map screenshots
  default to trimmed routes.
- Deletion is real: hard delete removes samples, events, laps, and raw bytes.
- No analytics, no crash reporting, no telemetry.
- The system prompt does not contain movement data; tools are the only path.
- Raw imported files live under `<db parent>/movement/raw/` (git-ignored, mode
  0600). `scripts/backup.sh` is extended to archive that directory alongside the
  SQLite backup; without it a restore would keep the database but lose the
  original GPX/FIT/TCX bytes.
- Repo hygiene: region bbox, place coordinates, and device identifiers are
  untracked configuration; `scripts/check-pii.sh` must pass. The scanner does
  not detect coordinates, so a private denylist entry is the guard for the home
  area.

## Testing

Backend (`apps/orchestrator/tests/`):

- `test_movement_repo.py` — session CRUD, user scoping, status transitions,
  hard delete, place radius matching, FK `SET NULL`, idempotent point insert,
  monotonic seq.
- `test_movement_pipeline.py` — fixture tracks with known geodesic distance,
  pauses, GPS spikes, gaps, reboot clock reset, elevation, splits,
  classification, confidence/outcome, dedupe precedence; tolerances stated.
- `test_movement_api.py` — create/points/complete, idempotent envelope and
  chunk, pending invisibility, validation, pagination, 404 for foreign ids,
  summary/trend/active-day math with an explicit `tz`, dedupe, export metadata.
- `test_movement_tools.py` — list/get/summary/compare/trend/records/places/route,
  status visibility, output caps, `not_found` behavior, no raw points.
- `test_movement_prompt.py` — instruction appears only with the sentinel tool; no
  proactive path references.

Frontend (Vitest + jsdom, no network):

- Movement list, filters, empty state, summary card.
- Session detail stats, splits, note save, dismiss/delete confirmation.
- Route card rendering and link target; card survives a simulated reload from
  IndexedDB; voice mode shows the compact card under `LiveCaptions`.
- ChatUI handles `tool_result` with `result.cards`, uses the wire field `name`,
  and does not render a card for a failed result.
- Chart/map modules mocked; no MapLibre in jsdom.

Android:

- No instrumentation suite in v1. A documented on-device checklist plus the
  capture spike (below) is the verification.
- Logcat assertions for service start, GNSS start/stop, upload ack, and no
  external hosts.

End-to-end:

- Fixture GPX import → correct summary → agent answer → route card opens.
- `npx tsc --noEmit`, full `npm run build`, backend pytest, targeted Vitest,
  `bash scripts/check-pii.sh`.

## Capture spike (gate before the recorder phase)

One day on the owner's phone, using a throwaway build:

- Measure idle watcher drain (target ≤ 1 %/hour) and recording drain
  (target ≤ 8 %/hour).
- Confirm the watcher survives screen-off, a 30-minute walk, and a reboot, with
  zero OEM-freeze events in logcat.
- Confirm the persistent notification and battery "Unrestricted" setting are
  sufficient against the OEM freezer.
- Measure detection recall (target ≥ 4 of 5 walks) and latency (target ≤ 60 s)
  over normal days at home and outdoors.
- Record GNSS accuracy under trees and in the usual walking area.

Pass/fail thresholds are stated above; failing the battery or freeze test
changes the auto-detection design (notification-action prompt instead of silent
detection), not the rest of the feature.

## Phases

0. **Capture spike** on the phone (gate for Phase 4; can run in parallel).
1. **Backend ledger**: migration, repositories, and pipeline with fixtures.
2. **Backend surface**: import, session/ingest API, analytics, places, export.
3. **Review surface**: `/movement`, session detail, map, places, charts.
4. **Agent tools**: tools and prompt (no UI change).
5. **Live route card**: `tool_result` → ephemeral card in classic and voice chat.
6. **Card durability**: `meta_json` persistence, Dexie migration, sync replay.
7. **Android recorder**: Tauri plugin, tap-start, local durability, uploader;
   then the automatic watcher behind a setting.
8. **Hardening**: candidate/dismissed inbox, recompute, export, on-device
   verification, PII scan, docs.

Each phase is independently shippable. Phases 1–6 work with imported GPX before
the phone recorder exists; phase 5 delivers the ask-and-see-a-card moment without
touching the Dexie schema.

## Later scope (recorded, not v1)

- **Heart rate:** BLE GATT strap (0x180D/0x2A37) in the capture plugin; HR
  smoothing, time-in-zone, relative effort. Schema already has `hr`.
- **Watch / band:** Gadgetbridge or Health Connect as an import path; never a
  vendor-cloud dependency. Adds FIT import.
- **Manual entry** for forgotten-phone walks, with overlap dedupe
  (start within 10 min, duration within 20 %, prefer GPS).
- **Running plan** (walk-to-run progression) and training-load trends.
- **Route matching** for "same loop" comparisons and automatic route labels.
- **Share cards** (stats only, trimmed map, explicit).
- **Offline maps on the phone**, if the WebView/tile story improves.

## Consequences / risks

| Risk | Impact | Mitigation |
|---|---|---|
| OEM freezer kills the watcher | Walks missed silently | Spike first; battery exemption; foreground service; notification-action fallback; tap path always works |
| Auto-detection misses the first minutes | Route starts late | Step trigger is fast; optional low-frequency pre-trigger location buffer, measured in the spike |
| Battery drain unacceptable | Feature disabled by owner | Adaptive duty cycle; thresholds tuned in the spike; recording-only GPS |
| GPS noise inflates distance | Untrustworthy numbers | Accuracy/speed gates, geodesic distance, gap splitting; fixture tests |
| Map assets leak home area | Privacy failure | Self-hosted tiles; bbox in untracked config; no external style assets |
| Agent invents stats | Trust failure | Tool-only answers; no movement data in prompt or memory; prompt tests |
| Double counting (auto + tap + import) | Wrong totals | One ledger; dedupe on overlap and `raw_sha256`; `source` is provenance, not a second row |
| Phone storage pressure | Failed uploads/installs | Compact local rows, delete after ack, small regional map, no phone map cache |

## Acceptance criteria

1. A 20-minute walk recorded by tap-start, screen off, produces a session with a
   route and correct moving time; the pipeline test against the pre-measured
   synthetic fixture is within ±3 %, and the on-device route has no spikes or
   bridge lines.
2. A walk is detected and recorded with no interaction; a 3-minute shuffle at
   home is at most a dismissable candidate and never counts in totals.
3. "How far did I walk last week?" returns the exact total from the DB, with
   active days and the longest walk, and no invented numbers; totals exclude
   dismissed, candidate, and pending rows.
4. "Show me Tuesday's walk" returns text plus a tappable card that opens the
   session detail with the route visible.
5. Po never mentions movement unprompted: automated tests prove the background
   registry has no movement tool and the prompt block is absent without the
   sentinel; manual spot checks cover conversational behaviour.
6. In the browser UI with devtools open, the only network host contacted is the
   owner's core (no external tile/font/analytics requests); on Android, logcat
   shows no non-core host resolution during a recorded walk.
7. Recompute reproduces the same derived metrics from raw samples for the pinned
   `pipeline_ver` constants (21 s smoothing, 12 m/s gate, 10 m elevation
   hysteresis).
8. Auto + tap over the same walk produces one surviving session (`tap`
   preferred), and a replayed chunk or completed upload does not duplicate
   points or totals.
9. Dismiss and delete behave as specified; delete removes samples, events, laps,
   and raw files; restore works from the Dismissed view.
10. `pytest`, targeted `vitest`, `npx tsc --noEmit`, `npm run build`, and
    `scripts/check-pii.sh` all pass.

## Open questions

- **Name.** "Movement" is a working title; a short Indian-rooted name (matching
  Polestar / Notes / Potaeto) can replace it before UI copy is written. Builder's
  call unless the owner objects.
- **Detection thresholds** are defaults until the on-device spike reports real
  numbers.
- **Manual entry** stays out of v1; revisit after a month of real use.
