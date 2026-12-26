"""Daily journal reminder: Telegram workflow builder + scheduler seeding.

Mirrors the patterns/wearables seeding shape (idempotent by
``idempotency_key``, the partial unique index is the final guard, bad
definitions are logged and skipped so seeding never keeps the app from
serving). The job is seeded **disabled** at boot and only switched on
when the user saves reminder settings (``PUT /v1/journal/settings``),
which is the opt-in moment.

The workflow is a single ``notify`` step (``type="notify"``, Telegram
channel) whose text carries both tap targets (spec §10.11): the phone
deep link ``potaeto://journal/record`` (Android app record screen) and,
when a public origin is configured, ``<journal_public_url>/journal/record``
(laptop PWA). The copy constants here are mirrored word-for-word in
``src/lib/journal/reminders.ts`` — keep both sides identical.
"""

from __future__ import annotations

import inspect
import logging
import re
import sqlite3
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.db.repositories.base import transaction
from app.db.repositories.jobs import JobRepo
from app.modules.journal.repo import JournalRepo
from app.scheduler.runner import preview_next_runs

logger = logging.getLogger(__name__)

#: Stable key: a restart recognises its own job instead of duplicating it.
REMINDER_JOB_KEY = "journal.reminder.v1"
REMINDER_JOB_NAME = "Journal reminder"

#: Next-morning missed-day nudge job (spec §9): same seeding pattern and
#: the same settings gate as the daily reminder above.
MISSED_DAY_JOB_KEY = "journal.missed_day.v1"
MISSED_DAY_JOB_NAME = "Journal missed-day nudge"
MISSED_DAY_TOOL = "journal_missed_day"
MISSED_DAY_SCHEDULE = "0 8 * * *"

#: Transcription/summary pipeline drain job (spec §8.1): seeded ENABLED at
#: boot so server-verified entries actually get transcribed summarised.
PIPELINE_JOB_KEY = "journal.pipeline.v1"
PIPELINE_JOB_NAME = "Journal pipeline"
PIPELINE_SCHEDULE = "*/15 * * * *"

#: Phone tap target: deep-links into the Android app's record screen.
PHONE_DEEP_LINK = "potaeto://journal/record"
#: Laptop tap target path under the configured public origin.
LAPTOP_RECORD_PATH = "/journal/record"

#: Default reminder wall-clock time/tz until the user configures them.
DEFAULT_REMINDER_TIME = "21:30"
DEFAULT_TIMEZONE = "UTC"

#: One gentle next-morning nudge after a missed day, then silence; no
#: broken chain, no streak to rebuild (spec §9). Mirrored in reminders.ts.
MISSED_DAY_NUDGE_TEXT = (
    "Missed yesterday? No broken chain and no streak to rebuild — "
    "one gentle nudge here, then silence. Today's entry is enough."
)

_REMINDER_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def _coerce_settings(settings: Mapping[str, Any] | None) -> tuple[str, str]:
    """Return validated ``(reminder_time, timezone)`` from a settings mapping.

    Accepts the server snake_case view and the client camelCase shape.
    Raises ``ValueError`` for a malformed time or unknown IANA zone.
    """
    values: Mapping[str, Any] = settings or {}
    reminder_time = str(
        values.get("reminder_time") or values.get("reminderTime") or DEFAULT_REMINDER_TIME
    ).strip()
    if _REMINDER_TIME_RE.match(reminder_time) is None:
        raise ValueError(f"reminder_time must be HH:MM (24-hour), got {reminder_time!r}")
    timezone = str(
        values.get("timezone") or values.get("timeZone") or values.get("tz") or DEFAULT_TIMEZONE
    ).strip()
    try:
        ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"unknown timezone: {timezone!r}") from exc
    return reminder_time, timezone


def _laptop_link(public_url: str) -> str:
    base = (public_url or "").strip().rstrip("/")
    return f"{base}{LAPTOP_RECORD_PATH}" if base else ""


