CREATE INDEX IF NOT EXISTS idx_job_runs_job_finished
  ON job_runs(job_id, finished_at DESC);
