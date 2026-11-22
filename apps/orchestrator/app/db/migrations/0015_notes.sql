-- 0015_notes.sql
-- User-facing notes: verbatim capture with a draft/confirmed lifecycle.
--
-- Additive only: no existing table is altered. All statements are idempotent
-- so the file can be re-applied safely.

CREATE TABLE IF NOT EXISTS notes (
    id             TEXT PRIMARY KEY,
    user_id        TEXT NOT NULL REFERENCES users(id),
    title          TEXT NOT NULL DEFAULT '',
    quote          TEXT NOT NULL DEFAULT '',
    body           TEXT NOT NULL DEFAULT '',
    source         TEXT NOT NULL DEFAULT 'manual'
                   CHECK (source IN ('voice','chat','manual','kindle','audio','import')),
    status         TEXT NOT NULL DEFAULT 'draft'
                   CHECK (status IN ('draft','confirmed','archived')),
    anchor_type    TEXT NOT NULL DEFAULT 'none'
                   CHECK (anchor_type IN ('none','goal','book','audio','day')),
    anchor_id      TEXT,
    anchor_label   TEXT,
    tags_json      TEXT NOT NULL DEFAULT '[]',
    captured_at    TEXT NOT NULL,
    confirmed_at   TEXT,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    deleted_at     TEXT
);

CREATE INDEX IF NOT EXISTS idx_notes_user_status
    ON notes(user_id, deleted_at, status, captured_at DESC);
CREATE INDEX IF NOT EXISTS idx_notes_user_anchor
    ON notes(user_id, anchor_type, anchor_id, captured_at DESC);
CREATE INDEX IF NOT EXISTS idx_notes_user_captured
    ON notes(user_id, deleted_at, captured_at DESC);
