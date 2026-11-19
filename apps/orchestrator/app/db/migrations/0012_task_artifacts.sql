-- 0012_task_artifacts.sql
-- Real background agent tasks: goal/profile/result columns and text artifacts.

ALTER TABLE task_runs ADD COLUMN goal TEXT;
ALTER TABLE task_runs ADD COLUMN profile TEXT;
ALTER TABLE task_runs ADD COLUMN autonomy TEXT NOT NULL DEFAULT 'read_only';
ALTER TABLE task_runs ADD COLUMN result TEXT;
ALTER TABLE task_runs ADD COLUMN usage_json TEXT NOT NULL DEFAULT '{}';

CREATE TABLE IF NOT EXISTS task_artifacts (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES task_runs(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    mime_type TEXT NOT NULL DEFAULT 'text/markdown',
    size_bytes INTEGER NOT NULL DEFAULT 0,
    content TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_task_artifacts_task ON task_artifacts(task_id);
