-- 0027_wearable_commands_set_config.sql
--
-- Migration 0025 was edited in place to allow the `set_config` action, but the
-- runner records applied versions: databases that already ran the original
-- 0025 keep the old CHECK and reject `set_config` with an IntegrityError.
-- SQLite cannot ALTER a CHECK constraint, so rebuild the table with the
-- extended allow-list and carry every existing row over. Indexes on the old
-- table are dropped with it and recreated below. This migration is recorded in
-- schema_version like any other, so it runs exactly once per database (fresh
-- databases simply rebuild the empty table).

CREATE TABLE wearable_commands_rebuilt (
    id              TEXT PRIMARY KEY,
    user_id         TEXT NOT NULL REFERENCES users(id),
    device_id       TEXT NOT NULL REFERENCES devices(id),
    sequence        INTEGER NOT NULL,
    action          TEXT NOT NULL
                    CHECK (action IN ('haptic_pattern','show_prompt','dismiss_prompt','stop_session','set_config')),
    parameters_json TEXT NOT NULL DEFAULT '{}',
    issued_at       TEXT NOT NULL,
    expires_at      TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending','acked','rejected','expired')),
    result_json     TEXT,
    acked_at        TEXT,
    UNIQUE (device_id, sequence)
);

INSERT INTO wearable_commands_rebuilt (
    id, user_id, device_id, sequence, action, parameters_json,
    issued_at, expires_at, status, result_json, acked_at
)
SELECT
    id, user_id, device_id, sequence, action, parameters_json,
    issued_at, expires_at, status, result_json, acked_at
FROM wearable_commands;

DROP TABLE wearable_commands;

ALTER TABLE wearable_commands_rebuilt RENAME TO wearable_commands;

CREATE INDEX IF NOT EXISTS idx_wearable_commands_device_seq
    ON wearable_commands(device_id, status, sequence);
