-- 0020_progress_trace.sql — append-only trace of listening-progress writes.
--
-- Every write to listening_progress leaves a row here: the old and new
-- position/status/client timestamp, the source and device that caused it, and
-- whether it was applied or ignored (with a reason). Additive only; rows are
-- deliberately not tied to works/assets with a foreign key so the audit trail
-- survives deletion of the underlying library rows.

CREATE TABLE IF NOT EXISTS listening_progress_events (
  id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL,
  work_id TEXT,
  asset_id TEXT NOT NULL,
  chapter_id TEXT,
  source TEXT NOT NULL,              -- progress_api | player_state | other
  device_id TEXT,
  endpoint TEXT NOT NULL DEFAULT '',
  old_position_seconds REAL,
  new_position_seconds REAL,
  old_status TEXT,
  new_status TEXT,
  old_client_updated_at TEXT,
  new_client_updated_at TEXT,
  applied INTEGER NOT NULL DEFAULT 1, -- 1 write applied, 0 ignored
  reason TEXT NOT NULL DEFAULT 'ok',  -- ok | stale_client_time | idle_zero_guard | ...
  raw_json TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_listening_progress_events_asset
  ON listening_progress_events(user_id, asset_id, created_at DESC);
