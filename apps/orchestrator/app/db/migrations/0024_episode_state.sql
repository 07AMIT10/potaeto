-- Episode completion state.
--
-- Detection now reports whether a run actually returned toward its baseline
-- (`ended`) or was closed by the duration cap (`truncated`). Persisting both
-- lets the service keep an open run in one row without matching it, notifying
-- it, or counting it as an occurrence. Existing rows predate the flag and are
-- treated as completed history.

ALTER TABLE episodes ADD COLUMN ended INTEGER NOT NULL DEFAULT 1;
ALTER TABLE episodes ADD COLUMN truncated INTEGER NOT NULL DEFAULT 0;