def build_reminder_text(public_url: str = "") -> str:
    """The daily Telegram text; wording mirrored in ``reminders.ts``."""
    lines = [
        "Time for today's journal.",
        f"On your phone: {PHONE_DEEP_LINK}",
    ]
    laptop = _laptop_link(public_url)
    if laptop:
        lines.append(f"On your laptop: {laptop}")
    lines.append(
        "A few minutes to talk about today — your entry stays on this device until it syncs."
    )
    return "\n".join(lines)


def build_daily_workflow(
    settings: Mapping[str, Any] | None, public_url: str = ""
) -> dict[str, Any]:
    """JSON workflow dict: one Telegram ``notify`` step with both links.

    The schedule itself (cron + timezone) lives on the job row, exactly
    like the seeded pattern/wearables jobs; :func:`reminder_cron` derives
    it and the scheduler's existing timezone handling computes next runs.
    """
    _coerce_settings(settings)  # validate time + tz before building anything
    return {
        "steps": [
            {
                "type": "notify",
                "channel": "telegram",
                "text": build_reminder_text(public_url),
            }
        ]
    }


def reminder_cron(settings: Mapping[str, Any] | None) -> str:
    """Daily cron expression (``minute hour * * *``) for the settings."""
    reminder_time, _ = _coerce_settings(settings)
    hour = int(reminder_time[0:2])
    minute = int(reminder_time[3:5])
    return f"{minute} {hour} * * *"


def _next_run(schedule: str, timezone: str) -> str:
    """First occurrence in the scheduler's stored UTC text form."""
    upcoming = preview_next_runs(schedule, timezone, count=1)[0]
    parsed = datetime.fromisoformat(upcoming)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")


def _find_job(jobs: JobRepo, key: str = REMINDER_JOB_KEY) -> Any | None:
    try:
        for job in jobs.list():
            if job.idempotency_key == key:
                return job
    except sqlite3.Error:
        logger.exception("journal reminders: cannot list jobs")
    return None


def seed_journal_reminder_job(
    db: sqlite3.Connection,
    settings: Mapping[str, Any] | None = None,
    public_url: str = "",
) -> list[str]:
    """Create the reminder job **disabled** if missing; return ids created.

    Boot-time seeding only: an existing job (enabled by a settings save,
    or edited by the operator) is left exactly as it is.
    """
    jobs = JobRepo(db)
    if _find_job(jobs) is not None:
        return []
    try:
        schedule = reminder_cron(settings)
        _, timezone = _coerce_settings(settings)
        seeded = jobs.create(
            REMINDER_JOB_NAME,
            schedule=schedule,
            timezone=timezone,
            workflow=build_daily_workflow(settings, public_url),
            enabled=False,
            next_run=None,
            misfire_policy="run_once",
            idempotency_key=REMINDER_JOB_KEY,
        )
    except sqlite3.IntegrityError:
        logger.info("journal reminders: job was seeded concurrently")
        return []
    except (ValueError, sqlite3.Error):
        logger.exception("journal reminders: could not seed disabled job")
        return []
    except Exception:
        logger.exception("journal reminders: unexpected error seeding job")
        return []
    return [seeded.id]


def sync_journal_reminder_job(
    db: sqlite3.Connection,
    settings: Mapping[str, Any] | None,
    public_url: str = "",
) -> list[str]:
    """Upsert the reminder job **enabled** from current settings.

    Called when the user saves reminder settings: schedule, timezone,
    workflow text, and next run all follow the saved values. Returns the
    created ids (empty when an existing job was updated in place).
    """
    jobs = JobRepo(db)
    try:
        schedule = reminder_cron(settings)
        _, timezone = _coerce_settings(settings)
        workflow = build_daily_workflow(settings, public_url)
        next_run = _next_run(schedule, timezone)
    except (ValueError, sqlite3.Error):
        logger.exception("journal reminders: invalid settings, job not synced")
        return []
    existing = _find_job(jobs)
    if existing is not None:
        try:
            jobs.update(
                existing.id,
                schedule=schedule,
                timezone=timezone,
                workflow_json=workflow,
                enabled=1,
                next_run=next_run,
                lease_owner=None,
                lease_until=None,
            )
        except (ValueError, sqlite3.Error):
            logger.exception("journal reminders: could not update job")
        return []
    try:
        seeded = jobs.create(
            REMINDER_JOB_NAME,
            schedule=schedule,
            timezone=timezone,
            workflow=workflow,
            enabled=True,
            next_run=next_run,
            misfire_policy="run_once",
            idempotency_key=REMINDER_JOB_KEY,
        )
    except sqlite3.IntegrityError:
        logger.info("journal reminders: job was created concurrently")
        return []
    except (ValueError, sqlite3.Error):
        logger.exception("journal reminders: could not create job")
        return []
    except Exception:
        logger.exception("journal reminders: unexpected error creating job")
        return []
    return [seeded.id]


