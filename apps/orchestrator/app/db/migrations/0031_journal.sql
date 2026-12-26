-- 0031_journal.sql
-- Self journal: entries, sealed segments, FTS5 search index, live-helper
-- bubbles, deletion tombstones, and per-user key/value settings.
-- Additive only: new tables, so CREATE ... IF NOT EXISTS makes a
-- rollback-reapply (schema_version rolled back, migration re-run) safe.
--
-- Conventions match the rest of the schema: TEXT ULID ids, UTC text
-- timestamps, JSON in *_json columns. user_id carries no FK (library
-- precedent) so journal rows never depend on user-row lifecycle;
-- tombstones deliberately carry no FK to journal_entries either, because
-- a tombstone must survive the entry it purges from offsite copies.
-- Deletion is soft (state='deleted' + deleted_at): the row keeps the
-- youtube_video_id the tombstone drain needs, while segments, bubbles,
-- and FTS rows are purged immediately.

CREATE TABLE IF NOT EXISTS journal_entries (
    id                   TEXT PRIMARY KEY,
    user_id              TEXT NOT NULL,
    device_id            TEXT NOT NULL,
    session_id           TEXT NOT NULL,
    captured_at          TEXT NOT NULL,  -- device wall clock at capture (immutable)
    received_at          TEXT NOT NULL DEFAULT (datetime('now')),
    tz_offset_min        INTEGER NOT NULL DEFAULT 0,
    tz_name              TEXT,
    duration_sec         REAL,
    modality             TEXT NOT NULL DEFAULT 'video'
                         CHECK (modality IN ('video', 'audio_only')),
    prompt_id            TEXT,
    prompt_text          TEXT,
    energy_1_10          INTEGER CHECK (energy_1_10 IS NULL OR energy_1_10 BETWEEN 1 AND 10),
    mood_1_5             INTEGER CHECK (mood_1_5 IS NULL OR mood_1_5 BETWEEN 1 AND 5),
    state                TEXT NOT NULL DEFAULT 'receiving'
                         CHECK (state IN ('receiving', 'server_verified', 'deleted')),
    segment_count        INTEGER NOT NULL DEFAULT 0,
    manifest_sha256      TEXT,
    audio_path           TEXT,  -- relative to the journal root, set by the pipeline
    thumb_path           TEXT,  -- relative to the journal root, set by the pipeline
    transcript_text      TEXT NOT NULL DEFAULT '',
    transcript_words_json TEXT NOT NULL DEFAULT '[]',
    transcript_model     TEXT NOT NULL DEFAULT '',
    transcript_path      TEXT,
    transcript_status    TEXT NOT NULL DEFAULT 'pending'
                         CHECK (transcript_status IN ('pending', 'done', 'failed')),
    transcript_error     TEXT,
    summary_json         TEXT NOT NULL DEFAULT '{}',
    summary_memory_ref   TEXT,
    summary_status       TEXT NOT NULL DEFAULT 'pending'
                         CHECK (summary_status IN ('pending', 'done', 'failed')),
    summary_error        TEXT,
    crisis_flag          INTEGER NOT NULL DEFAULT 0,
    youtube_video_id     TEXT,
    offloaded_at         TEXT,
    backup_verified_at   TEXT,
    deleted_at           TEXT,
    created_at           TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at           TEXT NOT NULL DEFAULT (datetime('now')),
    rev                  INTEGER NOT NULL DEFAULT 1,
    UNIQUE (user_id, device_id, session_id)
);

CREATE INDEX IF NOT EXISTS idx_journal_entries_user_captured
    ON journal_entries(user_id, captured_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_journal_entries_state_captured
    ON journal_entries(state, captured_at);
CREATE INDEX IF NOT EXISTS idx_journal_entries_transcript_pending
    ON journal_entries(state, transcript_status, captured_at);

CREATE TABLE IF NOT EXISTS journal_segments (
    id          TEXT PRIMARY KEY,
    entry_id    TEXT NOT NULL REFERENCES journal_entries(id) ON DELETE CASCADE,
    user_id     TEXT NOT NULL DEFAULT '',
    seq         INTEGER NOT NULL,
    segment_id  TEXT NOT NULL,  -- deterministic deviceId:sessionId:seq
    sha256      TEXT NOT NULL,
    nbytes      INTEGER NOT NULL DEFAULT 0,
    ext         TEXT NOT NULL DEFAULT 'webm',
    path        TEXT,  -- relative to the journal root
    acked_at    TEXT NOT NULL DEFAULT (datetime('now')),
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (entry_id, seq),
    UNIQUE (entry_id, sha256),
    UNIQUE (segment_id)
);

CREATE INDEX IF NOT EXISTS idx_journal_segments_entry
    ON journal_segments(entry_id, seq);

-- Standalone FTS5 index (not content-linked): the repository upserts one
-- row per entry, preserving whichever of summary/transcript was not just
-- written. entry_id/user_id are UNINDEXED join/filter columns.
CREATE VIRTUAL TABLE IF NOT EXISTS journal_fts USING fts5(
    entry_id UNINDEXED,
    user_id UNINDEXED,
    summary,
    transcript
);

CREATE TABLE IF NOT EXISTS journal_live_bubbles (
    id         TEXT PRIMARY KEY,
    entry_id   TEXT NOT NULL REFERENCES journal_entries(id) ON DELETE CASCADE,
    user_id    TEXT NOT NULL DEFAULT '',
    category   TEXT NOT NULL DEFAULT '',
    text       TEXT NOT NULL,
    engaged    INTEGER NOT NULL DEFAULT 0,
    pinned     INTEGER NOT NULL DEFAULT 0,
    shown_at   TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_journal_bubbles_entry
    ON journal_live_bubbles(entry_id, created_at);

CREATE TABLE IF NOT EXISTS journal_tombstones (
    id               TEXT PRIMARY KEY,
    user_id          TEXT NOT NULL DEFAULT '',
    entry_id         TEXT NOT NULL,  -- no FK: must outlive the purged entry
    kind             TEXT NOT NULL CHECK (kind IN ('youtube', 'backup')),
    state            TEXT NOT NULL DEFAULT 'pending'
                     CHECK (state IN ('pending', 'done', 'failed')),
    youtube_video_id TEXT,
    attempts         INTEGER NOT NULL DEFAULT 0,
    last_error       TEXT,
    done_at          TEXT,
    created_at       TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at       TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (entry_id, kind)
);

CREATE INDEX IF NOT EXISTS idx_journal_tombstones_pending
    ON journal_tombstones(state, created_at);

CREATE TABLE IF NOT EXISTS journal_settings (
    user_id    TEXT NOT NULL,
    key        TEXT NOT NULL,
    value      TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (user_id, key)
);
