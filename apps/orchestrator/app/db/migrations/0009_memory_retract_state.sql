-- 0009_memory_retract_state.sql
-- Preserve pre-retract lifecycle state so a retraction can be reversed without
-- resurrecting an expired or superseded memory.

ALTER TABLE memories ADD COLUMN status_before_retract TEXT;
ALTER TABLE memories ADD COLUMN valid_to_before_retract TEXT;
ALTER TABLE memories ADD COLUMN retracted_at TEXT;

CREATE INDEX IF NOT EXISTS idx_memories_status ON memories(status);
