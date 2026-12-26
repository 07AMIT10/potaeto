"""Kill-switch behaviour for the seeded Insights jobs.

Seeding is covered alongside the context tests; these pin the switch-off path.
When awareness is disabled the pattern tools disappear from the registry, so the
two seeded jobs must stop as well -- otherwise they fail every five minutes with
"tool not found". Their run history is preserved, and re-enabling a job computes
a fresh occurrence from now instead of firing the stale one.
"""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi.testclient import TestClient

from app.config import Settings
from app.db.connection import connect_db, run_migrations
from app.db.repositories.job_runs import JobRunRepo
from app.db.repositories.jobs import JobRepo
from app.main import create_app
from app.modules.patterns.jobs import disable_pattern_jobs, ensure_pattern_jobs


def _as_utc(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def test_disable_pattern_jobs_is_idempotent_and_keeps_history(db):
    created = ensure_pattern_jobs(db, timezone="UTC")
    assert len(created) == 2

    jobs = JobRepo(db).list()
    detect = next(
        job for job in jobs if job.idempotency_key == "patterns.detect.v1"
    )
    JobRunRepo(db).create(
        job_id=detect.id,
        status="success",
        started_at="2026-12-01 00:00:00",
        finished_at="2026-12-01 00:00:01",
        output={"ok": True},
        error=None,
    )

    disabled = disable_pattern_jobs(db)
    assert set(disabled) == {job.id for job in jobs}

    after = JobRepo(db).list()
    assert len(after) == 2
    for job in after:
        assert job.enabled == 0
        assert job.next_run is None
        assert job.lease_owner is None
        assert job.lease_until is None
    # The kill switch stops execution; it never removes the audit trail.
    assert len(JobRunRepo(db).list_for_job(detect.id)) == 1

    # Nothing left to disable, and the rows are byte-for-byte unchanged.
    snapshot = [(job.id, job.enabled, job.next_run) for job in after]
    assert disable_pattern_jobs(db) == []
    assert [(job.id, job.enabled, job.next_run) for job in JobRepo(db).list()] == (
        snapshot
    )


def test_reenable_after_disable_reschedules_from_now(db):
    ensure_pattern_jobs(db, timezone="UTC")
    disable_pattern_jobs(db)
    now = datetime.now(UTC)

    # Turning awareness back on re-runs the seed, which revives its own jobs
    # without creating duplicates.
    assert ensure_pattern_jobs(db, timezone="UTC") == []

    jobs = JobRepo(db).list()
    assert len(jobs) == 2
    for job in jobs:
        assert job.enabled == 1
        assert job.next_run is not None
        # The new occurrence is computed from "now", not from the cleared or
        # stale schedule that a disabled job could otherwise fire on enable.
        assert _as_utc(job.next_run) > now


def test_startup_disables_pattern_jobs_when_awareness_is_off(tmp_path):
    db_path = tmp_path / "potaeto.db"
    conn = connect_db(db_path)
    run_migrations(conn)
    ensure_pattern_jobs(conn, timezone="UTC")
    conn.close()

    app = create_app(
        Settings(
            db_path=db_path,
            telemetry_db_path=tmp_path / "telemetry.db",
            host_db_path=tmp_path / "host.db",
            awareness_enabled=False,
            scheduler_enabled=False,
            cookie_secure=False,
        )
    )
    with TestClient(app):
        pass

    conn = connect_db(db_path)
    try:
        jobs = JobRepo(conn).list()
        assert len(jobs) == 2
        assert all(job.enabled == 0 for job in jobs)
        assert all(job.next_run is None for job in jobs)
    finally:
        conn.close()
