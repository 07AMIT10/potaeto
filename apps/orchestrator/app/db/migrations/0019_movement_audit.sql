-- 0019_movement_audit.sql — index the delete-replay probe.
--
-- The movement DELETE route answers a replay (or a foreign id) by probing
-- audit_events with `WHERE kind = ? AND actor = ? AND subject = ?`; previously
-- only `idx_audit_events_ts` existed, so every miss walked the whole unbounded
-- audit table. The composite index turns the probe into one seek.

CREATE INDEX IF NOT EXISTS idx_audit_events_kind_actor_subject
    ON audit_events(kind, actor, subject);
