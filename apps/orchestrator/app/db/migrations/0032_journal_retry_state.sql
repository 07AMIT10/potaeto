-- 0032_journal_retry_state.sql
--
-- Retry bookkeeping for the journal transcript and summary stages.
-- A failure is retried by the 15-minute pipeline drain; after
-- JournalSettings.MAX_TRANSCRIPT_ATTEMPTS / MAX_SUMMARY_ATTEMPTS
-- consecutive failures the entry's visible status becomes 'failed' with
-- the error kept in journal_entries, and the sweep retries it again
-- after JournalSettings.FAILED_RETRY_SECONDS. Additive new table
-- (CREATE TABLE IF NOT EXISTS) keeps rollback-reapply safe, matching the
-- rest of the journal migrations.

CREATE TABLE IF NOT EXISTS journal_retry_state (
    entry_id        TEXT NOT NULL REFERENCES journal_entries(id) ON DELETE CASCADE,
    stage           TEXT NOT NULL CHECK (stage IN ('transcript', 'summary')),
    attempts        INTEGER NOT NULL DEFAULT 0,
    last_attempt_at TEXT,
    updated_at      TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (entry_id, stage)
);

CREATE INDEX IF NOT EXISTS idx_journal_retry_state_stage
    ON journal_retry_state(stage, last_attempt_at);
