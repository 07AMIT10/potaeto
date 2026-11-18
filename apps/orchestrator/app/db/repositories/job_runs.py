"""Run history for scheduled jobs (`job_runs`).

The scheduler inserts one row per completed run. Jobs are deleted before their
runs (the foreign key has no cascade), so this repository also owns that cleanup
and keeps the history endpoints free of referential surprises.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.db.repositories.base import (
    BaseRepo,
    dump_json,
    from_row,
    new_id,
    transaction,
)


@dataclass(frozen=True)
class JobRun:
    id: str
    job_id: str
    status: str
    started_at: str | None
    finished_at: str | None
    output: str | None
    error: str | None


def _encode_output(output: Any) -> str | None:
    """Store structured output as JSON without double-encoding plain text."""
    if output is None:
        return None
    return output if isinstance(output, str) else dump_json(output)


class JobRunRepo(BaseRepo):
    """Read and write a job's run history, newest first."""

    table = "job_runs"

    def _to_model(self, row) -> JobRun:
        return from_row(JobRun, row)

    def create(
        self,
        *,
        job_id: str,
        status: str,
        started_at: str | None,
        finished_at: str | None,
        output: Any,
        error: str | None,
    ) -> JobRun:
        identifier = new_id("jr")
        with transaction(self.conn):
            self.conn.execute(
                """
                INSERT INTO job_runs (
                    id, job_id, status, started_at, finished_at, output, error
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    identifier,
                    job_id,
                    status,
                    started_at,
                    finished_at,
                    _encode_output(output),
                    error,
                ),
            )
        row = self._one("SELECT * FROM job_runs WHERE id = ?", (identifier,))
        return self.require(
            None if row is None else self._to_model(row), "job run", identifier
        )

    def list_for_job(
        self, job_id: str, *, limit: int = 50, offset: int = 0
    ) -> list[JobRun]:
        """Return a job's runs newest-first; `finished_at` may be null mid-run."""
        rows = self._all(
            """
            SELECT * FROM job_runs
            WHERE job_id = ?
            ORDER BY finished_at DESC, id DESC
            LIMIT ? OFFSET ?
            """,
            (job_id, max(1, limit), max(0, offset)),
        )
        return [self._to_model(row) for row in rows]

    def latest_for_job(self, job_id: str) -> JobRun | None:
        row = self._one(
            """
            SELECT * FROM job_runs
            WHERE job_id = ?
            ORDER BY finished_at DESC, id DESC
            LIMIT 1
            """,
            (job_id,),
        )
        return None if row is None else self._to_model(row)

    def delete_for_job(self, job_id: str) -> None:
        """Delete every run for a job (call before deleting the job itself)."""
        with transaction(self.conn):
            self.conn.execute("DELETE FROM job_runs WHERE job_id = ?", (job_id,))
