"""Seed and switch off the nightly wearables daily-rollup job.

Mirror of ``app.modules.patterns.jobs``: seeding is idempotent by
``idempotency_key`` (the partial unique index is the final guard), existing
enabled jobs (including operator edits) are left untouched, a disabled owned
job is revived on the next seed, and failures are logged — never raised —
so job seeding cannot keep the app from serving.

The seeded workflow is a single internal ``wearables_rollup`` tool step
(registered only in the job-runner registry, never interactive): the
read-only ``wearables_daily`` agent tool is interactive-only like movement,
so it does not exist in background registries. The step calls
:func:`run_wearables_daily_rollups` — the tested recompute entry point
(CLI/backfill use the same code path): it recomputes dirty days and,
when ``wearables_daily_enabled`` is on, upserts one episodic memory per day.
The job stays opt-in (default off): seeding is flag-gated in ``main`` and
the kill switch disables it when the flag turns off.

Exports for tests/callers: :func:`daily_memory_text` and
:func:`upsert_daily_memory` (the idempotent memory helper).

Retention pruning of raw chunks is deliberately NOT here (Phase 2 sweeper).
TODO(Task 5 follow-up / Phase 2): prune chunk files + receipts older than
the retention window once daily rollups are proven durable.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import UTC, datetime
from typing import Any

from app.config import Settings, get_settings
from app.db.repositories.base import fetch_all, fetch_one
from app.db.repositories.jobs import Job, JobRepo
from app.modules.wearables.repo import _daily_row_to_dict
from app.modules.memory import MemoryService
from app.scheduler.runner import preview_next_runs
from app.modules.wearables.rollups import recompute_dirty_days

logger = logging.getLogger(__name__)

#: Stable key: a restart recognises its own job instead of duplicating it.
DAILY_JOB_KEY = "wearables.daily.v1"
DAILY_JOB_NAME = "Wearables daily rollups"
DAILY_SCHEDULE = "20 0 * * *"
DAILY_TOOL = "wearables_rollup"

_WEARABLES_JOB_KEYS = frozenset({DAILY_JOB_KEY})


def _next_run(schedule: str, timezone: str) -> str:
    upcoming = preview_next_runs(schedule, timezone, count=1)[0]
    parsed = datetime.fromisoformat(upcoming)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")


def _daily_source_ref(row: dict[str, Any]) -> str:
    """Stable idempotent identity for one daily row: user + date + tz."""
    return f"{row.get('user_id')}:{row.get('local_date')}:{row.get('tz_name')}"


def _fmt_sleep(tst_min: Any) -> str | None:
    if not isinstance(tst_min, (int, float)):
        return None
    total = round(float(tst_min))
    return f"{total // 60}h{total % 60:02d}m"


def daily_memory_text(row: dict[str, Any]) -> str:
    """Compact factual one-line summary of a daily rollup, with caveats."""
    parts: list[str] = []
    steps = row.get("steps_delta")
    if isinstance(steps, (int, float)):
        parts.append(f"steps {int(steps):,}")
    sleep = _fmt_sleep(row.get("sleep_tst_min"))
    validity = str(row.get("sleep_validity") or "none")
    if sleep is not None:
        parts.append(f"sleep {sleep} (validity {validity})")
    resting = row.get("resting_hr_bpm")
    if isinstance(resting, (int, float)):
        n = int(row.get("resting_hr_n") or 0)
        parts.append(f"resting HR {float(resting):.0f} bpm (n={n})")
    body = row.get("body") if isinstance(row.get("body"), dict) else {}
    hrv = body.get("nightly_rmssd_ms")
    if not isinstance(hrv, (int, float)):
        hrv = row.get("hrv_rmssd_ms")
    if isinstance(hrv, (int, float)):
        parts.append(f"HRV RMSSD {float(hrv):.0f} ms")
    worn = row.get("worn_min")
    coverage = row.get("coverage_pct")
    if isinstance(worn, (int, float)):
        text = f"worn {float(worn):.0f} min"
        if isinstance(coverage, (int, float)):
            text += f" (coverage {float(coverage):.1f}%)"
        parts.append(text)
    activity = row.get("activity_min")
    if not isinstance(activity, (int, float)):
        activity = row.get("active_min")
    if isinstance(activity, (int, float)):
        parts.append(f"activity {float(activity):.0f} min")
    sedentary = row.get("sedentary_min")
    if isinstance(sedentary, (int, float)):
        parts.append(f"sedentary {float(sedentary):.0f} min")

    summary = "; ".join(parts) if parts else "no metrics recorded"
    text = (
        f"Wearables daily {row.get('local_date')} ({row.get('tz_name')}): {summary}."
    )
    if validity == "partial" and sleep is not None:
        text += " Sleep estimate partial — treat sleep duration as approximate."
    elif validity == "invalid" and sleep is not None:
        text += " Sleep estimate invalid — do not rely on sleep duration."
    elif validity == "none" and sleep is not None:
        text += " Sleep duration without a validity rating."
    if isinstance(coverage, (int, float)) and float(coverage) < 70.0:
        text += " Coverage low — day is incomplete."
    return text


def upsert_daily_memory(
    db: sqlite3.Connection, row: dict[str, Any]
) -> str:
    """Idempotently upsert the episodic memory for one daily row.

    ``MemoryService`` has no upsert-by-source API, so this smallest safe
    helper looks up the active ``wearables_daily`` memory by ``source_ref``
    (the daily row identity), updates it in place when the text changed, and
    creates it otherwise. Returns ``"created"``/``"updated"``/``"unchanged"``.
    """
    user_id = str(row.get("user_id") or "")
    source_ref = _daily_source_ref(row)
    text = daily_memory_text(row)
    existing = fetch_one(
        db,
        "SELECT id, content FROM memories WHERE user_id = ? "
        "AND source = 'wearables_daily' AND source_ref = ? AND deleted = 0 "
        "AND status = 'active' ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (user_id, source_ref),
    )
    service = MemoryService(db)
    if existing is not None:
        if (existing["content"] or "") == text:
            return "unchanged"
        service.update(str(existing["id"]), content=text)
        return "updated"
    service.add(
        user_id=user_id,
        entity_id=None,
        kind="episodic",
        content=text,
        source="wearables_daily",
        source_ref=source_ref,
        confidence=0.7,
        scope="global",
        sensitivity="normal",
        user_confirmed=False,
    )
    return "created"


def _sync_daily_memories(db: sqlite3.Connection) -> dict[str, int]:
    """Upsert one memory per daily row; per-row failures never abort the run.

    Syncing every present row (not only this run's recomputes) keeps the
    write idempotent across restarts and backfills days recomputed before
    the flag was enabled; unchanged text is skipped, so a second run writes
    nothing new.
    """
    counts = {"created": 0, "updated": 0, "unchanged": 0, "failed": 0}
    try:
        rows = fetch_all(db, "SELECT * FROM wearable_daily_rollups ORDER BY user_id, local_date, tz_name", ())
    except sqlite3.Error:
        logger.exception("wearables jobs: cannot list daily rollups for memory sync")
        return counts
    for raw in rows:
        try:
            outcome = upsert_daily_memory(db, _daily_row_to_dict(raw))
            counts[outcome] += 1
        except Exception:
            counts["failed"] += 1
            logger.exception("wearables jobs: daily memory write failed")
    return counts


def _memories_enabled(settings: Settings | None, write_memories: bool | None) -> bool:
    if write_memories is not None:
        return bool(write_memories)
    if settings is not None:
        return bool(settings.wearables_daily_enabled)
    try:
        return bool(get_settings().wearables_daily_enabled)
    except Exception:
        logger.exception("wearables jobs: cannot resolve settings for memory gate")
        return False


def run_wearables_daily_rollups(
    db: sqlite3.Connection,
    *,
    settings: Settings | None = None,
    write_memories: bool | None = None,
) -> dict[str, Any]:
    """Recompute dirty daily rollups, then sync nightly episodic memories.

    "Dirty" = a contributing day with no daily row, or with a summary/burst
    computed after the daily row. Retention is not touched (see module TODO).

    When the ``wearables_daily_enabled`` flag is on (or ``write_memories`` is
    passed explicitly), one ``source="wearables_daily"`` memory per daily row
    is upserted via :func:`upsert_daily_memory`, keyed by
    ``(user_id, local_date, tz_name)``; a changed rollup updates the existing
    memory instead of duplicating it.
    """
    result = recompute_dirty_days(db)
    out: dict[str, Any] = {
        "job": DAILY_JOB_KEY,
        "days_checked": result["days_checked"],
        "days_recomputed": result["days_recomputed"],
    }
    if _memories_enabled(settings, write_memories):
        counts = _sync_daily_memories(db)
        out["memories_created"] = counts["created"]
        out["memories_updated"] = counts["updated"]
        out["memories_unchanged"] = counts["unchanged"]
        out["memories_failed"] = counts["failed"]
        out["memories_written"] = counts["created"] + counts["updated"]
    return out


def ensure_wearables_daily_job(
    db: sqlite3.Connection, *, timezone: str = "UTC"
) -> list[str]:
    """Create the nightly job if missing; return ids created (0 or 1)."""
    jobs = JobRepo(db)
    try:
        existing = {
            job.idempotency_key: job
            for job in jobs.list()
            if job.idempotency_key
        }
    except sqlite3.Error:
        logger.exception("wearables jobs: cannot list jobs for seeding")
        return []

    job = existing.get(DAILY_JOB_KEY)
    if job is not None:
        if job.enabled:
            return []
        try:
            jobs.update(
                job.id,
                enabled=1,
                next_run=_next_run(
                    job.schedule or DAILY_SCHEDULE, job.timezone or timezone
                ),
                lease_owner=None,
                lease_until=None,
            )
        except (ValueError, sqlite3.Error):
            logger.exception("wearables jobs: could not re-enable job %s", DAILY_JOB_NAME)
        return []
    try:
        seeded: Job = jobs.create(
            DAILY_JOB_NAME,
            schedule=DAILY_SCHEDULE,
            timezone=timezone,
            workflow={
                "steps": [
                    {"type": "tool", "tool": DAILY_TOOL, "arguments": {}}
                ]
            },
            enabled=True,
            next_run=_next_run(DAILY_SCHEDULE, timezone),
            misfire_policy="run_once",
            idempotency_key=DAILY_JOB_KEY,
        )
    except sqlite3.IntegrityError:
        logger.info("wearables jobs: job %s was seeded concurrently", DAILY_JOB_NAME)
        return []
    except (ValueError, sqlite3.Error):
        logger.exception("wearables jobs: could not seed job %s", DAILY_JOB_NAME)
        return []
    except Exception:
        logger.exception("wearables jobs: unexpected error seeding job %s", DAILY_JOB_NAME)
        return []
    return [seeded.id]


def disable_wearables_daily_jobs(db: sqlite3.Connection) -> list[str]:
    """Disable only the seeded wearables job; return ids that changed."""
    jobs = JobRepo(db)
    try:
        existing = {
            job.idempotency_key: job
            for job in jobs.list()
            if job.idempotency_key in _WEARABLES_JOB_KEYS
        }
    except sqlite3.Error:
        logger.exception("wearables jobs: cannot list jobs for disabling")
        return []

    disabled: list[str] = []
    job = existing.get(DAILY_JOB_KEY)
    if job is None or not job.enabled:
        return []
    try:
        jobs.update(
            job.id,
            enabled=0,
            next_run=None,
            lease_owner=None,
            lease_until=None,
        )
    except (ValueError, sqlite3.Error):
        logger.exception("wearables jobs: could not disable job %s", DAILY_JOB_NAME)
        return []
    disabled.append(job.id)
    return disabled


__all__ = [
    "DAILY_JOB_KEY",
    "DAILY_JOB_NAME",
    "DAILY_SCHEDULE",
    "DAILY_TOOL",
    "daily_memory_text",
    "disable_wearables_daily_jobs",
    "ensure_wearables_daily_job",
    "run_wearables_daily_rollups",
    "upsert_daily_memory",
]
