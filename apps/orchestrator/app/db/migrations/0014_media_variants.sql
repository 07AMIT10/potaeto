-- 0014_media_variants.sql
-- Derived audiobook media variants (M4B + HLS fMP4) and the durable
-- transcode queue that produces them.
--
-- Additive only: no existing table is altered. All statements are
-- idempotent so the file can be re-applied safely.

CREATE TABLE IF NOT EXISTS media_variants (
    id             TEXT PRIMARY KEY,
    asset_id       TEXT NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
    kind           TEXT NOT NULL CHECK (kind IN ('hls', 'm4b')),
    path           TEXT NOT NULL,
    status         TEXT NOT NULL DEFAULT 'pending'
                   CHECK (status IN ('pending', 'ready', 'failed', 'stale', 'blocked')),
    bytes          INTEGER NOT NULL DEFAULT 0,
    duration_ms    INTEGER NOT NULL DEFAULT 0,
    params_hash    TEXT NOT NULL DEFAULT '',
    created_at     TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at     TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_media_variants_asset
    ON media_variants(asset_id, kind);
CREATE UNIQUE INDEX IF NOT EXISTS idx_media_variants_params
    ON media_variants(asset_id, kind, params_hash);

CREATE TABLE IF NOT EXISTS transcode_jobs (
    id             TEXT PRIMARY KEY,
    asset_id       TEXT NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
    status         TEXT NOT NULL DEFAULT 'queued'
                   CHECK (status IN ('queued', 'running', 'succeeded',
                                     'failed', 'blocked', 'cancelled')),
    stage          TEXT NOT NULL DEFAULT 'queued',
    progress       REAL NOT NULL DEFAULT 0,
    params_json    TEXT NOT NULL DEFAULT '{}',
    error          TEXT,
    lease_owner    TEXT,
    lease_until    TEXT,
    created_at     TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at     TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_transcode_jobs_status
    ON transcode_jobs(status, created_at);
CREATE INDEX IF NOT EXISTS idx_transcode_jobs_asset
    ON transcode_jobs(asset_id, created_at);
