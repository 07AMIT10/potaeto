-- One job per idempotency key.
--
-- Pattern-job seeding and any other idempotent seed path race on restart or
-- multi-worker boot: a read-then-insert can let two processes both see "not
-- present" and both insert. The partial unique index is the final guard, so
-- the loser gets an IntegrityError instead of a duplicate job.

-- Keep the oldest row per key; clear the key on later duplicates rather than
-- deleting jobs (job_runs reference them and the history should survive).
UPDATE jobs
   SET idempotency_key = NULL
 WHERE idempotency_key IS NOT NULL
   AND rowid NOT IN (
       SELECT MIN(rowid)
         FROM jobs
        WHERE idempotency_key IS NOT NULL
        GROUP BY idempotency_key
   );

CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_idempotency_key
    ON jobs(idempotency_key)
 WHERE idempotency_key IS NOT NULL;
