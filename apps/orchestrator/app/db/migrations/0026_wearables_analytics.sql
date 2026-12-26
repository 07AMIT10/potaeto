-- Derived DSP analytics & bounded opt-in voice-note clips for wearables.

CREATE TABLE IF NOT EXISTS wearable_session_analytics (
    session_id      TEXT PRIMARY KEY REFERENCES wearable_sessions(id) ON DELETE CASCADE,
    user_id         TEXT NOT NULL REFERENCES users(id),
    computed_at     TEXT NOT NULL,
    hr_bpm_est      REAL,
    hrv_rmssd_ms    REAL,
    hrv_sdnn_ms     REAL,
    ibi_count       INTEGER NOT NULL DEFAULT 0,
    ppg_sqi         REAL,
    motion_rms      REAL,
    gps_distance_m  REAL,
    steps_delta     INTEGER,
    marker_count    INTEGER NOT NULL DEFAULT 0,
    summary_json    TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_wearable_analytics_user
    ON wearable_session_analytics(user_id, computed_at DESC);

CREATE TABLE IF NOT EXISTS wearable_audio_clips (
    id          TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL REFERENCES users(id),
    device_id   TEXT NOT NULL REFERENCES devices(id),
    session_id  TEXT REFERENCES wearable_sessions(id) ON DELETE SET NULL,
    duration_ms INTEGER NOT NULL,
    sample_rate INTEGER NOT NULL,
    byte_size   INTEGER NOT NULL,
    sha256      TEXT NOT NULL,
    rel_path    TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_wearable_audio_user
    ON wearable_audio_clips(user_id, created_at DESC);
