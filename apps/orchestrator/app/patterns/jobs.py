"""Seed the two scheduled Insights jobs.

Seeding is idempotent by ``idempotency_key``: the migration's partial unique
index on ``jobs.idempotency_key`` is the final guard, so two boots racing on an
empty jobs table produce one row each rather than duplicates. Existing jobs are
left untouched, including operator edits to schedule or workflow. A bad
schedule/timezone or a locked database is logged and skipped -- job seeding
must never keep the app from serving.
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
    """Create the detect/daily jobs that are missing; return their ids.

    Existing jobs are matched by ``idempotency_key`` and left exactly as they
    are (including any user edits to schedule or workflow). Each job is seeded
    in its own try block so one bad definition cannot suppress the other.
    """
    jobs = JobRepo(db)
    try:
        existing = {
            job.idempotency_key
            for job in jobs.list()
            if job.idempotency_key
        }
    except sqlite3.Error:
        logger.exception("patterns: cannot list jobs for seeding")
        return []

    created: list[str] = []
    for key, name, schedule, tool in PATTERN_JOBS:
        if key in existing:
            continue
        try:
            job: Job = jobs.create(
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
            existing.add(key)
            continue
        except (ValueError, sqlite3.Error):
            logger.exception("patterns: could not seed job %s", name)
            continue
        except Exception:
            logger.exception("patterns: unexpected error seeding job %s", name)
            continue
        existing.add(key)
        created.append(job.id)
    return created


__all__ = [
    "DAILY_JOB_KEY",
    "DETECT_JOB_KEY",
    "PATTERN_JOBS",
    "ensure_pattern_jobs",
]
