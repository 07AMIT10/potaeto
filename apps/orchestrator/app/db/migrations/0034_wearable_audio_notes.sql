-- 0034_wearable_audio_notes.sql
--
-- Chained 2-min voice-note segments, capture clock provenance, async Whisper
-- transcription state, and Notes-section linking on wearable_audio_clips.
--
-- Uses the 0030 table-rebuild pattern instead of bare ALTER TABLE ADD COLUMN
-- because SQLite lacks ADD COLUMN IF NOT EXISTS and the migration upgrade
-- tests roll schema_version back past 0027 and re-run later migrations.

CREATE TABLE wearable_audio_clips_rebuilt (
    id                  TEXT PRIMARY KEY,
    user_id             TEXT NOT NULL REFERENCES users(id),
    device_id           TEXT NOT NULL REFERENCES devices(id),
    session_id          TEXT REFERENCES wearable_sessions(id) ON DELETE SET NULL,
    duration_ms         INTEGER NOT NULL,
    sample_rate         INTEGER NOT NULL,
    byte_size           INTEGER NOT NULL,
    sha256              TEXT NOT NULL,
    rel_path            TEXT NOT NULL,
    created_at          TEXT NOT NULL,
    chain_id            TEXT,
    part_index          INTEGER NOT NULL DEFAULT 0,
    is_final            INTEGER NOT NULL DEFAULT 1,
    captured_utc_ms     INTEGER,
    clock_source        TEXT,
    transcript_text     TEXT,
    transcript_status   TEXT NOT NULL DEFAULT 'pending'
                        CHECK (transcript_status IN ('pending','processing','done','failed')),
    transcript_attempts INTEGER NOT NULL DEFAULT 0,
    transcript_started_at TEXT,
    transcript_error    TEXT,
    transcribed_at      TEXT,
    note_id             TEXT
);

-- Legacy clips were recorded before async transcription existed: mark them
-- done with an empty transcript so they are never auto-transcribed into
-- notes on upgrade. New rows keep the column default ('pending').
INSERT INTO wearable_audio_clips_rebuilt (
    id, user_id, device_id, session_id, duration_ms, sample_rate,
    byte_size, sha256, rel_path, created_at,
    transcript_status, transcript_text
)
SELECT
    id, user_id, device_id, session_id, duration_ms, sample_rate,
    byte_size, sha256, rel_path, created_at,
    'done', ''
FROM wearable_audio_clips;

DROP TABLE wearable_audio_clips;
ALTER TABLE wearable_audio_clips_rebuilt RENAME TO wearable_audio_clips;

CREATE INDEX IF NOT EXISTS idx_wearable_audio_user
    ON wearable_audio_clips(user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_wearable_audio_chain
    ON wearable_audio_clips(user_id, chain_id, part_index);
CREATE INDEX IF NOT EXISTS idx_wearable_audio_transcript_pending
    ON wearable_audio_clips(transcript_status, created_at);
