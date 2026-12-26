# Movement v1 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a private, self-hosted walk/run archive to Potaeto: automatic and tap-to-start capture with routes, a review UI, and read-only agent tools that answer detailed questions on demand without ever speaking unprompted.

**Architecture:** A new `movement_*` table set in the existing SQLite core stores immutable samples plus recomputable derived metrics. A FastAPI router handles idempotent chunked ingest, GPX/FIT/TCX import, analytics, and places. Read-only agent tools query the ledger; the chat stream carries route cards that persist in message metadata. A Tauri Android plugin records on the phone with a Kotlin foreground service and uploads in chunks; the web UI renders routes with self-hosted PMTiles and MapLibre.

**Tech Stack:** Python 3.13 / FastAPI / SQLite WAL / Pydantic v2 / pytest; Next.js 16 static export / React 19 / Tailwind / Vitest / uPlot / MapLibre GL JS / PMTiles; Tauri 2.12 / Rust / Kotlin / Android 16 (API 36).

**Spec:** `modules/movement/docs/movement-design.md`

## Global Constraints

- Python 3.11+ style: `from __future__ import annotations`, dataclasses, FastAPI + Pydantic v2, SQLite repos via `BaseRepo`, Google-style docstrings.
- Every repository method takes `user_id` as its first required argument and every query is scoped with `WHERE user_id = ?`. A missing or foreign id raises `LookupError`; routes turn that into 404.
- Every HTTP route uses `require_device` / `AuthContext` / `get_db`; identity comes from `ctx.user_id`, never from a body or query parameter.
- IDs: `new_id("act")` for sessions and `new_id("plc")` for places. `mv` is taken by media variants.
- Timestamps are UTC ISO-8601 text (`datetime.now(UTC).isoformat(timespec="seconds")`); local dates are `YYYY-MM-DD`; `tz_offset_min` is minutes east of UTC at session start.
- SI units internally: metres, seconds, m/s. Convert only in the view layer.
- Raw data is immutable. Derived columns and laps are written by the pipeline and tagged with `pipeline_ver`; recompute never touches samples, events, or raw files.
- Migration `0018_movement.sql` is additive only: `CREATE TABLE IF NOT EXISTS` / `CREATE INDEX IF NOT EXISTS`.
- No third-party runtime requests. No public tiles, geocoders, fonts, analytics, or CDNs. The only network destination is the owner's core.
- No movement data in the system prompt, memory, daily briefing, or proactive workflows. Movement tools are read-only and excluded from the scheduler/task-engine registry.
- Chat cards persist in `messages.meta_json`, flow through `SyncRepo`, and render in both classic and voice chat views.
- Frontend is a static export: client components only, query-param routes (`/movement/session?id=`), `useSearchParams()` inside `<Suspense>`, `--card` (never the undefined `--card-bg`).
- Mobile-first: 360×640 baseline, 44 px touch targets, no horizontal page scroll.
- Tests use synthetic fixtures only. Never commit real coordinates, bounding boxes, place names, device models, hostnames, or home paths. `bash scripts/check-pii.sh` must pass.
- Backend tests: `cd apps/orchestrator && uv run --extra dev pytest`. Frontend: `npx tsc --noEmit`, targeted `npx vitest run`, full `npm run build`.
- No new Python numeric stack (no numpy/scipy). Smoothing is a pure-Python centred triangular window.

## Review Focus

- **GPS noise and gaps:** a spike, a tunnel, and a pause must not inflate distance or draw a bridge across the gap. Tests pin a synthetic spike track and a `<trkseg>` gap.
- **Time correctness:** a session crossing a DST boundary, and a phone clock change mid-walk, must keep duration and local date correct. Tests pin `tz_offset_min` and monotonic ordering.
- **Idempotent ingest:** replaying a point chunk or the whole upload must not duplicate points, inflate `point_count`, or double-run metrics. Tests upload the same chunk twice and complete twice.
- **Card truthfulness and durability:** a failed tool result renders no card and invents no numbers; a successful card survives a reload from IndexedDB and appears in voice mode. Tests cover both.
- **Privacy and deletion:** no external host is contacted by the map screen; hard delete removes samples, events, laps, and the raw file. Tests assert row counts after delete and a static scan for forbidden hosts.

---

### Task 1: Movement schema and repositories

**Files:**
- Create: `apps/orchestrator/app/db/migrations/0018_movement.sql`
- Create: `apps/orchestrator/app/movement/__init__.py`
- Create: `apps/orchestrator/app/movement/types.py`
- Create: `apps/orchestrator/app/db/repositories/movement.py`
- Test: `apps/orchestrator/tests/test_movement_repo.py`

