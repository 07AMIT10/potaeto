# Movement — Design

## Architecture

```
Android native recorder (tauri-plugin-movement)
  WalkRecorderService → local SQLite (WAL) → Uploader (chunks/complete)
        │  HTTPS / LAN to paired core
        ▼
Core (apps/orchestrator/app/modules/movement)
  api.py       /v1/movement (ingest, review, analytics, import, places, routes)
  repo.py      SQLite repos (sessions/samples/events/laps/places/planned routes)
  importers.py GPX/TCX parsers + content-addressed raw files
  pipeline.py  deterministic metrics pipeline (pure Python)
  analytics.py shared local-day windows, summaries, records
  wearable_fusion.py best-effort enrichment from wearables
  tools.py     8 read-only interactive agent tools
        │
        ▼
Frontend (src/modules/movement + src/app/movement)
  Now (live map/stats) · Plan (route builder/guide) · History/Session detail
  MapLibre GL + self-hosted PMTiles (Caddy /map/* from /opt/potaeto/maps)
```

`module.py` mounts the `/v1/movement` router and contributes `MovementTools`
only when `ModuleToolContext.include_movement` is true (interactive chat/Telegram
turns). No feature flag gates the module itself; enhancements are additive.

## Data model (baseline migrations `0018`, `0019`, `0021`)

All schema lives in the frozen baseline migration chain. New schema changes go
under `apps/orchestrator/app/modules/movement/migrations/NNNN_*.sql`.

- **`movement_sessions`** — id, user, `kind` (`walk/run/other`), `source`
  (`auto/tap/manual/import`), `status` (`pending/recorded/candidate/dismissed`),
  UTC ISO `started_at`/`ended_at`, `tz_offset_min`, derived metrics
  (`duration_s`, `moving_s`, `distance_m`, `ascent_m`, `descent_m`,
  `avg_speed_mps`, `avg_pace_s_km`, `steps`, `cadence_spm`, `avg_hr`, `max_hr`,
  `point_count`, `confidence`, `pipeline_ver`), `place_id`, `route_label`, `note`,
  import `raw_sha256`/`raw_format`, `device_id`, timestamps. Indexed by user/date,
  status, kind; unique `(user_id, raw_sha256)` where raw is present.
- **`movement_samples`** — `(session_id, seq)` PK, `t_ms`, optional monotonic
  `elapsed_ns`, integer `lat_e7`/`lon_e7` (degrees ×1e7), elevation, accuracy,
  speed, HR, cadence. Immutable.
- **`movement_events`** — `(session_id, seq)` PK, `t_ms`, `kind`
  (`start/pause/resume/stop/gps_gap/auto_start/auto_end`), bounded JSON payload.
- **`movement_laps`** — `(session_id, idx)` PK, start/end ms, distance, duration,
  avg HR, ascent; derived and replaced on completion/recompute.
- **`movement_places`** — named place with center (`lat_e7`/`lon_e7`), radius
  (1–100 000 m), kind (`place/home/park/trail/other`), user-scoped.
- **`movement_planned_routes`** (`0021`) — user-scoped saved routes: name (≤80),
  `profile='foot'`, `waypoints_json`, LineString `geometry_json`, `steps_json`,
  `distance_m`, `duration_s`, timestamps.
- **`0019_movement_audit.sql`** indexes `audit_events(kind, actor, subject)` for
  the delete-replay probe.

Raw imported bytes are atomically stored content-addressed at
`<raw_dir>/<sha256>.<gpx|tcx>` (mode `0600`, directory `0700`), default
`<db parent>/movement/raw` or `POTAETO_MOVEMENT_RAW_DIR`.

## Capture and ingest flows

- **Phone recorder (`tauri-plugin-movement`):** local WAL SQLite holds open
  sessions and points; `WalkRecorderService` records 1 Hz GNSS fixes, flushes
  every ~5 s, heartbeats, and uploads on stop via
  `POST /sessions` → `/points` chunks (≤1000 raw points) → `/events` →
  `/complete`. Local rows are deleted only after a completed ack. A process
  death resumes at `last_seq + 1` with a `gps_gap` event; an open session older
  than six hours is finalized and uploaded. Credentials are stored in
  encrypted preferences; release builds require HTTPS.
- **Session envelope:** `POST /sessions` creates a `pending` row (client-supplied
  id idempotent; default status hidden from lists). `complete` verifies
  `point_count` matches stored points and `ended_at >= started_at` with a 24 h
  maximum duration, then runs `pipeline.compute`.
- **Pipeline (`pipeline.py`):** pure/deterministic over sorted points and
  events, pinned constants in `settings.py` (`PIPELINE_VERSION="1"`, WGS-84
  geodesic distance, 21 s triangular smoothing, gap >30 s or backward
  `elapsed_ns` starts a segment and emits a synthetic `gps_gap`, gates implied
  speed >12 m/s and poor accuracy >30 m / jump >100 m in 5 s, moving-time
  hysteresis, 10 m elevation hysteresis, 1 km splits with partial final lap,
  run/walk classification). Raw samples are never mutated.
- **Outcome rules:** automatic sessions shorter than both 5 min and 1 km are
  discarded (pending row deleted); auto sessions with confidence <0.6 or without
  1 min sustained ≥2 km/h become `candidate` (Unsure inbox); everything else is
  `recorded`. Explicit `tap`/`manual`/`import` sessions are recorded when ≥60 s,
  discarded below that. Re-completing a `dismissed` session refreshes numbers
  without changing dismissal or deleting it.
