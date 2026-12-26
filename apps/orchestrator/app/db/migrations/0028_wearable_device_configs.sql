-- 0028_wearable_device_configs.sql
--
-- Desired-state configuration for wearable devices: one versioned row per
-- device holding the operator-chosen overrides and the merged desired config,
-- plus an append-only history of every revision (full snapshots) so rollbacks
-- are new revisions rather than edits. The device acks each revision as
-- applied / pending_restart / rejected; earlier revisions stay visible in
-- history even after the desired config moves on.

CREATE TABLE IF NOT EXISTS wearable_device_configs (
    device_id           TEXT PRIMARY KEY REFERENCES devices(id) ON DELETE CASCADE,
    user_id             TEXT NOT NULL REFERENCES users(id),
    desired_revision    INTEGER NOT NULL DEFAULT 1,
    desired_schema      INTEGER NOT NULL DEFAULT 1,
    overrides_json      TEXT NOT NULL DEFAULT '{}',
    desired_config_json TEXT NOT NULL DEFAULT '{}',
    ack_status          TEXT NOT NULL DEFAULT 'pending'
                        CHECK (ack_status IN ('pending','applied','pending_restart','rejected')),
    applied_revision    INTEGER,
    applied_config_json TEXT,
    ack_detail_json     TEXT,
    min_app_version_code INTEGER NOT NULL DEFAULT 4,
    last_ack_at         TEXT,
    updated_at          TEXT NOT NULL,
    updated_by          TEXT
);

CREATE TABLE IF NOT EXISTS wearable_config_history (
    id                TEXT PRIMARY KEY,
    user_id           TEXT NOT NULL REFERENCES users(id),
    device_id         TEXT NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
    revision          INTEGER NOT NULL,
    config_json       TEXT NOT NULL DEFAULT '{}',
    changed_keys_json TEXT NOT NULL DEFAULT '[]',
    source            TEXT NOT NULL DEFAULT 'api'
                      CHECK (source IN ('seed','api','rollback','system')),
    note              TEXT,
    created_at        TEXT NOT NULL,
    UNIQUE (device_id, revision)
);

CREATE INDEX IF NOT EXISTS idx_wearable_device_configs_user
    ON wearable_device_configs(user_id);
CREATE INDEX IF NOT EXISTS idx_wearable_config_history_device_revision
    ON wearable_config_history(device_id, revision DESC);
