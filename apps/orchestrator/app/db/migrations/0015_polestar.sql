-- 0015_polestar.sql
-- Polestar: the user's life-goals layer.
--
-- Goals carry a why, a horizon, a target date, and a ladder of weighted
-- milestones. Progress is a ledger of progress events plus weighted milestone
-- completion; ``delta``/``metric`` describe the Journey but never feed the
-- percentage. Additive only: no existing table is altered.

CREATE TABLE IF NOT EXISTS goals (
    id             TEXT PRIMARY KEY,
    user_id        TEXT NOT NULL REFERENCES users(id),
    title          TEXT NOT NULL,
    why            TEXT NOT NULL DEFAULT '',
    horizon        TEXT NOT NULL DEFAULT '1y'
                   CHECK (horizon IN ('life','10y','5y','3y','1y','quarter','custom')),
    status         TEXT NOT NULL DEFAULT 'active'
                   CHECK (status IN ('active','paused','achieved','abandoned')),
    start_date     TEXT,
    target_date    TEXT,
    achieved_at    TEXT,
    parent_id      TEXT REFERENCES goals(id) ON DELETE SET NULL,
    color          TEXT,
    icon           TEXT,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    deleted_at     TEXT
);

CREATE INDEX IF NOT EXISTS idx_goals_user_status
    ON goals(user_id, deleted_at, status, target_date);
CREATE INDEX IF NOT EXISTS idx_goals_user_parent
    ON goals(user_id, parent_id);

CREATE TABLE IF NOT EXISTS milestones (
    id             TEXT PRIMARY KEY,
    goal_id        TEXT NOT NULL REFERENCES goals(id) ON DELETE CASCADE,
    user_id        TEXT NOT NULL REFERENCES users(id),
    title          TEXT NOT NULL,
    due_date       TEXT,
    status         TEXT NOT NULL DEFAULT 'pending'
                   CHECK (status IN ('pending','done','missed','cancelled')),
    weight         REAL NOT NULL DEFAULT 1.0,
    completed_at   TEXT,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    deleted_at     TEXT
);

CREATE INDEX IF NOT EXISTS idx_milestones_goal
    ON milestones(goal_id, deleted_at, status, due_date);
CREATE INDEX IF NOT EXISTS idx_milestones_user
    ON milestones(user_id, deleted_at, due_date);

CREATE TABLE IF NOT EXISTS progress_events (
    id             TEXT PRIMARY KEY,
    goal_id        TEXT NOT NULL REFERENCES goals(id) ON DELETE CASCADE,
    user_id        TEXT NOT NULL REFERENCES users(id),
    milestone_id   TEXT REFERENCES milestones(id) ON DELETE SET NULL,
    occurred_on    TEXT NOT NULL,
    delta          REAL NOT NULL DEFAULT 1.0,
    metric         TEXT,
    note           TEXT NOT NULL DEFAULT '',
    note_id        TEXT,
    source         TEXT NOT NULL DEFAULT 'manual'
                   CHECK (source IN ('voice','chat','manual','derived')),
    created_at     TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_progress_goal
    ON progress_events(goal_id, occurred_on DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_progress_user
    ON progress_events(user_id, occurred_on DESC, id DESC);
