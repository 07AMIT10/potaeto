"""Patterns module runtime: job seeding, disabling, and episode retention."""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import suppress
from datetime import UTC, datetime

from fastapi import FastAPI

from app.db.repositories.base import dump_json, fetch_one, load_json, transaction
from app.modules.patterns.jobs import disable_pattern_jobs, ensure_pattern_jobs
from app.modules.patterns.repo import EpisodeRepo
from app.modules.telemetry import telemetry_active
from app.runtime_support import run_in_thread

logger = logging.getLogger(__name__)

#: Episodes are cheap to keep for a quarter, but "forever" is not a retention
#: policy. The prune loop processes one day at a time so a restart cannot
#: forget the cadence, and the app DB ``settings`` row records the last pass.
EPISODE_RETENTION_DAYS = 90
EPISODE_PRUNE_KEY = "last_episode_prune_ms"
EPISODE_PRUNE_INTERVAL_MS = 24 * 60 * 60 * 1000

#: How often the retention loop checks its persisted daily watermark.
EPISODE_PRUNE_POLL_SEC = 60.0


def _last_episode_prune_ms(db) -> int:
    """Read the persisted daily-prune watermark, treating garbage as never run."""
    row = fetch_one(
        db, "SELECT value_json FROM settings WHERE key = ?", (EPISODE_PRUNE_KEY,)
    )
    if row is None:
        return 0
    value = load_json(row["value_json"])
    try:
        return int(value)
    except (TypeError, ValueError):
        logger.warning(
            "episodes: invalid %s watermark %r; pruning now",
            EPISODE_PRUNE_KEY,
            value,
        )
        return 0


def _record_episode_prune_ms(db, now_ms: int) -> None:
    """Persist the last successful daily-prune instant in ``settings``."""
    with transaction(db):
        db.execute(
            """
            INSERT INTO settings (key, value_json) VALUES (?, ?)
            ON CONFLICT (key) DO UPDATE SET value_json = excluded.value_json
            """,
            (EPISODE_PRUNE_KEY, dump_json(int(now_ms))),
        )


def prune_old_episodes(
    db,
    *,
    now_ms: int | None = None,
    retention_days: int = EPISODE_RETENTION_DAYS,
) -> int:
    """Delete episodes older than the retention window at most once a day.

    The cadence is persisted in the app DB rather than held only in memory, so
    a restart every few minutes cannot trigger a prune on every boot. Returns
    the number of rows deleted (zero when the daily branch is not due).
    """
    if retention_days < 0:
        raise ValueError("retention_days must not be negative")
    now = int(time.time() * 1000) if now_ms is None else int(now_ms)
    last = _last_episode_prune_ms(db)
    if 0 <= now - last < EPISODE_PRUNE_INTERVAL_MS:
        return 0

    cutoff = datetime.fromtimestamp(
        (now - retention_days * EPISODE_PRUNE_INTERVAL_MS) / 1000, tz=UTC
    ).replace(microsecond=0).isoformat()
    deleted = EpisodeRepo(db).prune_before(cutoff)
    _record_episode_prune_ms(db, now)
    if deleted:
        logger.info("episodes: pruned %s row(s) older than %s", deleted, cutoff)
    return deleted


async def _episode_prune_loop(
    db,
    *,
    interval_s: float = EPISODE_PRUNE_POLL_SEC,
) -> None:
    """Run the daily-watermarked episode prune on a periodic loop."""
    while True:
        try:
            # Shielded: on shutdown, wait for a running prune worker thread to
            # finish before the shared SQLite connection is closed.
            await run_in_thread(prune_old_episodes, db)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("patterns: episode prune failed")
        await asyncio.sleep(interval_s)


def _seed_jobs(app: FastAPI) -> None:
    settings = app.state.settings
    if settings.awareness_enabled and settings.scheduler_enabled:
        try:
            created = ensure_pattern_jobs(app.state.db, timezone=settings.user_tz)
            if created:
                logger.info("patterns: seeded %s scheduled job(s)", len(created))
        except Exception:
            # Never keep the app from serving because job seeding failed; the
            # operator sees the traceback and can retry on next boot.
            logger.exception("patterns: scheduled job seeding failed")
    elif not settings.awareness_enabled:
        # The kill switch also removes the pattern tools from the registry;
        # leave seeded jobs enabled and they would fail every five minutes with
        # "tool not found". Disable only those jobs, keeping run history.
        try:
            disabled = disable_pattern_jobs(app.state.db)
            if disabled:
                logger.info("patterns: disabled %s scheduled job(s)", len(disabled))
        except Exception:
            logger.exception("patterns: scheduled job disabling failed")


def startup(app: FastAPI) -> None:
    """Seed/disable awareness jobs and start the episode-retention loop."""
    _seed_jobs(app)
    app.state.patterns_prune_task = None
    if telemetry_active(app.state.settings):
        app.state.patterns_prune_task = asyncio.create_task(
            _episode_prune_loop(app.state.db), name="patterns-episode-prune"
        )


async def shutdown(app: FastAPI) -> None:
    """Cancel the episode-retention loop."""
    task = getattr(app.state, "patterns_prune_task", None)
    if task is not None:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
