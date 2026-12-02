-- Insights awareness: recurring patterns and their detected episodes.
-- Additive only. Patterns and episodes live in the app DB; telemetry stays in
-- its own databases. All times are UTC epoch milliseconds unless noted.

CREATE TABLE IF NOT EXISTS patterns (
    id               TEXT PRIMARY KEY,
    name             TEXT,                    -- NULL until the user names it
    scope            TEXT NOT NULL,           -- 'room' | 'system'
    kind             TEXT NOT NULL,           -- light_step | sound_episode | ...
    status           TEXT NOT NULL DEFAULT 'candidate',
                                              -- candidate | named | ignored | paused | merged
    signature_json   TEXT NOT NULL,           -- see spec 9.6
    schedule_json    TEXT NOT NULL DEFAULT '{}',
    confidence       REAL NOT NULL DEFAULT 0.5,
    occurrence_count INTEGER NOT NULL DEFAULT 0,
    first_seen_ms    INTEGER NOT NULL,
    last_seen_ms     INTEGER NOT NULL,
    next_expected_ms INTEGER,
    created_by       TEXT NOT NULL DEFAULT 'system', -- system | user
    notes            TEXT NOT NULL DEFAULT '',
    dedupe_key       TEXT NOT NULL UNIQUE,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_patterns_status_scope
    ON patterns(status, scope);
CREATE INDEX IF NOT EXISTS idx_patterns_last_seen
    ON patterns(last_seen_ms DESC);

CREATE TABLE IF NOT EXISTS episodes (
    id            TEXT PRIMARY KEY,
    pattern_id    TEXT REFERENCES patterns(id) ON DELETE SET NULL,
    scope         TEXT NOT NULL,              -- room | system
    kind          TEXT NOT NULL,
    start_ms      INTEGER NOT NULL,
    end_ms        INTEGER NOT NULL,
    score         REAL NOT NULL DEFAULT 0.0,  -- 0..1 match/strength
    quality       REAL NOT NULL DEFAULT 1.0,  -- 0..1 coverage/trust
    signals_json  TEXT NOT NULL,              -- before/during/after per signal
    evidence_json TEXT NOT NULL,              -- baselines, deltas, coverage, gaps
    status        TEXT NOT NULL DEFAULT 'detected',
                                              -- detected | confirmed | rejected
    notified_at   TEXT,                       -- UTC ISO-8601; NULL until sent
    dedupe_key    TEXT NOT NULL UNIQUE,
    created_at    TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_episodes_time
    ON episodes(start_ms DESC);
CREATE INDEX IF NOT EXISTS idx_episodes_pattern_time
    ON episodes(pattern_id, start_ms DESC);
CREATE INDEX IF NOT EXISTS idx_episodes_notified
    ON episodes(notified_at);
