-- 0029_wearable_rollups.sql
--
-- Burst and daily rollups for wearable DSP (Task 5). Burst rows carry
-- mergeable IBI sums (merge_json: sum_ibi, sum_succ_diff2, succ_n, sum_ibi2)
-- so daily HRV is pooled exactly instead of averaging per-burst RMSSDs.
-- Daily rows are calendar local dates in the session's tz offset (derived
-- tz_name such as 'UTC+05:30'); noon-to-noon sleep assignment is Task 6.
-- DB-side pending marker for single-flight async analysis. A separate
-- table (not ALTER ... ADD COLUMN) keeps this migration safely re-runnable
-- like every CREATE TABLE IF NOT EXISTS migration before it: test suites
-- roll schema_version back and re-apply migrations from scratch.

CREATE TABLE IF NOT EXISTS wearable_analysis_pending (
    session_id TEXT PRIMARY KEY REFERENCES wearable_sessions(id) ON DELETE CASCADE,
    user_id    TEXT NOT NULL REFERENCES users(id),
    pending_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS wearable_burst_rollups (
    session_id     TEXT NOT NULL REFERENCES wearable_sessions(id) ON DELETE CASCADE,
    user_id        TEXT NOT NULL REFERENCES users(id),
    device_id      TEXT NOT NULL REFERENCES devices(id),
    start_utc_ms   INTEGER NOT NULL,
    end_utc_ms     INTEGER NOT NULL,
    hr_bpm         REAL,
    hrv_rmssd_ms   REAL,
    hrv_sdnn_ms    REAL,
    ibi_count      INTEGER NOT NULL DEFAULT 0,
    ibi_count_raw  INTEGER NOT NULL DEFAULT 0,
    ppg_sqi        REAL,
    fs_hz          REAL,
    n_samples      INTEGER NOT NULL DEFAULT 0,
    source         TEXT NOT NULL DEFAULT 'ppg'
                   CHECK (source IN ('ppg','hw_hr')),
    merge_json     TEXT NOT NULL DEFAULT '{}',
    pipeline_ver   TEXT NOT NULL,
    computed_at    TEXT NOT NULL,
    PRIMARY KEY (session_id, start_utc_ms)
);

CREATE INDEX IF NOT EXISTS idx_wearable_burst_user_start
    ON wearable_burst_rollups(user_id, start_utc_ms DESC);

CREATE TABLE IF NOT EXISTS wearable_daily_rollups (
    user_id           TEXT NOT NULL REFERENCES users(id),
    local_date        TEXT NOT NULL,
    tz_name           TEXT NOT NULL,
    device_ids_json   TEXT NOT NULL DEFAULT '[]',
    session_count     INTEGER NOT NULL DEFAULT 0,
    chunk_count       INTEGER NOT NULL DEFAULT 0,
    chunk_fingerprint TEXT,
    steps_delta       INTEGER,
    active_min        REAL,
    worn_min          REAL,
    hr_mean           REAL,
    hr_median         REAL,
    hw_hr_n           INTEGER NOT NULL DEFAULT 0,
    ppg_burst_n       INTEGER NOT NULL DEFAULT 0,
    ppg_valid_sec     REAL,
    hrv_rmssd_ms      REAL,
    hrv_sdnn_ms       REAL,
    ppg_sqi_mean      REAL,
    ppg_sqi_min       REAL,
    motion_rms_pooled REAL,
    gps_distance_m    REAL,
    coverage_pct      REAL,
    pipeline_ver      TEXT NOT NULL,
    computed_at       TEXT NOT NULL,
    PRIMARY KEY (user_id, local_date, tz_name)
);

CREATE INDEX IF NOT EXISTS idx_wearable_daily_user_date
    ON wearable_daily_rollups(user_id, local_date DESC);
