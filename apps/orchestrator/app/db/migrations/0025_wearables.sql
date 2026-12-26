-- Wearable edge-node archive: sessions, chunk receipts, sensor inventories,
-- and strictly allow-listed downlink actuator commands.
-- Raw high-frequency samples live on disk as immutable compressed chunks;
-- SQLite holds metadata, idempotency keys, and command state.

CREATE TABLE IF NOT EXISTS wearable_sessions (
    id                   TEXT PRIMARY KEY,
    user_id              TEXT NOT NULL REFERENCES users(id),
    device_id            TEXT NOT NULL REFERENCES devices(id),
    device_pseudonym     TEXT NOT NULL DEFAULT '',
    schema_version       INTEGER NOT NULL DEFAULT 1,
    app_version          TEXT NOT NULL DEFAULT '',
    firmware_fingerprint TEXT NOT NULL DEFAULT '',
    os_sdk               INTEGER,
    profile              TEXT NOT NULL DEFAULT 'custom',
    status               TEXT NOT NULL DEFAULT 'recording'
                         CHECK (status IN ('recording','completed','abandoned')),
    started_at           TEXT NOT NULL,
    ended_at             TEXT,
    tz_offset_min        INTEGER NOT NULL DEFAULT 0,
    anchor_utc_ms        INTEGER NOT NULL,
    anchor_elapsed_ns    INTEGER NOT NULL,
    streams_json         TEXT NOT NULL DEFAULT '[]',
    manifest_json        TEXT NOT NULL DEFAULT '{}',
    observed_json        TEXT NOT NULL DEFAULT '{}',
    battery_start        INTEGER,
    battery_end          INTEGER,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS wearable_chunks (
    session_id         TEXT NOT NULL REFERENCES wearable_sessions(id) ON DELETE CASCADE,
    chunk_id           TEXT NOT NULL,
    user_id            TEXT NOT NULL REFERENCES users(id),
    stream             TEXT NOT NULL,
    sequence           INTEGER NOT NULL,
    sample_count       INTEGER NOT NULL,
    byte_size          INTEGER NOT NULL,
    uncompressed_bytes INTEGER NOT NULL,
    sha256             TEXT NOT NULL,
    first_elapsed_ns   INTEGER,
    last_elapsed_ns    INTEGER,
    first_utc_ms       INTEGER,
    last_utc_ms        INTEGER,
    rel_path           TEXT NOT NULL,
    received_at        TEXT NOT NULL,
    PRIMARY KEY (session_id, chunk_id),
    UNIQUE (session_id, stream, sequence)
);

CREATE TABLE IF NOT EXISTS wearable_inventories (
    device_id      TEXT PRIMARY KEY REFERENCES devices(id) ON DELETE CASCADE,
    user_id        TEXT NOT NULL REFERENCES users(id),
    inventory_json TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS wearable_commands (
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

CREATE INDEX IF NOT EXISTS idx_wearable_sessions_user_start
    ON wearable_sessions(user_id, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_wearable_sessions_device_start
    ON wearable_sessions(device_id, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_wearable_chunks_session_stream
    ON wearable_chunks(session_id, stream, sequence);
CREATE INDEX IF NOT EXISTS idx_wearable_commands_device_seq
    ON wearable_commands(device_id, status, sequence);