# -- missed-day next-morning nudge -------------------------------------------
#
# One gentle nudge the morning after a missed day, then silence (spec §9).
# The seeded job is a single internal tool step (``journal_missed_day``,
# job-runner registry only — the wearables_rollup pattern): the tool
# performs the check and the send itself, because NotifyStep cannot
# branch on "was yesterday captured".
#
# Per-day idempotency reuses the exact mechanism the seed/sync code above
# uses for job identity: a ``jobs`` row claimed via
# ``JobRepo.create(idempotency_key="journal.missed_day.sent.<user>.<date>")``
# with the migration's partial unique index as the final guard. The slot
# is claimed before sending (re-runs and swallowed retries cannot
# double-send) and released if the send fails or reports unavailable, so
# a later run that day can still deliver exactly once.


def build_pipeline_workflow() -> dict[str, Any]:
    """JSON workflow dict: one ``journal_pipeline`` step."""
    return {"steps": [{"type": "journal_pipeline"}]}


def seed_journal_pipeline_job(
    db: sqlite3.Connection,
    settings: Mapping[str, Any] | str | None = None,
    public_url: str = "",
) -> list[str]:
    """Create the pipeline job **enabled** if missing (boot seeding).

    Mirrors :func:`seed_journal_reminder_job` idempotency (find-by-key,
    partial unique index as final guard) but enabled with a computed
    ``next_run``, because an enabled job without one never fires. A
    re-seed never modifies an existing job.
    """
    jobs = JobRepo(db)
    if _find_job(jobs, PIPELINE_JOB_KEY) is not None:
        return []
    try:
        if isinstance(settings, str):
            _, timezone = _coerce_settings({"timezone": settings})
        else:
            _, timezone = _coerce_settings(settings)
        next_run = _next_run(PIPELINE_SCHEDULE, timezone)
        seeded = jobs.create(
            PIPELINE_JOB_NAME,
            schedule=PIPELINE_SCHEDULE,
            timezone=timezone,
            workflow=build_pipeline_workflow(),
            enabled=True,
            next_run=next_run,
            misfire_policy="run_once",
            idempotency_key=PIPELINE_JOB_KEY,
        )
    except sqlite3.IntegrityError:
        logger.info("journal pipeline: job was seeded concurrently")
        return []
    except (ValueError, sqlite3.Error):
        logger.exception("journal pipeline: could not seed enabled job")
        return []
    except Exception:
        logger.exception("journal pipeline: unexpected error seeding job")
        return []
    return [seeded.id]


# Alias following the module's other seed names.
seed_pipeline_job = seed_journal_pipeline_job


def build_missed_day_workflow() -> dict[str, Any]:
    """JSON workflow dict: one internal ``journal_missed_day`` tool step."""
    return {"steps": [{"type": "tool", "tool": MISSED_DAY_TOOL, "arguments": {}}]}


