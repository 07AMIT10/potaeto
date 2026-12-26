"""Journal module runtime: scheduled reminder/pipeline job seeding."""

from __future__ import annotations

import logging

from fastapi import FastAPI

from app.modules.journal.reminders import (
    seed_journal_missed_day_job,
    seed_journal_pipeline_job,
    seed_journal_reminder_job,
)

logger = logging.getLogger(__name__)


def startup(app: FastAPI) -> None:
    """Seed reminder, missed-day, and pipeline jobs when cron is enabled.

    Reminder jobs are seeded disabled at boot (no ping until the user saves
    reminder settings, which enables them via ``PUT /v1/journal/settings``).
    The pipeline job is seeded enabled every quarter hour. Seeding never
    modifies an existing job, so saved/edited jobs survive restarts untouched.
    """
    settings = app.state.settings
    if not settings.scheduler_enabled:
        return
    try:
        created = seed_journal_reminder_job(
            app.state.db,
            {"reminder_time": "21:30", "timezone": settings.user_tz},
            settings.journal_public_url,
        )
        if created:
            logger.info(
                "journal reminders: seeded %s scheduled job(s) (disabled)",
                len(created),
            )
        created_m = seed_journal_missed_day_job(
            app.state.db,
            {"reminder_time": "21:30", "timezone": settings.user_tz},
            settings.journal_public_url,
        )
        if created_m:
            logger.info(
                "journal missed-day: seeded %s scheduled job(s) (disabled)",
                len(created_m),
            )
    except Exception:
        logger.exception("journal reminders: scheduled job seeding failed")
    try:
        created_p = seed_journal_pipeline_job(
            app.state.db,
            {"reminder_time": "21:30", "timezone": settings.user_tz},
            settings.journal_public_url,
        )
        if created_p:
            logger.info(
                "journal pipeline: seeded %s scheduled job(s) (enabled)",
                len(created_p),
            )
    except Exception:
        logger.exception("journal pipeline: scheduled job seeding failed")
