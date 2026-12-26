"""Wearables module: edge-node storage, analytics, commands, tools, lifecycle."""

from __future__ import annotations

import asyncio
import logging
import shutil
import tempfile
from pathlib import Path
from typing import Any

from fastapi import FastAPI

from app.modules.wearables.audio_notes import run_background_audio_drain
from app.modules.wearables.jobs import (
    disable_wearables_daily_jobs,
    ensure_wearables_daily_job,
)
from app.modules.wearables.store import WearablesStore
from app.runtime_support import is_memory_db

logger = logging.getLogger(__name__)

#: Cadence of the watch voice-note transcription recovery drain (retries,
#: abandoned ``processing`` claims, and ``done`` clips missing a Note link).
WEARABLE_AUDIO_DRAIN_INTERVAL_SEC = 15.0

#: Prefix of the per-app scratch directory used for in-memory cores.
_SCRATCH_PREFIX = "potaeto-telemetry-"


def resolve_wearables_dir(
    settings: Any, scratch_dir: Path | None = None
) -> tuple[Path, Path | None]:
    """Resolve the wearable chunks directory, using scratch for ``:memory:`` DBs."""
    configured = str(settings.wearables_dir).strip()
    if configured:
        return Path(configured), scratch_dir
    if is_memory_db(settings.db_path):
        scratch = scratch_dir or Path(tempfile.mkdtemp(prefix=_SCRATCH_PREFIX))
        return scratch / "wearables", scratch
    return Path(settings.db_path).resolve().parent / "wearables", scratch_dir


def configure(app: FastAPI, settings: Any, db: Any = None) -> None:
    """Create the wearable chunk store and attach it to app state."""
    del db
    wearables_dir, scratch_dir = resolve_wearables_dir(settings)
    store = WearablesStore(
        wearables_dir,
        max_compressed_bytes=settings.wearables_max_compressed_bytes,
        max_uncompressed_bytes=settings.wearables_max_uncompressed_bytes,
    )
    store.ensure()
    app.state.wearables_store = store
    app.state._wearables_scratch_dir = scratch_dir
    app.state.wearables_audio_drain_task = None


async def _wearable_audio_drain_loop(
    db,
    store: WearablesStore,
    *,
    interval_s: float = WEARABLE_AUDIO_DRAIN_INTERVAL_SEC,
) -> None:
    """Periodically retry pending/stale/unlinked watch voice-note transcripts.

    Each tick uses :func:`run_background_audio_drain`, which opens a fresh
    connection on a worker thread, so cancelling the task at shutdown never
    closes a query out from under a running thread.
    """
    while True:
        try:
            await asyncio.to_thread(run_background_audio_drain, db, store)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("wearables: audio drain tick failed")
        await asyncio.sleep(interval_s)


def _seed_jobs(app: FastAPI) -> None:
    settings = app.state.settings
    if settings.wearables_daily_enabled and settings.scheduler_enabled:
        try:
            created = ensure_wearables_daily_job(
                app.state.db, timezone=settings.user_tz
            )
            if created:
                logger.info("wearables: seeded %s scheduled job(s)", len(created))
        except Exception:
            logger.exception("wearables: scheduled job seeding failed")
    elif not settings.wearables_daily_enabled:
        # The kill switch disables only the seeded job and preserves job_runs
        # history, matching the patterns awareness switch.
        try:
            disabled = disable_wearables_daily_jobs(app.state.db)
            if disabled:
                logger.info(
                    "wearables: disabled %s scheduled job(s)", len(disabled)
                )
        except Exception:
            logger.exception("wearables: scheduled job disabling failed")


async def startup(app: FastAPI) -> None:
    """Seed/disable the daily rollup job and start the audio drain worker."""
    _seed_jobs(app)
    settings = app.state.settings
    if is_memory_db(settings.db_path):
        # In-memory DBs are test/one-off runs and must not spawn threads.
        return
    # File-backed production databases (and durable dev runs) get a periodic
    # recovery pass for pending/retried voice-note transcripts.
    app.state.wearables_audio_drain_task = asyncio.create_task(
        _wearable_audio_drain_loop(app.state.db, app.state.wearables_store),
        name="wearables-audio-drain",
    )


async def shutdown(app: FastAPI) -> None:
    """Stop the audio drain loop and remove any in-memory scratch store."""
    task = getattr(app.state, "wearables_audio_drain_task", None)
    if task is not None:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    scratch = getattr(app.state, "_wearables_scratch_dir", None)
    if scratch is not None:
        shutil.rmtree(scratch, ignore_errors=True)