def seed_journal_missed_day_job(
    db: sqlite3.Connection,
    settings: Mapping[str, Any] | None = None,
    public_url: str = "",
) -> list[str]:
    """Create the missed-day job **disabled** if missing (boot seeding)."""
    jobs = JobRepo(db)
    if _find_job(jobs, MISSED_DAY_JOB_KEY) is not None:
        return []
    try:
        _, timezone = _coerce_settings(settings)
        seeded = jobs.create(
            MISSED_DAY_JOB_NAME,
            schedule=MISSED_DAY_SCHEDULE,
            timezone=timezone,
            workflow=build_missed_day_workflow(),
            enabled=False,
            next_run=None,
            misfire_policy="run_once",
            idempotency_key=MISSED_DAY_JOB_KEY,
        )
    except sqlite3.IntegrityError:
        logger.info("journal missed-day: job was seeded concurrently")
        return []
    except (ValueError, sqlite3.Error):
        logger.exception("journal missed-day: could not seed disabled job")
        return []
    except Exception:
        logger.exception("journal missed-day: unexpected error seeding job")
        return []
    return [seeded.id]


def sync_journal_missed_day_job(
    db: sqlite3.Connection,
    settings: Mapping[str, Any] | None,
    public_url: str = "",
) -> list[str]:
    """Upsert the missed-day job **enabled** (settings-save opt-in)."""
    jobs = JobRepo(db)
    try:
        _, timezone = _coerce_settings(settings)
        next_run = _next_run(MISSED_DAY_SCHEDULE, timezone)
    except (ValueError, sqlite3.Error):
        logger.exception("journal missed-day: invalid settings, job not synced")
        return []
    existing = _find_job(jobs, MISSED_DAY_JOB_KEY)
    if existing is not None:
        try:
            jobs.update(
                existing.id,
                schedule=MISSED_DAY_SCHEDULE,
                timezone=timezone,
                workflow_json=build_missed_day_workflow(),
                enabled=1,
                next_run=next_run,
                lease_owner=None,
                lease_until=None,
            )
        except (ValueError, sqlite3.Error):
            logger.exception("journal missed-day: could not update job")
        return []
    try:
        seeded = jobs.create(
            MISSED_DAY_JOB_NAME,
            schedule=MISSED_DAY_SCHEDULE,
            timezone=timezone,
            workflow=build_missed_day_workflow(),
            enabled=True,
            next_run=next_run,
            misfire_policy="run_once",
            idempotency_key=MISSED_DAY_JOB_KEY,
        )
    except sqlite3.IntegrityError:
        logger.info("journal missed-day: job was created concurrently")
        return []
    except (ValueError, sqlite3.Error):
        logger.exception("journal missed-day: could not create job")
        return []
    except Exception:
        logger.exception("journal missed-day: unexpected error creating job")
        return []
    return [seeded.id]


def _candidate_user_ids(db: sqlite3.Connection) -> list[str]:
    """Users who can receive a nudge: anyone with settings or entries."""
    try:
        rows = db.execute(
            "SELECT DISTINCT user_id FROM journal_settings "
            "UNION SELECT DISTINCT user_id FROM journal_entries "
            "ORDER BY user_id"
        ).fetchall()
    except sqlite3.Error:
        logger.exception("journal missed-day: cannot list candidate users")
        return []
    return [str(row[0]) for row in rows]


def _user_timezone(repo: JournalRepo, user_id: str) -> tuple[str, ZoneInfo]:
    stored = repo.get_settings(user_id)
    candidate = ""
    if isinstance(stored, dict):
        candidate = str(stored.get("timezone") or "").strip()
    if not candidate:
        from app.config import get_settings

        candidate = str(get_settings().user_tz or "").strip()
    try:
        return candidate, ZoneInfo(candidate)
    except (ZoneInfoNotFoundError, ValueError):
        return DEFAULT_TIMEZONE, ZoneInfo(DEFAULT_TIMEZONE)


def _parse_captured(value: Any, zone: ZoneInfo) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if parsed.tzinfo is None:
        # Device wall-clock without an offset: read it in the stored tz.
        parsed = parsed.replace(tzinfo=zone)
    return parsed


