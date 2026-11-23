-- Movement archive: sessions, raw samples, events, derived laps, and places.
-- Additive only. SI units internally; lat/lon stored as degrees * 1e7.

CREATE TABLE IF NOT EXISTS movement_sessions (
    id             TEXT PRIMARY KEY,
    user_id        TEXT NOT NULL REFERENCES users(id),
    kind           TEXT NOT NULL DEFAULT 'walk'
                   CHECK (kind IN ('walk','run','other')),
    source         TEXT NOT NULL DEFAULT 'auto'
                   CHECK (source IN ('auto','tap','manual','import')),
    status         TEXT NOT NULL DEFAULT 'pending'
                   CHECK (status IN ('pending','recorded','candidate','dismissed')),
    started_at     TEXT NOT NULL,           -- UTC ISO-8601
    ended_at       TEXT NOT NULL,
    tz_offset_min  INTEGER NOT NULL DEFAULT 0,
    duration_s     INTEGER NOT NULL,        -- elapsed
    moving_s       INTEGER NOT NULL,
    distance_m     REAL NOT NULL,
    ascent_m       REAL NOT NULL DEFAULT 0,
    descent_m      REAL NOT NULL DEFAULT 0,
    avg_speed_mps  REAL,
    avg_pace_s_km  REAL,
    steps          INTEGER,
    cadence_spm    REAL,
    avg_hr         INTEGER,                 -- reserved; NULL in v1
    max_hr         INTEGER,                 -- reserved; NULL in v1
    point_count    INTEGER NOT NULL DEFAULT 0,
    confidence     REAL,
    place_id       TEXT REFERENCES movement_places(id) ON DELETE SET NULL,
    route_label    TEXT NOT NULL DEFAULT '',
    note           TEXT NOT NULL DEFAULT '',
    pipeline_ver   TEXT NOT NULL DEFAULT '1',
    raw_sha256     TEXT,                    -- imports only
    raw_format     TEXT,                    -- gpx|tcx
    device_id      TEXT,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS movement_samples (
    session_id  TEXT NOT NULL REFERENCES movement_sessions(id) ON DELETE CASCADE,
    seq         INTEGER NOT NULL,
    t_ms        INTEGER NOT NULL,           -- UTC epoch ms
    elapsed_ns  INTEGER,                    -- device monotonic
    lat_e7      INTEGER NOT NULL,
    lon_e7      INTEGER NOT NULL,
    ele_m       REAL,
    accuracy_m  REAL,
    speed_mps   REAL,
    hr          INTEGER,
    cadence_spm REAL,
    PRIMARY KEY (session_id, seq)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS movement_events (
    session_id   TEXT NOT NULL REFERENCES movement_sessions(id) ON DELETE CASCADE,
    seq          INTEGER NOT NULL,
    t_ms         INTEGER NOT NULL,
    kind         TEXT NOT NULL
                 CHECK (kind IN ('start','pause','resume','stop','gps_gap','auto_start','auto_end')),
    payload_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (session_id, seq)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS movement_laps (
    session_id  TEXT NOT NULL REFERENCES movement_sessions(id) ON DELETE CASCADE,
    idx         INTEGER NOT NULL,
    start_ms    INTEGER NOT NULL,
    end_ms      INTEGER NOT NULL,
    distance_m  REAL NOT NULL,
    duration_s  INTEGER NOT NULL,
    avg_hr      INTEGER,
    ascent_m    REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (session_id, idx)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS movement_places (
    id          TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL REFERENCES users(id),
    name        TEXT NOT NULL,
    lat_e7      INTEGER NOT NULL,
    lon_e7      INTEGER NOT NULL,
    radius_m    INTEGER NOT NULL DEFAULT 150,
    kind        TEXT NOT NULL DEFAULT 'place'
                CHECK (kind IN ('place','home','park','trail','other')),
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_movement_sessions_user_start
    ON movement_sessions(user_id, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_movement_sessions_user_status
    ON movement_sessions(user_id, status, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_movement_sessions_user_kind
    ON movement_sessions(user_id, kind, started_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_movement_sessions_raw
    ON movement_sessions(user_id, raw_sha256) WHERE raw_sha256 IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_movement_places_user
    ON movement_places(user_id, name);
