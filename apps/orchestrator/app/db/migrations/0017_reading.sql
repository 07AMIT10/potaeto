-- Kindle <-> audiobook reading sync. Additive only.

CREATE TABLE IF NOT EXISTS reading_text_sources (
    id             TEXT PRIMARY KEY,
    user_id        TEXT NOT NULL REFERENCES users(id),
    work_id        TEXT NOT NULL REFERENCES works(id) ON DELETE CASCADE,
    format         TEXT NOT NULL CHECK (format IN ('epub','azw3','mobi')),
    source_path    TEXT NOT NULL,          -- relative to a configured root
    cache_path     TEXT NOT NULL,          -- JSON map under data/reading/
    title          TEXT NOT NULL DEFAULT '',
    author         TEXT NOT NULL DEFAULT '',
    asin           TEXT,
    total_chars    INTEGER NOT NULL DEFAULT 0,
    total_bytes    INTEGER NOT NULL DEFAULT 0,
    chapter_count  INTEGER NOT NULL DEFAULT 0,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    deleted_at     TEXT,
    UNIQUE(user_id, work_id, format)
);

CREATE INDEX IF NOT EXISTS idx_reading_text_sources_work
    ON reading_text_sources(user_id, work_id, deleted_at);

CREATE TABLE IF NOT EXISTS reading_progress (
    id               TEXT PRIMARY KEY,
    user_id          TEXT NOT NULL REFERENCES users(id),
    work_id          TEXT NOT NULL REFERENCES works(id) ON DELETE CASCADE,
    source           TEXT NOT NULL CHECK (source IN ('kindle','koreader','audio','manual')),
    position_kind    TEXT NOT NULL CHECK (position_kind IN ('lpr','percent','char_offset','audio_seconds')),
    position_value   REAL NOT NULL DEFAULT 0,
    chapter_no       INTEGER,
    chapter_fraction REAL,
    percent          REAL,
    captured_at      TEXT NOT NULL,
    device_id        TEXT,
    raw_json         TEXT NOT NULL DEFAULT '{}',
    UNIQUE(user_id, work_id, source)
);

CREATE INDEX IF NOT EXISTS idx_reading_progress_work
    ON reading_progress(user_id, work_id, captured_at DESC);