def _entry_captured_on(
    repo: JournalRepo, user_id: str, zone: ZoneInfo, day: Any
) -> bool:
    """True when any non-deleted entry falls on `day` in the stored tz."""
    for entry in repo.list_entries(user_id, limit=500):
        captured = _parse_captured(entry.get("captured_at"), zone)
        if captured is not None and captured.astimezone(zone).date() == day:
            return True
    return False


def _claim_missed_day_slot(
    db: sqlite3.Connection, key: str, timezone_name: str, day_iso: str
) -> bool:
    """Claim today's nudge slot; False when already claimed/sent."""
    try:
        JobRepo(db).create(
            f"Journal missed-day nudge {day_iso}",
            schedule=None,
            timezone=timezone_name,
            workflow={},
            enabled=False,
            next_run=None,
            misfire_policy="run_once",
            idempotency_key=key,
        )
    except sqlite3.IntegrityError:
        return False
    return True


def _release_missed_day_slot(db: sqlite3.Connection, key: str) -> None:
    with transaction(db):
        db.execute("DELETE FROM jobs WHERE idempotency_key = ?", (key,))


async def run_journal_missed_day_check(
    db: sqlite3.Connection,
    *,
    now: datetime | None = None,
    send: Callable[[str], Awaitable[bool] | bool],
) -> dict[str, Any]:
    """Fire the missed-day nudge once per user per missed day.

    For each candidate user: yesterday is computed in their stored
    reminder timezone (never the UTC date); an entry captured that local
    day suppresses the nudge; otherwise the per-day idempotency slot is
    claimed, the compassionate copy is sent via `send`, and the slot is
    released again if the send fails or reports unavailable. `send`
    returning anything other than exactly ``False`` counts as delivered.
    """
    moment = now or datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    repo = JournalRepo(db)
    sent = 0
    results: list[dict[str, Any]] = []
    for user_id in _candidate_user_ids(db):
        tz_name, zone = _user_timezone(repo, user_id)
        yesterday = moment.astimezone(zone).date() - timedelta(days=1)
        day_iso = yesterday.isoformat()
        row: dict[str, Any] = {"user_id": user_id, "date": day_iso, "sent": False}
        if _entry_captured_on(repo, user_id, zone, yesterday):
            row["reason"] = "entry_yesterday"
            results.append(row)
            continue
        key = f"journal.missed_day.sent.{user_id}.{day_iso}"
        if not _claim_missed_day_slot(db, key, tz_name, day_iso):
            row["reason"] = "already_sent"
            results.append(row)
            continue
        try:
            outcome = send(MISSED_DAY_NUDGE_TEXT)
            if inspect.isawaitable(outcome):
                outcome = await outcome
        except BaseException:
            _release_missed_day_slot(db, key)
            raise
        if outcome is False:
            _release_missed_day_slot(db, key)
            row["reason"] = "send_unavailable"
            results.append(row)
            continue
        sent += 1
        row["sent"] = True
        row["reason"] = "sent"
        results.append(row)
    return {"ok": True, "sent": sent, "results": results}


__all__ = [
    "DEFAULT_REMINDER_TIME",
    "DEFAULT_TIMEZONE",
    "LAPTOP_RECORD_PATH",
    "MISSED_DAY_JOB_KEY",
    "MISSED_DAY_JOB_NAME",
    "MISSED_DAY_NUDGE_TEXT",
    "MISSED_DAY_SCHEDULE",
    "MISSED_DAY_TOOL",
    "PHONE_DEEP_LINK",
    "PIPELINE_JOB_KEY",
    "PIPELINE_JOB_NAME",
    "PIPELINE_SCHEDULE",
    "REMINDER_JOB_KEY",
    "REMINDER_JOB_NAME",
    "build_daily_workflow",
    "build_missed_day_workflow",
    "build_pipeline_workflow",
    "build_reminder_text",
    "reminder_cron",
    "run_journal_missed_day_check",
    "seed_journal_missed_day_job",
    "seed_journal_pipeline_job",
    "seed_journal_reminder_job",
    "seed_pipeline_job",
    "sync_journal_missed_day_job",
    "sync_journal_reminder_job",
]