- **Dedupe:** on completion vs sessions overlapping >50% with starts within
  10 min; precedence `tap/manual (3) > import (2) > auto (1)`, equal precedence
  keeps the longer session. Dedupe and promotion happen in one transaction;
  losing sessions are hard-deleted and orphaned raw files removed only after
  commit and only when unreferenced.
- **GPX/TCX import:** ≤5 MB, extension/content-type detection, DTD/entity
  declarations rejected, only timed points parsed; identical bytes return the
  existing session; stale pending imports (>10 min) are discarded, live ones
  return `409`. Resulting imports use `source="import"`, `kind="walk"`.
- **Places/labels:** places label a session by containment when ≥2 of the first
  3 accepted fixes fall inside its radius (nearest centre, smaller radius on
  tie). Deleting a place hard-deletes it and sets linked sessions' `place_id`
  null via FK.

## Analytics, exports, and tools

- **Shared analytics (`analytics.py`):** resolves timezone `tz` argument →
  `POTAETO_MOVEMENT_TZ` → host `ZoneInfo`, groups by real local calendar days
  (DST-aware), never fixed offsets. Summary counts `recorded` only and reports
  `candidate_count`; an active day requires ≥300 s moving. Trend is
  Monday-anchored buckets (≤104 weeks, empty weeks kept); records cover longest
  duration/distance and fastest run pace. Both HTTP and tools use these functions.
- **GeoJSON/samples/export:** `route.geojson` returns the full LineString plus
  start/end; `/routes.geojson` returns matching routes newest-first with
  per-route decimation (default 500, max 2000) and a global 200k-point budget
  with `truncated`; `/samples` decimates to ≤10k points, smooths display series,
  and may include gated cumulative `distance_m` (cached per prefix). GPX export
  emits creator only, with no device/author/extended metadata and clamps legacy
  out-of-range timestamps.
- **Planned routes:** `POST /routes/plan` validates 2–25 waypoints (finite),
  rate-limits 30/min/device, and proxies server-side to the configured
  OSRM-compatible foot router (default public foot endpoint, 8 s timeout,
  `User-Agent` set, no coordinate logging); failures return `502`. Saved-route
  API limits: geometry 2–50 000 positions, steps ≤5 000, payload ≤5 MB. The
  client falls back to a straight line with an honest "unsnapped" badge.
- **Wearable fusion:** `enrich_movement_session_from_wearables` fills only
  `None`/zero fields from `wearables` public `WearablesStore` and
  `analyze_pressure_samples` plus wearable tables (raw chunks preferred, summary
  fallback). All DB/disk errors are swallowed/defensively logged so movement
  never breaks when wearables data is absent or corrupt.
- **Agent tools:** 8 read-only functions, user scoped, capped outputs, errors
  as `{"ok":false,...}`. No raw points/coordinates; routes are chat card
  references (`type: "movement_route"`, href `/movement/session?id=...`) and
  at most 3 cards per turn are persisted in chat metadata. Movement instruction
  is added to the system prompt only when `movement_route` is registered.

## Frontend and map contract

- **Shell:** `/movement` hosts `Now / Plan / History` tabs with hash deep links.
  `/movement/session?id=` renders session detail. `Now` uses live native
  `position` events (or browser geolocation fallback) with backfill from
  `/samples`; stale fixes (>10 s) and missing permissions are shown honestly.
- **Map privacy:** MapLibre GL is client-only (static export, WebGL2) and loads
  the self-hosted style `/map/style.json`; `movementCsp(serverUrl)` allows only
  `'self'`, the core origin, and blob/data for workers/images. No third-party
  tile/font/sprite/analytics requests. The regional PMTiles/DEM extracts and
  style runbook live outside git; bounding box is untracked `.env.map` and must
  never be committed. Missing style shows a plain-grid route fallback.
- **Capture setup:** `CaptureSetup` reports runtime permission grants
  (activity recognition, notifications, location, background location, battery
  unrestricted) and opens system settings where needed; auto-detection requires
  activity recognition and degrades to tap-to-start if background location is
  missing.

## Flags, settings, and dependencies

- Settings: `POTAETO_MOVEMENT_RAW_DIR`, `POTAETO_MOVEMENT_TZ`,
  `POTAETO_MOVEMENT_TILE_STYLE`, `POTAETO_MOVEMENT_ROUTER_URL`,
  `POTAETO_MOVEMENT_ROUTER_TIMEOUT_S`, `POTAETO_MOVEMENT_ROUTER_MAX_WAYPOINTS`,
  `NEXT_PUBLIC_MOVEMENT_MAP_STYLE`, rate limits
  `RATE_LIMIT_MOVEMENT_{IMPORT,COMPLETE,RECOMPUTE}_PER_MIN`, and fixed
  points/upload rate 60/min/device.
- No kill switch: the module is core; planned routes are additive tables/endpoints
  and routing failures degrade in the client.
- Dependencies: backend `depends_on=("wearables",)` via public API only; frontend
  `frontend_depends_on=[]`; native plugin is a Rust workspace dependency in
  `src-tauri/Cargo.toml`; map assets served by Caddy (`deploy/Caddyfile`).

## Privacy and invariants

- No movement data in the system prompt; tools are the only path to a reply.
- Coordinates, place names, route labels, and notes are never written to audit
  entries; session delete audits ids only. Deletion is real: hard delete removes
  samples/events/laps/places links and unreferenced raw bytes.
- No outbound calls from Movement UI; only the core's route-plan proxy talks to
  the configured router, and it does not log/audit coordinates.
- `POTAETO` repo hygiene: private bounding boxes, place coordinates, device
  identifiers, and raw tracks stay untracked; run `scripts/check-pii.sh`.