**Interfaces:**
- Produces: dataclasses `Point`, `Event`, `Split`, `Derived`, `Session` in `app/movement/types.py`; `SessionRepo`, `PlaceRepo` in `app/db/repositories/movement.py`.
- `Point(t_ms:int, lat:float, lon:float, ele_m:float|None=None, accuracy_m:float|None=None, speed_mps:float|None=None, hr:int|None=None, cadence_spm:float|None=None, elapsed_ns:int|None=None)`
- `Event(t_ms:int, kind:str, payload:dict|None=None)`
- `SessionRepo.create(user_id, *, kind, source, started_at, ended_at, tz_offset_min, device_id=None, status="pending", confidence=None, session_id=None) -> Session`
- `SessionRepo.get(user_id, session_id) -> Session` (raises `LookupError`)
- `SessionRepo.list(user_id, *, from_date=None, to_date=None, kind=None, status=None, place_id=None, q=None, limit=50, offset=0) -> list[Session]`
- `SessionRepo.update(user_id, session_id, *, note=None, kind=None, route_label=None, status=None, place_id=_UNSET) -> Session`
- `SessionRepo.set_derived(user_id, session_id, derived: Derived) -> Session`
- `SessionRepo.add_points(user_id, session_id, points: list[Point], *, start_seq=0) -> int` (returns acked max seq)
- `SessionRepo.list_points(user_id, session_id, *, stride=1, limit=10_000) -> list[Point]`
- `SessionRepo.count_points(user_id, session_id) -> int`
- `SessionRepo.replace_laps(user_id, session_id, laps: list[Split]) -> None`
- `SessionRepo.list_laps(user_id, session_id) -> list[Split]`
- `SessionRepo.add_event(user_id, session_id, event: Event) -> None`
- `SessionRepo.list_events(user_id, session_id) -> list[Event]`
- `SessionRepo.hard_delete(user_id, session_id) -> None` (idempotent)
- `PlaceRepo.create(user_id, *, name, lat, lon, radius_m=150, kind="place") -> Place`
- `PlaceRepo.list(user_id) -> list[Place]`
- `PlaceRepo.update(user_id, place_id, *, name=None, lat=None, lon=None, radius_m=None, kind=None) -> Place`
- `PlaceRepo.delete(user_id, place_id) -> None` (hard delete, idempotent; sessions' `place_id` becomes NULL)
- `PlaceRepo.nearest(user_id, lat, lon) -> Place | None` (within radius, nearest centre, tie-break smaller radius)

- [ ] **Step 1: Write the migration**

Create `0018_movement.sql` with the five tables and four indexes exactly as specified in the design's "Data model" section. Use `WITHOUT ROWID` for `movement_samples`, `movement_events`, and `movement_laps`, `ON DELETE CASCADE` on their session foreign keys, and the CHECK constraints for `kind`, `source`, `status`, and place `kind`.

- [ ] **Step 2: Write the failing repository tests**

Create `test_movement_repo.py` with tests that pin:
- `create` assigns an `act_` id, defaults, and round-trips through `get`.
- blog user isolation: `get("u2", session.id)` raises `LookupError`.
- `add_points` twice with the same points leaves `count_points == len(points)` and returns the max seq.
- `list_points(stride=2)` returns every second point.
- `set_derived` updates only the derived fields and bumps `updated_at`.
- `update` clears `place_id` and `route_label` when passed `""`, leaves them when omitted.
- `hard_delete` removes the session, samples, events, and laps; a second call is a no-op.
- `PlaceRepo.nearest` picks the nearest centre and ignores places outside their radius.
- `PlaceRepo.delete` is hard and idempotent, and sets sessions' `place_id` to NULL.
- New sessions default to `pending`; only `recorded` rows appear in the default list.
- A dismissed session can be restored with `status="recorded"`.

Use `UserRepo(db).create("Alex", user_id="u1")` and a second user, matching `test_notes_repo.py`.

- [ ] **Step 3: Run the tests to verify they fail**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_movement_repo.py -q`
Expected: FAIL with `ModuleNotFoundError: app.movement` / missing `SessionRepo`.

- [ ] **Step 4: Implement the types and repositories**

Create the dataclasses with `from_row` constructors. `Session` carries every column; `Place` carries every place column. Implement `SessionRepo` with `table = "movement_sessions"` and `PlaceRepo` with `table = "movement_places"`, following `NoteRepo` and `GoalRepo` for user scoping, `write_transaction()`, caps, and ISO timestamps.

`add_points` must verify session ownership first, then `executemany` `INSERT OR IGNORE` inside one `write_transaction()` and update `point_count` from `SELECT COUNT(*)`.

- [ ] **Step 5: Run the tests to verify they pass**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_movement_repo.py -q`
Expected: PASS, no warnings.

- [ ] **Step 6: Commit**

```bash
git add apps/orchestrator/app/db/migrations/0018_movement.sql \
        apps/orchestrator/app/movement/__init__.py \
        apps/orchestrator/app/movement/types.py \
        apps/orchestrator/app/db/repositories/movement.py \
        apps/orchestrator/tests/test_movement_repo.py
git commit -m "feat(movement): add schema and repositories"
```

---

### Task 2: Importers and metrics pipeline

**Files:**
- Create: `apps/orchestrator/app/movement/importers.py`
- Create: `apps/orchestrator/app/movement/pipeline.py`
- Create: `apps/orchestrator/app/movement/settings.py`
- Test: `apps/orchestrator/tests/test_movement_importers.py`
- Test: `apps/orchestrator/tests/test_movement_pipeline.py`
- Test fixtures: `apps/orchestrator/tests/fixtures/movement/*.gpx`, `*.fit`, `*.tcx`

**Interfaces:**
- Produces: `parse_gpx(data: bytes) -> list[Point]`, `parse_tcx(data: bytes) -> list[Point]`, `detect_format(filename: str, content_type: str | None) -> str`, `store_raw(settings, data: bytes, fmt: str) -> tuple[str, Path]`.
- Produces: `compute(points: list[Point], events: list[Event], *, source: str = "auto") -> Derived`. `source` drives the tap-vs-auto outcome rule.
- Produces: `Derived(duration_s:int, moving_s:int, distance_m:float, ascent_m:float, descent_m:float, avg_speed_mps:float|None, avg_pace_s_km:float|None, steps:int|None, cadence_spm:float|None, kind:str, status:str, point_count:int, confidence:float, laps:list[Split])`. `status` may be the transient value `"discard"`; it is never persisted (the API deletes the pending row instead).
- Produces: `MOVEMENT_RAW_DIR`, `MOVEMENT_TILE_STYLE`, threshold constants in `settings.py`.

- [ ] **Step 0: Add dependencies**

Add `geographiclib>=2.0` and `gpxpy>=1.6` to `apps/orchestrator/pyproject.toml`, run `uv sync --extra dev`, and confirm the imports resolve. Do this before writing tests so every later step can run.

- [ ] **Step 1: Create synthetic fixtures**

Two tiny tracks around the origin (`lat 0.0000–0.0020`, `lon 0.0000–0.0020` — fictional, never real coordinates), GPX and TCX, each with 120 one-second points and known cumulative distance (assert in test). Add a GPX with two `<trkseg>` elements separated by 60 s and a GPX with a 300 m coordinate spike. Do not use real places or device names in metadata; set creator to `fixture`.

- [ ] **Step 2: Write the failing importer tests**

Pin:
- `parse_gpx` reads time, elevation, HR and cadence extensions.
- `parse_tcx` reads time, position, altitude, HR, speed.
- Both produce monotonic `t_ms` and `len == 120` for the known fixture.
- `detect_format` maps `.gpx/.tcx` and rejects unknown (FIT is later).
- `store_raw` writes mode 0600 under `movement/raw/<sha256>.<ext>` and is idempotent for identical bytes.

- [ ] **Step 3: Run the importer tests to verify they fail**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_movement_importers.py -q`
Expected: FAIL with `ModuleNotFoundError: app.movement.importers`.

- [ ] **Step 4: Implement the importers and raw storage**

Use `gpxpy` and `xml.etree.ElementTree`. Parse HR/cadence from GPX extension children by local tag name (`hr`, `cad`). Store raw bytes atomically (`tmp` + `os.replace`) with `0o600`.

- [ ] **Step 5: Write the failing pipeline tests**

Pin, with tolerances:
- `compute` on the clean 120-point fixture: `distance_m` within 2 % of the fixture constant, `duration_s == 119`, `moving_s == 119`, `point_count == 120`.
- A pause of 60 s at one point: `moving_s` excludes it, `duration_s` includes it.
- The two-segment GPX: no distance across the 60 s gap; `duration_s` includes the gap.
- The 300 m spike: distance is within 2 % of the clean track (spike gated).
- A single sample with `accuracy_m=50` is excluded from distance.
- Elevation with a ±1 m sawtooth gains < 3 m; a 40 m climb gains 35–45 m.
- Splits: a 2.5 km straight track yields laps of 1000, 1000, 500 m with durations summing to `moving_s` (±1 s).
- Classification: 8 m/s for 60 s → `run`; 1.2 m/s → `walk`.
- Outcome: a 3-minute, 200 m automatic track → `discarded`; a 10-minute, 900 m track with half the samples over 30 m accuracy → `candidate`; the clean fixture → `recorded`; a tap session of 90 s (`source="tap"`) → `recorded`.
- A backward `elapsed_ns` produces a `gps_gap` and does not reorder wall time.
- `smooth_series` uses the fixed 21 s window, returns the same length, and does not move the first/last timestamps.

- [ ] **Step 6: Run the pipeline tests to verify they fail**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_movement_pipeline.py -q`
Expected: FAIL with `ModuleNotFoundError: app.movement.pipeline`.

- [ ] **Step 7: Implement the pipeline**

Implement the design's ordered pipeline with pure Python: monotonic sort, 30 s gap split and reboot re-anchor, 12 m/s kind-independent gate, accuracy/jump gates, `geographiclib.geodesic.WGS84.Inverse` distance, moving time with 0.5/1.0 m/s hysteresis, 10 m elevation hysteresis, 1 km splits with linear interpolation, classification thresholds, the outcome rule (discard/candidate/recorded) driven by `source` and confidence, and a fixed 21 s centred triangular smoother. Accuracy may be absent; treat absent as acceptable. Return `confidence` as the accepted-sample ratio. A `discard` result is transient and never persisted.

- [ ] **Step 8: Run the pipeline tests to verify they pass**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_movement_importers.py tests/test_movement_pipeline.py -q`
Expected: PASS, no warnings.

- [ ] **Step 9: Commit**

```bash
git add apps/orchestrator/app/movement apps/orchestrator/tests/test_movement_importers.py \
        apps/orchestrator/tests/test_movement_pipeline.py apps/orchestrator/tests/fixtures/movement \
        apps/orchestrator/pyproject.toml apps/orchestrator/uv.lock
git commit -m "feat(movement): add importers and metrics pipeline"
```

---

### Task 3: Sessions API and idempotent ingest

**Files:**
- Create: `apps/orchestrator/app/api/movement.py`
- Modify: `apps/orchestrator/app/main.py` (import + `include_router` beside notes/polestar)
- Test: `apps/orchestrator/tests/test_movement_api.py`

**Interfaces:**
- Consumes: `SessionRepo`, `MovementPipeline.compute`.
- Produces routes under `/v1/movement`:
  - `POST /sessions` body `{id?, started_at, ended_at?, kind, source, tz_offset_min}` → 201 `{id, acked_seq}`; a missing `ended_at` defaults to `started_at` for the pending envelope.
  - `POST /sessions/{id}/points` body `{from_seq:int, points:[PointIn]}` (no gzip in v1) → `{acked_through:int, received:int}`
  - `POST /sessions/{id}/events` body `{events:[EventIn]}` → `{count:int}` (pause/resume/gps_gap; idempotent on seq)
  - `POST /sessions/{id}/complete` body `{ended_at, point_count}` → `{status, session, surviving_id?}`
  - `GET /sessions` → `{sessions:[SessionResponse], count:int}`
  - `GET /sessions/{id}` → `SessionDetailResponse`
  - `PATCH /sessions/{id}` → `SessionResponse`
  - `DELETE /sessions/{id}` → 204
  - `POST /sessions/{id}/recompute` → `SessionResponse`

- [ ] **Step 1: Write the failing API tests**

Pin:
- 401 without a device header for every route.
- Create requires `started_at`, `kind`, `source`, `tz_offset_min`; a missing `ended_at` defaults to `started_at`; invalid enums → 422; a new session is `pending`.
- Create is idempotent on the client-supplied id: posting the same id again returns the existing session and does not reset `acked_seq`.
- A `pending` session is invisible to `GET /sessions` (default) and to summary.
- Upload 3 points, replay the same chunk → `point_count == 3`; `acked_through == 2`.
- Upload pause/resume events, replay them → no duplicate events.
- Complete computes metrics, dedupes, and returns `status` plus `surviving_id` when it collapsed a duplicate.
- Complete twice is idempotent: same derived values, no duplicate laps, same surviving id.
- Auto + tap over the same walk keeps the tap session and removes the auto row.
- A 3-minute, 200 m automatic session completes as `discarded` and leaves no row.
- The first three fixes inside a named place (2 of 3) set `place_id`; a session with no matching place keeps NULL.
- A 60 s gap in the uploaded points produces one persisted `gps_gap` event, and `movement_laps` is populated from `derived.laps`.
- Recompute reproduces the same derived values and leaves the raw samples byte-for-byte unchanged.
- Foreign user cannot read/patch/delete (`404`).
- List filters by date range, kind, and status; dismissed sessions are excluded from the default list and reappear with `status=dismissed`.
- `PATCH` sets note, kind, route label, status, and clears `place_id` with `""`; `place_id=None` leaves it unchanged; `status=recorded` restores a dismissed session.
- Delete removes samples and writes one audit row with the session id and device id, no coordinates; a second delete returns 204.
- A chunk with 1001 points → 422; a session duration > 24 h → 400.

Use `client`, `auth_headers`, and `_second_headers` from `test_notes_api.py` conventions.

- [ ] **Step 2: Run the tests to verify they fail**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_movement_api.py -q`
Expected: FAIL with 404 on `/v1/movement/sessions`.

- [ ] **Step 3: Implement the router**

Follow `app/api/notes.py` for auth, Pydantic response models with `from_session`, route-local `_bad_request`/`_not_found`, and 204 deletes. Declare static paths before `/{session_id}`. `POST /sessions` is an idempotent upsert that creates `pending` with `ended_at=started_at`; it returns the existing row's `acked_seq` when the id is reused. Enforce `len(points) <= 1000` and duration `<= 24h`. Add an events upload endpoint that inserts `movement_events` idempotently on `seq`. On complete, load points and events, run `compute(source=session.source)`; persist `derived.laps` with `replace_laps` and any `generated_events` with `add_event`. Apply the dedupe rule against overlapping sessions, resolve the place label from the first three accepted fixes (2-of-3 containment, nearest, smaller radius), then either `set_derived` (recorded/candidate) or hard-delete the pending row (transient `discard`). Add `enforce_rate_limit(request, f"movement:{ctx.device_id}", 60)` on point upload. Delete writes `audit_safely` with the session id and device id only. Recompute writes derived fields/laps and never samples.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_movement_api.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add apps/orchestrator/app/api/movement.py apps/orchestrator/app/main.py \
        apps/orchestrator/tests/test_movement_api.py
git commit -m "feat(movement): add session API and idempotent ingest"
```

---

### Task 4: Analytics, routes, places, import, export

**Files:**
- Modify: `apps/orchestrator/app/api/movement.py`
- Test: `apps/orchestrator/tests/test_movement_analytics_api.py`
- Test: `apps/orchestrator/tests/test_movement_places_api.py`

**Interfaces:**
- Produces routes:
  - `GET /summary?period=week|month|year|all` or `?from=&to=&tz=` → `{from_date, to_date, sessions, active_days, moving_s, distance_m, longest, candidate_count}`
  - `GET /trend?weeks=12` → `{weeks:[{start_date, sessions, moving_s, distance_m, active_days}]}`
  - `GET /records` → `{records:[{name, value, unit, activity_id, started_at}]}`
  - `GET /sessions/{id}/route.geojson` → FeatureCollection with `LineString` and `start`/`end` Points
  - `GET /sessions/{id}/samples?stride=1` → `{samples:[{t_ms, lat, lon, ele_m, speed_mps}], stride}` (server takes `max_points` 3000 by default)
  - `GET /sessions/{id}/export.gpx` → `application/gpx+xml` with `creator="Potaeto"` and no device metadata or extended metadata
  - `GET /places`, `POST /places`, `PATCH /places/{id}`, `DELETE /places/{id}`
  - `POST /import` multipart → imported session

- [ ] **Step 1: Write the failing analytics tests**

Seed four recorded sessions across two weeks and one dismissed session. Pin:
- `/summary?period=week&tz=Europe/Berlin` counts only recorded sessions in the owner's local week; a 22:30 UTC session with `tz_offset_min=120` lands on the next local day; dismissed, candidate, and pending are excluded; `candidate_count` reports them separately.
- With no `tz`, `POTAETO_MOVEMENT_TZ` is used; with neither, the server zone is used. Add a monkeypatched env test for that precedence.
- `/trend?weeks=2&tz=Europe/Berlin` returns two buckets, oldest first, with correct totals.
- `/records` returns longest duration, longest distance, and fastest run pace over ≥ 1 km, each with its activity id.
- `/route.geojson` returns a LineString whose point count equals the sample count (stride 1).
- `/samples?stride=2&max_points=3000` returns every second point, capped at 3000.
- `/export.gpx` has `creator="Potaeto"`, no device name, and no `<metadata>` beyond time.
- A session whose first three fixes are 2-of-3 inside a named place gets that `place_id`; a session starting elsewhere keeps NULL.
- `/places` CRUD is user-scoped; deleting a place hard-deletes it and sets linked sessions' `place_id` to NULL.
- `POST /import` with the clean GPX creates a recorded session; re-importing the same bytes returns the existing id without a new row (`raw_sha256` fast path); an overlapping different file dedupes by the overlap rule.
- Import of an unsupported extension → 400; > 5 MB → 413.

- [ ] **Step 2: Run the tests to verify they fail**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_movement_analytics_api.py tests/test_movement_places_api.py -q`
Expected: FAIL with 404 on `/v1/movement/summary`.

- [ ] **Step 3: Implement analytics, routes, places, import, export**

Compute summaries with SQL aggregates over recorded sessions; resolve the grouping zone with `tz` → `POTAETO_MOVEMENT_TZ` → server zone using `zoneinfo`, and group local dates in Python. An active day is a local date with `moving_s >= 300`. Build GeoJSON in Python from `list_points` (full route). GPX export uses `gpxpy` and sets `creator="Potaeto"`, clearing device and extended metadata. Import writes raw bytes, checks `raw_sha256` first, then parses GPX/TCX, creates the session, inserts points, runs the pipeline, and applies the overlap dedupe.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_movement_analytics_api.py tests/test_movement_places_api.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add apps/orchestrator/app/api/movement.py \
        apps/orchestrator/tests/test_movement_analytics_api.py \
        apps/orchestrator/tests/test_movement_places_api.py
git commit -m "feat(movement): add analytics, places, import and export"
```

---

### Task 5: Agent tools, prompt, and scheduler gate

**Files:**
- Create: `apps/orchestrator/app/tools/movement.py`
- Modify: `apps/orchestrator/app/agent/factory.py`
- Modify: `apps/orchestrator/app/agent/prompts.py`
- Modify: `apps/orchestrator/app/main.py` (pass `include_movement=True` only on the chat turn path; leave every background registry at the default `False`)
- Modify: `apps/orchestrator/app/api/tasks.py` and the `AgentLoop` fallback registry if they build tools without the flag
- Test: `apps/orchestrator/tests/test_movement_tools.py`
- Test: `apps/orchestrator/tests/test_movement_prompt.py`

**Interfaces:**
- Produces `MovementTools(conn).as_tool_map()` with read-only tools: `movement_list`, `movement_get`, `movement_summary`, `movement_compare`, `movement_trend`, `movement_records`, `movement_places`, `movement_route`.
- Produces `MOVEMENT_INSTRUCTION` in `prompts.py`, appended when `"movement_route" in tool_names`.
- `build_tool_registry(..., include_movement: bool = False)`. Chat turns pass `True`; every background/task-engine/job-runner call site leaves the default `False`.

- [ ] **Step 1: Write the failing tool tests**

Pin:
- `movement_list` returns compact rows, respects `limit` (cap 20), omits notes, defaults to `recorded`, and can opt into `candidate`/`dismissed`.
- `movement_get` returns splits and a `cards` array; it never returns raw points.
- `movement_summary` accepts `period="month"` and a `tz`, returns explicit `from_date`/`to_date`, and includes `candidate_count` without counting candidates in totals.
- `movement_compare` returns deltas for two ranges.
- `movement_trend` returns weeks oldest-first.
- `movement_records` returns records with activity ids.
- `movement_route` returns a `movement_route` card with `href="/movement/session?id=<id>"`.
- A foreign id returns `{"ok": False, "error": "not_found"}`.
- No tool mutates the database.

- [ ] **Step 2: Write the failing prompt tests**

Mirror `test_notes_prompt.py`:
- `MOVEMENT_INSTRUCTION` present with `tool_names={"movement_route"}`.
- Absent with `{"memory_search"}` and when tools are disabled.
- The instruction contains "never mention", "never estimate", and "route card".

- [ ] **Step 3: Run the tests to verify they fail**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_movement_tools.py tests/test_movement_prompt.py -q`
Expected: FAIL with missing module/instruction.

- [ ] **Step 4: Implement the tools, prompt, and gate**

Follow `NoteTools`/`PolestarTools`: `user_id` first, compact payload caps (list ≤ 20, note ≤ 400, splits ≤ 20), errors as `{"ok": False, ...}`. Add `MOVEMENT_INSTRUCTION` to `build_system_prompt` behind the sentinel tool. Add `include_movement` to the factory, defaulting to `False`; the chat turn path passes `True` explicitly, and every background site (TaskEngine, JobRunner, `app/api/tasks.py`, `AgentLoop` fallback) keeps the default.

- [ ] **Step 5: Add a registry test**

Assert the default `build_tool_registry(db, ...)` has no key starting with `movement_`, the chat path passes `include_movement=True` and includes them, and the real background call sites (`TaskEngine`, `JobRunner`, `app/api/tasks.py`, `AgentLoop` fallback) all leave the default. Follow the imports in the integrations facts; do not only test the flag in isolation.

- [ ] **Step 6: Run the tests to verify they pass**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_movement_tools.py tests/test_movement_prompt.py -q`
Expected: PASS.

- [ ] **Step 7: Commit**

```bash
git add apps/orchestrator/app/tools/movement.py apps/orchestrator/app/agent/factory.py \
        apps/orchestrator/app/agent/prompts.py apps/orchestrator/app/main.py \
        apps/orchestrator/tests/test_movement_tools.py apps/orchestrator/tests/test_movement_prompt.py
git commit -m "feat(movement): add read-only agent tools and prompt"
```

---

### Task 6: Persist route cards on assistant messages

**Files:**
- Modify: `apps/orchestrator/app/agent/loop.py` (collect `cards` from `tool_result`; pass `meta` to the assistant append)
- Test: `apps/orchestrator/tests/test_movement_cards.py`

**Interfaces:**
- Produces: assistant `messages.meta_json` containing `{"cards": [{"type": "movement_route", "activityId": str, "title": str, "subtitle": str, "href": str}]}` when a movement tool returned cards in that turn.
- `_append_with_change(..., meta: dict | None = None)`.

- [ ] **Step 1: Write the failing test**

Use the existing agent-loop test harness to run a turn whose tool result includes a card. Assert:
- the persisted assistant message `meta_json` contains the card;
- a turn with `ok: false` persists no card;
- a turn with no movement tool persists `{}`.

- [ ] **Step 2: Run the test to verify it fails**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_movement_cards.py -q`
Expected: FAIL — `meta_json == "{}"`.

- [ ] **Step 3: Implement card collection and persistence**

In the tool-result branch, read `result.get("cards")` only when `result.get("ok") is True`, keep at most 3 cards, and copy only the five display fields. Pass them as `meta={"cards": cards}` to the final assistant append. `MessageRepo.append` already accepts `meta`; `SyncRepo.record_change` already serialises `asdict(message)`.

- [ ] **Step 4: Run the test to verify it passes**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_movement_cards.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add apps/orchestrator/app/agent/loop.py apps/orchestrator/tests/test_movement_cards.py
git commit -m "feat(movement): persist route cards on assistant messages"
```

---

### Task 7: Frontend data layer

**Files:**
- Create: `src/lib/movement/types.ts`
- Create: `src/lib/movement/format.ts`
- Create: `src/lib/movement/api.ts`
- Create: `src/lib/movement/api.test.ts`

**Interfaces:**
- Produces camelCase types: `MovementSession`, `MovementSummary`, `MovementTrend`, `MovementSplit`, `MovementPlace`, `MovementCard`.
- Produces `format.duration(seconds)`, `format.distance(metres)`, `format.pace(secondsPerKm)`, `format.localDate(iso, offsetMinutes)`.
- Produces `MovementApi` with `listSessions`, `getSession`, `summary`, `trend`, `records`, `places`, `createPlace`, `updateSession`, `deleteSession`, `routeGeoJson`, `samples(sessionId, {stride, maxPoints})`.

- [ ] **Step 1: Write the failing format tests**

Pin: `format.duration(3725) == "1:02:05"`; `format.distance(3218) == "3.2 km"`; `format.pace(330) == "5:30 /km"`; `format.pace(null) == "—"`; a session at `2026-01-01T23:30:00+00:00` with `tz_offset_min=120` renders `2026-01-02`.

- [ ] **Step 2: Write the failing API tests**

Mock `fetch`, mirror `src/lib/polestar/api.test.ts`, and assert:
- URLs and auth headers for list/summary/trend/records/places and `samples` (asserting `stride`/`max_points` query values).
- snake_case responses normalize to camelCase.
- a 404 throws `CoreError` with the server message.

- [ ] **Step 3: Run the tests to verify they fail**

Run: `npx vitest run src/lib/movement/api.test.ts`
Expected: FAIL with missing modules.

- [ ] **Step 4: Implement types, formatting, and API client**

Build `MovementApi` on `CoreClient.fetch` with a local `requestJson`, exactly like `NotesApi`. Keep `types.ts` free of React and fetch.

- [ ] **Step 5: Run the tests to verify they pass**

Run: `npx vitest run src/lib/movement/api.test.ts`
Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git add src/lib/movement
git commit -m "feat(movement): add frontend data layer"
```

---

### Task 8: Movement page, summary, and session list

**Files:**
- Create: `src/components/movement/MovementShell.tsx`
- Create: `src/components/movement/SessionCard.tsx`
- Create: `src/components/movement/WeekStrip.tsx`
- Create: `src/components/movement/UnsureInbox.tsx`
- Create: `src/app/movement/page.tsx`
- Modify: `src/app/page.tsx` (home grid entry)
- Test: `src/components/movement/movement.test.tsx`

**Interfaces:**
- Consumes: `MovementApi`, types, and formatters from Task 7.
- Produces: `/movement` page with a summary card, 12-week strip, filter chips (`All | Walks | Runs | Unsure | Dismissed`), day-grouped list, candidate inbox, dismissed view with Restore, empty/error/offline states, and links to `/movement/session?id=`. The ChatUI navigation entry is added in Task 10A, not here.

- [ ] **Step 1: Write the failing component tests**

Pin:
- Summary renders minutes, distance, and active days from the API.
- Filter chips call `listSessions` with the right `kind`/`status`.
- A candidate session appears in the Unsure inbox and not in the main list.
- A dismissed session appears only in the Dismissed view, and Restore calls `updateSession(id, {status: "recorded"})`.
- Empty archive renders "No walks yet" with a link to chat, not zeros.
- An API error renders an error banner, not an empty list.
- Each `SessionCard` links to `/movement/session?id=<id>` and shows date, distance, duration, and place.

- [ ] **Step 2: Run the tests to verify they fail**

Run: `npx vitest run src/components/movement/movement.test.tsx`
Expected: FAIL with missing `MovementShell`.

- [ ] **Step 3: Implement the page and components**

Follow `src/app/notes/page.tsx` and `NotesShell` for boot/agent guards, `CoreProvider`, nav header, `max-w-5xl`, and 250 ms debounce where search exists. Use `article.card`, `--card-border`, potato accents, and 44 px controls. No fake numbers: show a skeleton while loading and an explicit error/empty state. Add the navigation entries last.

- [ ] **Step 4: Run the tests and type check**

Run: `npx vitest run src/components/movement/movement.test.tsx && npx tsc --noEmit`
Expected: PASS and no type errors.

- [ ] **Step 5: Commit**

```bash
git add src/components/movement src/app/movement/page.tsx src/app/page.tsx \
        src/components/movement/movement.test.tsx
git commit -m "feat(movement): add archive page and session list"
```

---

### Task 9: Session detail, route map, and charts

**Files:**
- Create: `src/components/movement/MovementMap.tsx`
- Create: `src/components/movement/SessionChart.tsx`
- Create: `src/components/movement/SplitsTable.tsx`
- Create: `src/components/movement/PlacePicker.tsx`
- Create: `src/components/movement/SessionDetail.tsx`
- Create: `src/app/movement/session/page.tsx`
- Modify: `package.json` (maplibre-gl, pmtiles, uplot)
- Test: `src/components/movement/session.test.tsx`

**Interfaces:**
- Consumes: `getSession`, `routeGeoJson`, `places`, `createPlace`, `updateSession`, `deleteSession`.
- Produces: `/movement/session?id=...` static page with `<Suspense>`, map, stat grid, splits, synced chart cursor, note/place/route-label editing, dismiss/delete with confirmation.

- [ ] **Step 1: Write the failing tests**

Mock MapLibre and uPlot; pin:
- Stats render distance, moving/elapsed time, pace (runs only), ascent, and splits.
- A missing id renders a "Session not found" panel.
- A route with no map style renders the plain-grid fallback and a "Basemap unavailable" note, not a blank card.
- Editing a note calls `updateSession` with the note.
- Dismiss sets `status="dismissed"`; delete asks for confirmation and calls `deleteSession`.
- `PlacePicker` shows existing places and creates a new one from the session start.
- Chart cursor state updates the map marker (assert the callback, not MapLibre internals).

- [ ] **Step 2: Run the tests to verify they fail**

Run: `npx vitest run src/components/movement/session.test.tsx`
Expected: FAIL with missing `SessionDetail`.

- [ ] **Step 3: Install and wire the map/chart dependencies**

Add `maplibre-gl` (v6, ESM-only, WebGL2), `pmtiles`, and `uplot` to `package.json`. Import MapLibre only through a client-only dynamic import (`ssr: false`) inside a `'use client'` wrapper; register the PMTiles protocol once at module scope; read the style URL from `NEXT_PUBLIC_MOVEMENT_MAP_STYLE` (default `/map/style.json`). Draw the route as a GeoJSON line with start/end markers, no external sprites/fonts, and visible "© OpenStreetMap" attribution. Add a CSP compatible with MapLibre workers (`worker-src 'self'`, `img-src 'self' data: blob:`, `connect-src 'self'`). If WebGL2 is unavailable, render the plain-grid fallback.

- [ ] **Step 4: Implement the detail page**

Copy the `/polestar/goal?id=` Suspense pattern exactly. Use `--card`, potato tokens, mobile-first layout. Convert pace display: runs prominent, walks secondary. `uPlot` gets at most 3000 decimated samples with x in seconds and 1:1 point indexing; sync its cursor to a map marker with rAF throttling and a guarded ResizeObserver. Never render raw per-second pace.

- [ ] **Step 5: Run tests, type check, and build**

Run: `npx vitest run src/components/movement/session.test.tsx && npx tsc --noEmit`
Expected: PASS, no type errors. Then `npm run build` and confirm `out/movement/session.html` exists.

- [ ] **Step 6: Commit**

```bash
git add src/components/movement src/app/movement/session package.json package-lock.json
git commit -m "feat(movement): add session detail, map and charts"
```

---

### Task 10A: Live route cards in classic and voice chat

**Files:**
- Create: `src/components/movement/MovementRouteCard.tsx`
- Modify: `src/components/chat/ChatBase.tsx` (`cards?: MovementCard[]` on `ChatMessage`; render under the bubble)
- Modify: `src/app/(app)/chat/[entityId]/ChatUI.tsx` (handle `tool_result`; attach cards; voice-mode card under `LiveCaptions`; System Navigation entry; preserve the uncommitted barge-in line)
- Modify: `src/lib/core/types.ts` (fix tool event field names; add card type)
- Test: `src/components/movement/route-card.test.tsx`
- Test: `src/app/chat/ChatUI.test.tsx` (extend)

**Interfaces:**
- Consumes: live `tool_result` frames `{id, name, result}`.
- Produces: a tappable in-app `<Link>` card in classic mode and a compact card under `LiveCaptions` in voice mode. Cards are ephemeral after a reload in this task; durability is Task 10B.

- [ ] **Step 1: Write the failing card tests**

Pin:
- `ChatBase` renders a card for a message with `cards`.
- `ChatUI` handles `tool_result` with `result.cards`, uses `event.data.name` (not `tool_name`), and attaches the card to the last model message immediately.
- A failed result (`ok: false` or `error`) renders no card.
- Voice mode renders the compact card under `LiveCaptions`.
- The card href is `/movement/session?id=<id>` and is an in-app link (no `target="_blank"`).

- [ ] **Step 2: Run the tests to verify they fail**

Run: `npx vitest run src/components/movement/route-card.test.tsx src/app/chat/ChatUI.test.tsx`
Expected: FAIL — cards are not rendered.

- [ ] **Step 3: Implement the live card surface**

Add the optional field to `ChatMessage`, render `MovementRouteCard` under the bubble, handle the `tool_result` event before `done`, and attach cards immutably. Fix the stale TS event types to `{id, name, arguments}` and `{id, name, result}`. Add the `/movement` entry to the ChatUI System Navigation grid.

- [ ] **Step 4: Preserve the uncommitted owner change**

`src/app/(app)/chat/[entityId]/ChatUI.tsx` already has an uncommitted `bargeInThreshold: 0.04` line. Keep it in the working tree. At commit time, save the owner's diff, revert only that file, apply this task's ChatUI changes, commit, then re-apply the owner's diff with `git apply`. Verify the final file still contains `bargeInThreshold: 0.04`. Do not commit the owner's line as part of this task.

- [ ] **Step 5: Run the tests, type check, and build**

Run: `npx vitest run src/components/movement/route-card.test.tsx src/app/chat/ChatUI.test.tsx && npx tsc --noEmit && npm run build`
Expected: PASS and a clean build.

- [ ] **Step 6: Commit**

```bash
git add src/components/movement/MovementRouteCard.tsx src/components/chat/ChatBase.tsx \
        src/lib/core/types.ts src/components/movement/route-card.test.tsx \
        "src/app/(app)/chat/[entityId]/ChatUI.tsx" src/app/chat/ChatUI.test.tsx
git commit -m "feat(movement): render route cards in chat"
```

---

### Task 10B: Card durability across reload and sync

**Files:**
- Modify: `src/lib/core/db.ts` (`meta` on `CachedMessage`; Dexie version bump)
- Modify: `src/lib/core/sync.ts` (copy `meta` on pull)
- Modify: `src/app/(app)/chat/[entityId]/ChatUI.tsx` (map `meta.cards` in the history loader; preserve the uncommitted barge-in line; commit only this task's hunks after reverting and re-applying the owner's line)
- Test: `src/app/chat/ChatUI.test.tsx` (extend)

**Interfaces:**
- Consumes: persisted `messages.meta_json.cards` from Task 6.
- Produces: cards survive a reload from IndexedDB and a sync pull; no backend change is needed in this task.

- [ ] **Step 1: Write the failing reload test**

Pin:
- A cached message row with `meta.cards` renders the card after a simulated reload.
- A `SyncEngine.pull` change carrying `meta.cards` upserts the card into Dexie.
- Existing cached messages without `meta` still load (migration is additive).

- [ ] **Step 2: Run the test to verify it fails**

Run: `npx vitest run src/app/chat/ChatUI.test.tsx -t "card after reload"`
Expected: FAIL — no `meta` field in the cache.

- [ ] **Step 3: Implement the Dexie migration and sync copy**

Add `meta?: { cards?: MovementCard[] }` to `CachedMessage`, bump the Dexie schema version by one with an additive upgrade, copy `meta` in `SyncEngine.pull`, and map it in the ChatUI history loader. Follow the existing Dexie versioning pattern; never rewrite or drop the messages store.

- [ ] **Step 4: Run the tests, type check, and build**

Run: `npx vitest run src/app/chat/ChatUI.test.tsx && npx tsc --noEmit && npm run build`
Expected: PASS, clean build.

- [ ] **Step 5: Commit**

```bash
git add src/lib/core/db.ts src/lib/core/sync.ts \
        "src/app/(app)/chat/[entityId]/ChatUI.tsx" src/app/chat/ChatUI.test.tsx
git commit -m "feat(movement): persist chat route cards across reloads"
```

---

### Task 11: Map hosting, backup, and configuration

**Files:**
- Modify: `deploy/Caddyfile` (dedicated `/map/*` handler before the SPA catch-all)
- Modify: `scripts/backup.sh` (archive `data/movement/raw`)
- Modify: `scripts/restore.sh` (restore raw files when present)
- Modify: `.env.example` (`POTAETO_MOVEMENT_RAW_DIR`, `NEXT_PUBLIC_MOVEMENT_MAP_STYLE`, `MOVEMENT_MAP_BBOX`)
- Create: `scripts/movement-map-extract.sh`
- Create: `deploy/map/style.json` (local style template: pmtiles source, self-hosted glyphs/sprites, no remote URLs)
- Create: `modules/movement/docs/map.md`
- Test: `bash -n` on the scripts; `scripts/check-pii.sh`

**Interfaces:**
- Produces: `/map/<file>` served by Caddy with range requests and 404 on missing files; a documented extract command; backup/restore including raw files.

- [ ] **Step 1: Write the Caddy rule**

Add before the catch-all:

```caddy
handle /map/*.pmtiles {
    root * /opt/potaeto/maps
    header Content-Type application/vnd.pmtiles
    header Cache-Control "public, max-age=31536000, immutable"
    file_server
}
handle /map/* {
    root * /opt/potaeto/maps
    file_server
}
```

Do not enable compression on these paths. Do not add `try_files` to the map
handlers: a missing tile must return 404, never `index.html`. Confirm
`/map/style.json`, `/map/glyphs/*`, and the versioned `.pmtiles` file resolve,
that `curl -r 0-127` returns `206` with `Content-Range`, and that a missing tile
returns 404. Keep Caddy access logs off for `/map/*` (or the tile log becomes a
location log).

- [ ] **Step 2: Add the extract helper**

`scripts/movement-map-extract.sh` reads `.env.map` (git-ignored; `MOVEMENT_MAP_BBOX`
required, never committed), `MOVEMENT_MAP_OUT` (default `/opt/potaeto/maps/region-<build>.pmtiles`),
and runs `pmtiles extract` against a pinned Protomaps build date with
`--maxzoom="${MOVEMENT_MAP_MAXZOOM:-15}" --download-threads=8`. Then run
`pmtiles verify` and `pmtiles show`. It refuses to run when the bbox is unset,
malformed, or the output path is inside the repo. Document the optional second
world z0–6 source for tracks outside the regional extract.

- [ ] **Step 3: Extend backup and restore**

In `backup.sh`, after the DB snapshot, `tar -czf` the raw directory (mode 0600) when it exists, and include it in the weekly rotation. In `restore.sh`, restore the matching raw archive beside the DB, validating the tarball first. Test with a temporary fake raw file.

- [ ] **Step 4: Document and verify**

`modules/movement/docs/map.md` explains the extract, Caddy path, attribution, and the privacy rule (no bbox in the repo). Add `deploy/map/style.json` as the source template served at `/map/style.json`: `sources.movement` uses `pmtiles:///map/region-<build>.pmtiles`, glyphs point at `/map/glyphs/{fontstack}/{range}.pbf`, sprites at `/map/sprites/`, and no URL points off-origin. Document downloading the four Protomaps fontstacks and sprites into `/opt/potaeto/maps/` (about 12 MB; not committed). Run:

```bash
bash -n scripts/movement-map-extract.sh scripts/backup.sh scripts/restore.sh
bash scripts/check-pii.sh
```

Expected: no syntax errors, PII clean.

- [ ] **Step 5: Commit**

```bash
git add deploy/Caddyfile deploy/map/style.json scripts/backup.sh scripts/restore.sh scripts/movement-map-extract.sh \
        modules/movement/docs/map.md .env.example
git commit -m "feat(movement): host self-contained map tiles and back up raw tracks"
```

---

### Task 12: Tauri movement plugin skeleton and JS bridge

**Files:**
- Create: `src-tauri/plugins/tauri-plugin-movement/Cargo.toml`
- Create: `src-tauri/plugins/tauri-plugin-movement/build.rs`
- Create: `src-tauri/plugins/tauri-plugin-movement/src/lib.rs`
- Create: `src-tauri/plugins/tauri-plugin-movement/src/commands.rs`
- Create: `src-tauri/plugins/tauri-plugin-movement/src/mobile.rs`
- Create: `src-tauri/plugins/tauri-plugin-movement/src/desktop.rs`
- Create: `src-tauri/plugins/tauri-plugin-movement/src/models.rs`
- Create: `src-tauri/plugins/tauri-plugin-movement/src/error.rs`
- Create: `src-tauri/plugins/tauri-plugin-movement/permissions/default.toml`
- Create: `src-tauri/plugins/tauri-plugin-movement/android/build.gradle.kts`
- Create: `src-tauri/plugins/tauri-plugin-movement/android/src/main/AndroidManifest.xml`
- Create: `src-tauri/plugins/tauri-plugin-movement/android/src/main/java/com/potaeto/movement/MovementPlugin.kt`
- Modify: `src-tauri/Cargo.toml`, `src-tauri/src/lib.rs`, `src-tauri/capabilities/mobile.json`
- Create: `src/lib/native/movement.ts`
- Test: `src/lib/native/movement.test.ts`

**Interfaces:**
- Plugin id `movement`; commands `configure`, `arm`, `disarm`, `start`, `stop`, `pause`, `resume`, `get_state`, `request_permissions`. `configure(baseUrl, token)` stores the core URL and device token in app-private storage for background uploads.
- Events: `movement` / `state` with `{armed, recording, sessionId, startedAt, points, error}`.
- JS bridge `MovementBridge` exposes the same names and gates on `isTauri()` + Android, mirroring `src/lib/native/audiobook.ts`.

- [ ] **Step 1: Copy the audiobook plugin skeleton**

Follow `src-tauri/plugins/tauri-plugin-audiobook/` exactly for crate layout, `links = "tauri-plugin-movement"`, `build.rs` `COMMANDS` + `.android_path("android")`, `Builder::new("movement")`, `mobile.rs` registering `com.potaeto.movement.MovementPlugin`, and a desktop stub. Use `compileSdk = 37`, `minSdk = 24`, `implementation(project(":tauri-android"))`.

- [ ] **Step 2: Implement stub commands**

Rust commands proxy to the Android plugin; the Kotlin `MovementPlugin` returns a stub `state` and implements the permission check methods. No service yet. Commands must never throw across the boundary; return `Result<_, MovementError>`.

- [ ] **Step 3: Register and gate**

Add the path dependency to the app `Cargo.toml`, `.plugin(tauri_plugin_movement::init())` in `lib.rs`, and `"movement:default"` to `capabilities/mobile.json` only.

- [ ] **Step 4: Write the JS bridge and its test**

Gate on `isTauri()` and Android; dynamically import `@tauri-apps/api/core`; expose the command names; test the non-Tauri path returns `unavailable` without importing Tauri. Test the event subscription wiring with a mocked `addPluginListener`.

- [ ] **Step 5: Verify**

Run:
```bash
cd src-tauri && cargo check
cd .. && npx tsc --noEmit
```
Expected: both clean. Do not build the APK yet.

- [ ] **Step 6: Commit**

```bash
git add src-tauri/plugins/tauri-plugin-movement src-tauri/Cargo.toml \
        src-tauri/src/lib.rs src-tauri/capabilities/mobile.json \
        src/lib/native/movement.ts src/lib/native/movement.test.ts
git commit -m "feat(movement): add Tauri movement plugin skeleton"
```

---

### Task 13: Tap-to-start recorder, local store, and permissions

**Files:**
- Create: `src-tauri/plugins/tauri-plugin-movement/android/src/main/java/com/potaeto/movement/MovementStore.kt`
- Create: `src-tauri/plugins/tauri-plugin-movement/android/src/main/java/com/potaeto/movement/WalkRecorderService.kt`
- Create: `src-tauri/plugins/tauri-plugin-movement/android/src/main/java/com/potaeto/movement/LocationSource.kt`
- Create: `src-tauri/plugins/tauri-plugin-movement/android/src/main/java/com/potaeto/movement/MovementNotifications.kt`
- Create: `src-tauri/plugins/tauri-plugin-movement/android/src/main/java/com/potaeto/movement/MovementPermissions.kt`
- Create: `src-tauri/plugins/tauri-plugin-movement/android/src/main/java/com/potaeto/movement/Uploader.kt`
- Modify: `MovementPlugin.kt`
- Modify: `src-tauri/plugins/tauri-plugin-movement/android/src/main/AndroidManifest.xml`
- Modify: `src-tauri/gen/android/app/src/main/AndroidManifest.xml`
- Create: `src/components/movement/CaptureSetup.tsx`
- Test: `src/components/movement/capture-setup.test.tsx`

**Interfaces:**
- `MovementStore` uses `SQLiteOpenHelper` with WAL and tables `sessions(id TEXT PRIMARY KEY, started_wall INTEGER, started_elapsed_ns INTEGER, state TEXT, last_seq INTEGER, acked_seq INTEGER, heartbeat INTEGER)`, `points(session_id TEXT, seq INTEGER, t_wall INTEGER, t_elapsed_ns INTEGER, lat REAL, lon REAL, ele REAL, accuracy REAL, speed REAL, PRIMARY KEY(session_id, seq))`, and `events(session_id TEXT, seq INTEGER, t_wall INTEGER, kind TEXT, payload TEXT, PRIMARY KEY(session_id, seq))`.
- `LocationSource` uses `FusedLocationProviderClient` when available, else `LocationManager.GPS_PROVIDER`; 1 Hz, `minUpdateDistance=0`, high accuracy.
- `WalkRecorderService` is a `health|location` FGS; persists the session before requesting fixes; flushes every 5 s; heartbeat every 30 s; resumes a fresh open session after restart, finalizes a stale one.
- `Uploader` posts `POST /v1/movement/sessions`, chunked points (uncompressed in v1, `from_seq`, no `Idempotency-Key` needed because `(session_id, seq)` is the key), the event batch, and `complete`; persists `acked_seq`; retries with backoff; never blocks capture; deletes local rows only after the completed session is acknowledged.
- `MovementConfig` stores `baseUrl` and the device bearer token from `configure(...)` in `EncryptedSharedPreferences` (AndroidX Security Crypto) so the uploader can authenticate while the WebView is suspended. The JS bridge reads `potaeto_core_url` and `potaeto_device_token` from `localStorage` and calls `configure` before `arm`/`start`. Production URLs must be HTTPS; cleartext HTTP is debug-only.

- [ ] **Step 1: Add the manifest and Gradle surface**

Add the permission set from the design's Android section to the app manifest, and declare the service in the plugin manifest. Add to the plugin `android/build.gradle.kts`: `implementation("com.google.android.gms:play-services-location:21.3.0")` and `implementation("androidx.security:security-crypto:1.1.0")` (or the current stable versions), plus the Kotlin coroutines dependency if the service uses them.

```xml
<service
    android:name="com.potaeto.movement.WalkRecorderService"
    android:exported="false"
    android:stopWithTask="false"
    android:foregroundServiceType="health|location" />
```

- [ ] **Step 2: Write the failing permission/setup tests**

Pin the UI logic: missing `ACTIVITY_RECOGNITION` shows the sensor step; missing fine location shows the location step; missing background location explains the settings-page grant and keeps tap-to-start available; a denied notification still allows arming with a warning; "Unrestricted" is reported from `isIgnoringBatteryOptimizations`.

- [ ] **Step 3: Implement the store and service**

Write the SQLite schema, a `start(sessionId)` path that writes the row before subscribing, `onLocationChanged` that inserts a batched point every 5 s, pause/resume/gps_gap events, and `stop()` that marks the session complete and hands it to the uploader. The uploader sends points, then events, then `complete`, and deletes local rows only after the server acknowledges. Use `elapsedRealtimeNanos()` for the monotonic timestamp and `System.currentTimeMillis()` for wall time. Do not hold a wakelock. Implement `configure(baseUrl, token)` with `EncryptedSharedPreferences`; the JS bridge calls it before arming or starting.

- [ ] **Step 4: Implement permissions and the setup panel**

`MovementPermissions.kt` exposes `check`, `requestForeground`, and `requestBackground` (the last opens app location settings and re-checks on resume). `CaptureSetup.tsx` renders the four-step checklist with OEM battery guidance, links to the system screens, and a Verify button. It never blocks the archive view.

- [ ] **Step 5: Build and verify**

Run:
```bash
npm run build
npx tsc --noEmit
cd src-tauri && cargo check
cd .. && npx tauri android build --debug --target aarch64 --apk
```
Expected: APK at `src-tauri/gen/android/app/build/outputs/apk/universal/debug/app-universal-debug.apk`. If the phone is connected, install with `adb install -r`, start a 5-minute walk, lock the screen, and confirm `dumpsys activity services com.potaeto.app` shows the `health|location` service and logcat shows fixes every second.

- [ ] **Step 6: Commit**

```bash
git add src-tauri/plugins/tauri-plugin-movement src-tauri/gen/android/app/src/main/AndroidManifest.xml \
        src/components/movement/CaptureSetup.tsx src/components/movement/capture-setup.test.tsx
git commit -m "feat(movement): add tap-to-start Android recorder"
```

---

### Task 14: Automatic walk detection, boot resume, and the capture spike

**Files:**
- Create: `src-tauri/plugins/tauri-plugin-movement/android/src/main/java/com/potaeto/movement/AutoDetect.kt`
- Create: `src-tauri/plugins/tauri-plugin-movement/android/src/main/java/com/potaeto/movement/BootAndClockReceiver.kt`
- Modify: `WalkRecorderService.kt` (armed phase, upgrade to `health|location`)
- Modify: `MovementPlugin.kt` (`arm`/`disarm`, state events)
- Modify: `src/components/movement/CaptureSetup.tsx` (auto-detection toggle + explanation)
- Create: `scripts/movement-spike.sh`
- Create: `modules/movement/docs/capture.md`
- Test: `src/components/movement/capture-setup.test.tsx` (extend)

**Interfaces:**
- Armed: `health` FGS, `TYPE_SIGNIFICANT_MOTION` re-armed after each trigger, `TYPE_STEP_COUNTER` batched, `TYPE_STEP_DETECTOR` for 60–90 s after a trigger, 15-minute `AlarmManager.setAndAllowWhileIdle` watchdog.
- Candidate: 30 s window, ≥ 28 steps, cadence ≥ 54, CV ≤ 0.55.
- Confirm: 60 s window, ≥ 60 steps, cadence 60–150, CV ≤ 0.45, no pause > 5 s; then upgrade to `health|location` and start provisional GPS.
- End: 120 s with no steps and speed < 0.3 m/s; then persist and return to armed.
- Boot: `BOOT_COMPLETED` / `MY_PACKAGE_REPLACED` / `TIME_SET` re-arm the watcher; an in-progress session resumes only if background location is granted, else it finalizes as a candidate.

- [ ] **Step 1: Implement the detector state machine**

Follow the design's thresholds exactly. Compute cadence from step-detector timestamps, not counter deltas. Re-arm significant motion after every trigger. Log every window's `n`, cadence, CV, and longest pause behind a debug flag for the spike.

- [ ] **Step 2: Implement the FGS upgrade and boot receiver**

Start as `FOREGROUND_SERVICE_TYPE_HEALTH`; on confirmation call `startForeground()` again with `HEALTH|LOCATION`. Add `BootAndClockReceiver` and `stopWithTask="false"`. Call Tauri `prevent_exit()` while armed and relax it on disarm.

- [ ] **Step 3: Add the setup toggle and honest copy**

The toggle explains the persistent notification, the battery setting, and what happens if background location is denied (notification prompt instead of silent capture). Turning it off returns to tap-only.

- [ ] **Step 4: Write the spike script**

`scripts/movement-spike.sh` runs the adb measurement protocol from the research: reset `batterystats`, mark the charge counter, run a scenario for 60 minutes, print `%/hour`, Freecess lines, service state, and fix count. Include three scenarios: armed idle, 60-minute walk, and a reboot mid-walk. Never hard-code a device id or host.

- [ ] **Step 5: Build, install, and run the spike**

Run:
```bash
npm run build && npx tauri android build --debug --target aarch64 --apk
bash scripts/movement-spike.sh idle
```
Expected: idle ≤ 1 %/hour, walk recorded with a route and zero Freecess freezes, detection latency ≤ 60 s, recall ≥ 4 of 5 walks. Record the measured numbers in `modules/movement/docs/capture.md`. If the phone is unavailable, record BLOCKED with the exact command list and leave the phase open.

- [ ] **Step 6: Commit**

```bash
git add src-tauri/plugins/tauri-plugin-movement src/components/movement/CaptureSetup.tsx \
        src/components/movement/capture-setup.test.tsx scripts/movement-spike.sh \
        modules/movement/docs/capture.md
git commit -m "feat(movement): add automatic walk detection and capture spike"
```

---

### Task 15: End-to-end verification and handover

**Files:**
- Modify: `docs/archive/legacy-mvp/context.md` (new Movement subsystem, routes, tables, env vars)
- Modify: `README.md` (Movement feature line)
- Test: run the full verification matrix

- [ ] **Step 1: Run the backend suite**

```bash
cd apps/orchestrator && uv run --extra dev pytest -q
```
Expected: all pass, no warnings introduced by Movement.

- [ ] **Step 2: Run the frontend suite and build**

```bash
npx tsc --noEmit
npx vitest run
npm run build
node scripts/check-static-export.mjs
```
Expected: clean.

- [ ] **Step 3: Run the end-to-end fixture flow**

Start the core locally, pair a test device, import the clean GPX through `POST /v1/movement/import`, then call the agent with "how far did I walk this week?" and confirm the answer matches `GET /v1/movement/summary` exactly and includes a route card. Record the transcript in the task report.

- [ ] **Step 4: Privacy checks**

```bash
bash scripts/check-pii.sh
```
Plus: open `/movement` with devtools network logging and confirm no external hosts; grep the built `out/` for `openstreetmap.org`, `googleapis`, `mapbox`, and font CDNs; confirm deleting a session removes samples and the raw file.

- [ ] **Step 5: Update project docs**

Add Movement to `docs/archive/legacy-mvp/context.md`: tables, routes, tools, env vars (`POTAETO_MOVEMENT_TZ`, `POTAETO_MOVEMENT_RAW_DIR`, `NEXT_PUBLIC_MOVEMENT_MAP_STYLE`), and the capture model. Add one line to `README.md`.

- [ ] **Step 6: Commit**

```bash
git add docs/archive/legacy-mvp/context.md README.md
git commit -m "docs(movement): document the movement subsystem"
```

