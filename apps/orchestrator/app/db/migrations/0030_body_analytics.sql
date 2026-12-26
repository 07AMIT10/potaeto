-- 0030_body_analytics.sql
--
-- Body analytics v1 columns on wearable_daily_rollups (Task 6). Sleep
-- scalars are explicit queryable columns (attributed to the wake local
-- date, noon-to-noon); activity/resting/cardiac extras live in body_json.
-- Burst quality (quality_tier + rejection reasons) rides in the burst
-- rows' merge_json, so no burst-table churn is needed here and pre-0030
-- burst rows remain valid with default (pass) treatment in rollups.
--
-- SQLite has no ADD COLUMN IF NOT EXISTS, and the suite simulates an
-- older database by rolling schema_version back past 0027 and re-running
-- later migrations; plain ADD COLUMN statements would fail the second
-- time as duplicates. So rebuild the table (0027 pattern) copying the
-- 0029 columns. On a first upgrade every existing row keeps its values
-- and the new columns start NULL (resting_hr_n 0, body_json '{}'); on a
-- rollback-reapply the new-column values are dropped, which is safe
-- because daily body fields are recomputed from summaries/bursts.

CREATE TABLE wearable_daily_rollups_rebuilt (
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
    sleep_tst_min     REAL,
    sleep_spt_min     REAL,
    sleep_efficiency  REAL,
    waso_min          REAL,
    awakenings        INTEGER,
    sleep_onset_local TEXT,
    sleep_wake_local  TEXT,
    sleep_midpoint_local TEXT,
    sleep_validity    TEXT,
    activity_min      REAL,
    sedentary_min     REAL,
    light_min         REAL,
    resting_hr_bpm    REAL,
    resting_hr_n      INTEGER NOT NULL DEFAULT 0,
    quality_tier      TEXT,
    algorithm_version TEXT,
    body_json         TEXT NOT NULL DEFAULT '{}',
    pipeline_ver      TEXT NOT NULL,
    computed_at       TEXT NOT NULL,
    PRIMARY KEY (user_id, local_date, tz_name)
);

INSERT INTO wearable_daily_rollups_rebuilt (
    user_id, local_date, tz_name, device_ids_json, session_count,
    chunk_count, chunk_fingerprint, steps_delta, active_min, worn_min,
    hr_mean, hr_median, hw_hr_n, ppg_burst_n, ppg_valid_sec,
    hrv_rmssd_ms, hrv_sdnn_ms, ppg_sqi_mean, ppg_sqi_min,
    motion_rms_pooled, gps_distance_m, coverage_pct,
    pipeline_ver, computed_at
)
SELECT
    user_id, local_date, tz_name, device_ids_json, session_count,
    chunk_count, chunk_fingerprint, steps_delta, active_min, worn_min,
    hr_mean, hr_median, hw_hr_n, ppg_burst_n, ppg_valid_sec,
    hrv_rmssd_ms, hrv_sdnn_ms, ppg_sqi_mean, ppg_sqi_min,
    motion_rms_pooled, gps_distance_m, coverage_pct,
    pipeline_ver, computed_at
FROM wearable_daily_rollups;

DROP TABLE wearable_daily_rollups;
ALTER TABLE wearable_daily_rollups_rebuilt RENAME TO wearable_daily_rollups;

CREATE INDEX IF NOT EXISTS idx_wearable_daily_user_date
    ON wearable_daily_rollups(user_id, local_date DESC);
