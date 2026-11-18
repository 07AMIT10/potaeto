"""`JobRunRepo`: persisted run history for scheduled jobs.

A run row is written when a job completes (success or error). The Crons tab
reads it back newest-first, so listing order and the `(job_id, finished_at)`
index are part of the contract. `job_runs.job_id` is a real foreign key, so
these tests seed the parent job first.
"""

from __future__ import annotations

from app.db.repositories.job_runs import JobRunRepo
from app.db.repositories.jobs import JobRepo


def _seed_job(db, job_id: str = "j1") -> None:
    JobRepo(db).create(f"job {job_id}", job_id=job_id)


def test_create_and_list_runs(db):
    _seed_job(db)
    repo = JobRunRepo(db)
    repo.create(
        job_id="j1",
        status="success",
        started_at="2026-01-01 00:00:00",
        finished_at="2026-01-01 00:00:01",
        output={"ok": True},
        error=None,
    )
    runs = repo.list_for_job("j1")
    assert len(runs) == 1
    assert runs[0].status == "success"


def test_delete_for_job_removes_all_runs(db):
    _seed_job(db)
    repo = JobRunRepo(db)
    repo.create(
        job_id="j1",
        status="error",
        started_at=None,
        finished_at=None,
        output=None,
        error="boom",
    )
    repo.delete_for_job("j1")
    assert repo.list_for_job("j1") == []


def test_output_is_stored_as_json_and_error_as_text(db):
    _seed_job(db)
    repo = JobRunRepo(db)
    created = repo.create(
        job_id="j1",
        status="error",
        started_at=None,
        finished_at="2026-01-01 00:00:01",
        output={"error": "boom", "steps": []},
        error="boom",
    )
    row = db.execute(
        "SELECT output, error FROM job_runs WHERE id = ?", (created.id,)
    ).fetchone()
    assert row["output"] == '{"error":"boom","steps":[]}'
    assert row["error"] == "boom"


def test_string_output_is_not_double_encoded(db):
    _seed_job(db)
    repo = JobRunRepo(db)
    created = repo.create(
        job_id="j1",
        status="success",
        started_at=None,
        finished_at=None,
        output="already text",
        error=None,
    )
    assert created.output == "already text"


def test_list_for_job_is_newest_first_and_paginates(db):
    _seed_job(db)
    _seed_job(db, "j2")
    repo = JobRunRepo(db)
    for index in range(3):
        repo.create(
            job_id="j1",
            status="success",
            started_at=None,
            finished_at=f"2026-01-0{index + 1} 00:00:00",
            output=index,
            error=None,
        )
    repo.create(
        job_id="j2",
        status="success",
        started_at=None,
        finished_at="2026-01-09 00:00:00",
        output="other job",
        error=None,
    )

    runs = repo.list_for_job("j1")
    assert [run.output for run in runs] == ["2", "1", "0"]

    page = repo.list_for_job("j1", limit=1, offset=1)
    assert [run.output for run in page] == ["1"]


def test_latest_for_job_returns_the_most_recent_run(db):
    _seed_job(db)
    repo = JobRunRepo(db)
    assert repo.latest_for_job("j1") is None

    repo.create(
        job_id="j1",
        status="success",
        started_at=None,
        finished_at="2026-01-01 00:00:00",
        output=None,
        error=None,
    )
    later = repo.create(
        job_id="j1",
        status="error",
        started_at=None,
        finished_at="2026-01-02 00:00:00",
        output=None,
        error="boom",
    )
    assert repo.latest_for_job("j1") == later
    assert repo.latest_for_job("missing") is None
