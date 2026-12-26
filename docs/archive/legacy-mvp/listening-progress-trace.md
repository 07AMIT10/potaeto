# Listening-progress trace (backend only)

Append-only, queryable audit of every write to `listening_progress`. Tracing is
best-effort and invisible to callers: the same row, status code, and response
body are returned whether or not the trace insert succeeds.

## Files

| File | Change |
| --- | --- |
| `apps/orchestrator/app/db/migrations/0020_progress_trace.sql` | New `listening_progress_events` table + `(user_id, asset_id, created_at DESC)` index. |
| `apps/orchestrator/app/db/repositories/progress_trace.py` | New `ProgressTraceRepo.record(...)` and `list_for_asset(user_id, asset_id, limit=100)`. IDs use `new_id("lpe")`; `created_at` is a UTC ISO timestamp with `Z`. |
| `apps/orchestrator/app/db/repositories/listening.py` | `ProgressRepo.upsert` now takes optional `source="unknown"`, `status=None`, `endpoint=""`. Captures the existing row, traces applied writes (`ok`) and ignored stale writes (`stale_client_time`) inside the same `write_transaction`, best-effort. |
| `apps/orchestrator/app/library/playback.py` | `put_state` passes `source="player_state"`, `status=resolved_status`, `endpoint="/v1/library/player"`. When the idle-zero guard skips the mirror, a `player_state` / `idle_zero_guard` / `applied=0` event is recorded. `heartbeat()` does not mirror progress, so it emits no event. |
| `apps/orchestrator/app/api/library.py` | `put_progress` passes `source="progress_api"`. New read route `GET /v1/library/progress/{asset_id}/trace`. |
| `apps/orchestrator/tests/test_library_api.py` | Trace before/after, stale-time, user-scoping, 500-cap, and trace-failure-is-invisible tests. |
| `apps/orchestrator/tests/test_library_player.py` | Idle-zero guard trace and player-state trace assertions. |
| `apps/orchestrator/tests/test_library_schema.py` | Migration smoke from an empty DB (versions 1..20 + table/index/idempotency). |

Only two production call sites of the listening `ProgressRepo.upsert` exist:
`app/api/library.py::put_progress` and `app/library/playback.py::PlaybackService.put_state`.
Both are labelled. Other direct `upsert` calls are test fixtures and keep the
default `source="unknown"`. The separate `ProgressRepo` in
`app/db/repositories/goals.py` is the unrelated Polestar goal-progress table and
was not touched.

## Migration

`0020_progress_trace` is additive: `CREATE TABLE IF NOT EXISTS` and
`CREATE INDEX IF NOT EXISTS`. No foreign keys, so the audit trail survives
deletion of works/assets. Existing rows are untouched.

Columns: `id`, `user_id`, `work_id`, `asset_id`, `chapter_id`, `source`,
`device_id`, `endpoint`, `old_position_seconds`, `new_position_seconds`,
`old_status`, `new_status`, `old_client_updated_at`, `new_client_updated_at`,
`applied`, `reason`, `raw_json`, `created_at`.

`applied` is `1` for a committed mirror write and `0` for an ignored write.
`reason` values used: `ok`, `stale_client_time`, `idle_zero_guard`.
`old_status` is always `NULL`: `listening_progress` has no status column, so an
old status is genuinely unknown rather than inferred from `playback_state`.
When `chapter_id`/`device_id` are omitted from a write, the trace records the
effective (COALESCE-preserved) values.

## API contract

`GET /v1/library/progress/{asset_id}/trace?limit=100`

* Device auth (`require_device`), scoped to `auth.user_id`.
* `404 {"detail": "asset_not_found"}` when the asset is missing or belongs to
  another user; the route queries `assets → recordings → works` with
  `works.user_id = auth.user_id` and excludes deleted works/recordings.
* `200 {"events": [...]}` with rows newest first (`created_at DESC, id DESC`).
* `limit` defaults to 100 and is clamped to 500 (minimum 1).
* Each event includes all table columns; `raw_json` is decoded from its JSON
  string into an object. `applied` is returned as `0`/`1`.
* Existing progress GET/PUT/DELETE routes and player routes are unchanged.

## Tests

Command (as specified):
`cd apps/orchestrator && uv run --with numpy --extra dev python -m pytest -q tests/test_library_api.py tests/test_library_player.py`
→ **44 passed**.

Same runner with `tests/test_library_schema.py` added → **49 passed**.

Full backend suite, same runner → **1399 passed, 4 skipped**.

`sh scripts/check-pii.sh` run before each commit.

## Deviations / notes

* The requested `endpoint` for progress writes is recorded as the route
  template `/v1/library/progress/{asset_id}` (not the concrete id), which keeps
  the value stable and low-cardinality.
* `raw_json` stores `{source, reason, requested_position_seconds,
  requested_client_updated_at}` rather than a copy of the whole request body;
  the structured columns already carry old/new values.
* The idle-zero guard traces even when no `listening_progress` row exists yet
  (old position is then `NULL`); this keeps "ignored write" events complete.
* No frontend file was changed; no build, deploy, push, or PR was performed.
