"""Seed and switch off the two scheduled Insights jobs.

Seeding is idempotent by ``idempotency_key``: the migration's partial unique
index on ``jobs.idempotency_key`` is the final guard, so two boots racing on an
empty jobs table produce one row each rather than duplicates. Existing enabled
jobs are left untouched, including operator edits to schedule or workflow; a
disabled owned job is revived on the next seed so the feature switch is
reversible. A bad schedule/timezone or a locked database is logged and skipped
-- job seeding must never keep the app from serving.

When awareness is switched off the two seeded jobs must stop too: they would
otherwise keep firing every five minutes against a registry that no longer
offers ``patterns_detect``/``patterns_daily``. :func:`disable_pattern_jobs`
only toggles the jobs it owns, clears their pending run, and never touches
``job_runs`` history.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import UTC, datetime

from app.db.repositories.jobs import Job, JobRepo
from app.scheduler.runner import preview_next_runs

logger = logging.getLogger(__name__)

#: Stable keys mean a restart recognises its own jobs instead of duplicating.
DETECT_JOB_KEY = "patterns.detect.v1"
DAILY_JOB_KEY = "patterns.daily.v1"

#: ``(key, name, schedule, tool)`` in creation order.
PATTERN_JOBS: tuple[tuple[str, str, str, str], ...] = (
    (DETECT_JOB_KEY, "Patterns detect", "*/5 * * * *", "patterns_detect"),
    (DAILY_JOB_KEY, "Patterns daily", "15 0 * * *", "patterns_daily"),
)

#: Keys this module owns; the kill switch must never touch a user job.
_PATTERN_JOB_KEYS = frozenset(key for key, _, _, _ in PATTERN_JOBS)


def _next_run(schedule: str, timezone: str) -> str:
    """First occurrence in the scheduler's stored UTC text form."""
    upcoming = preview_next_runs(schedule, timezone, count=1)[0]
    parsed = datetime.fromisoformat(upcoming)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")


def ensure_pattern_jobs(
    db: sqlite3.Connection, *, timezone: str = "UTC"
) -> list[str]:
    """Create the missing detect/daily jobs; return the ids it created.

    Existing jobs are matched by ``idempotency_key``. An enabled job is left
    exactly as it is (including any user edits to schedule or workflow); a
    disabled one is switched back on and rescheduled from now, which makes the
    seed the re-enable path for the awareness kill switch. Each job is seeded
    in its own try block so one bad definition cannot suppress the other.
    """
    jobs = JobRepo(db)
    try:
        existing = {
            job.idempotency_key: job
            for job in jobs.list()
            if job.idempotency_key
        }
    except sqlite3.Error:
        logger.exception("patterns: cannot list jobs for seeding")
        return []

    created: list[str] = []
    for key, name, schedule, tool in PATTERN_JOBS:
        job = existing.get(key)
        if job is not None:
            if job.enabled:
                continue
            # The kill switch disabled this owned job. Recompute from now
            # rather than reusing a stale occurrence that may already be past.
            try:
                jobs.update(
                    job.id,
                    enabled=1,
                    next_run=_next_run(
                        job.schedule or schedule, job.timezone or timezone
                    ),
                    lease_owner=None,
                    lease_until=None,
                )
            except (ValueError, sqlite3.Error):
                logger.exception("patterns: could not re-enable job %s", name)
            continue
        try:
            seeded: Job = jobs.create(
                name,
                schedule=schedule,
                timezone=timezone,
                workflow={
                    "steps": [
                        {"type": "tool", "tool": tool, "arguments": {}}
                    ]
                },
                enabled=True,
                next_run=_next_run(schedule, timezone),
                misfire_policy="run_once",
                idempotency_key=key,
            )
        except sqlite3.IntegrityError:
            # Another boot won the race; the unique idempotency key is the
            # guard and its job is already visible to this process.
            logger.info("patterns: job %s was seeded concurrently", name)
            continue
        except (ValueError, sqlite3.Error):
            logger.exception("patterns: could not seed job %s", name)
            continue
        except Exception:
            logger.exception("patterns: unexpected error seeding job %s", name)
            continue
        existing[key] = seeded
        created.append(seeded.id)
    return created


def disable_pattern_jobs(db: sqlite3.Connection) -> list[str]:
    """Disable the seeded detect/daily jobs; return the ids that changed.

    Only the two known ``idempotency_key`` values are touched, so jobs the
    operator created themselves keep running. A disabled job stores no
    ``next_run`` and loses any live lease: the scheduler's ``enabled = 1``
    predicates then leave it alone, and an in-flight run cannot complete
    against a job that was switched off underneath it. ``job_runs`` is
    deliberately left intact, so the kill switch preserves history.

    Jobs that are already disabled are skipped, making a second call a no-op.
    Database errors are logged rather than raised: a kill switch must never
    keep the app from serving.
    """
    jobs = JobRepo(db)
    try:
        existing = {
            job.idempotency_key: job
            for job in jobs.list()
            if job.idempotency_key in _PATTERN_JOB_KEYS
        }
    except sqlite3.Error:
        logger.exception("patterns: cannot list jobs for disabling")
        return []

    disabled: list[str] = []
    for key, name, _, _ in PATTERN_JOBS:
        job = existing.get(key)
        if job is None or not job.enabled:
            continue
        try:
            jobs.update(
                job.id,
                enabled=0,
                next_run=None,
                lease_owner=None,
                lease_until=None,
            )
        except (ValueError, sqlite3.Error):
            logger.exception("patterns: could not disable job %s", name)
            continue
        disabled.append(job.id)
    return disabled


__all__ = [
    "DAILY_JOB_KEY",
    "DETECT_JOB_KEY",
    "PATTERN_JOBS",
    "disable_pattern_jobs",
    "ensure_pattern_jobs",
]
