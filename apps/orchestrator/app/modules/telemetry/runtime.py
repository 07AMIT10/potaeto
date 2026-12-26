"""Telemetry store lifecycle: paths, writer thread, and maintenance loop.

The telemetry sidecar is independent of cron: whenever a durable telemetry
store is in use it starts with the app, catches up closed rollup buckets once,
and keeps rolling up and pruning even when the scheduler is disabled. An
in-memory core without an explicit telemetry path uses a temporary scratch
store and skips maintenance so tests never spawn a background thread.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import tempfile
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

from fastapi import FastAPI

from app.modules.telemetry.config import resolve_telemetry_paths
from app.modules.telemetry.connection import connect_telemetry_db
from app.modules.telemetry.rollups import (
    catch_up_rollups,
    maintain_rollups,
    needs_catch_up,
    prune_telemetry,
)
from app.modules.telemetry.schema import ensure_telemetry_schema
from app.modules.telemetry.writer import TelemetryWriter
from app.runtime_support import is_memory_db, run_in_thread

logger = logging.getLogger(__name__)

#: Cadence of the telemetry maintenance loop. Rollups only need to catch up on
#: closed buckets, while retention deletes batched rows and is reclaimed every
#: fifteen minutes instead of every minute.
TELEMETRY_ROLLUP_INTERVAL_SEC = 60.0
TELEMETRY_PRUNE_INTERVAL_SEC = 15 * 60.0

#: Prefix of the scratch directory used when the core database is in memory.
_SCRATCH_PREFIX = "potaeto-telemetry-"


def resolve_storage_paths(settings: Any) -> tuple[Path, Path, Path | None]:
    """Resolve the telemetry and host stores for an app.

    Both default to the core database's directory. When the core itself is in
    memory there is no directory to default to, so the stores get a per-app
    scratch directory (returned so shutdown can remove it): tests and one-off
    ``:memory:`` runs must not drop ``telemetry.db`` into whatever directory the
    process was started from.
    """
    telemetry_missing = not settings.telemetry_db_path
    host_missing = not settings.host_db_path
    telemetry_path, host_path = resolve_telemetry_paths(
        settings.db_path,
        settings.telemetry_db_path or None,
        settings.host_db_path or None,
    )
    if not is_memory_db(settings.db_path) or not (telemetry_missing or host_missing):
        return telemetry_path, host_path, None

    scratch = Path(tempfile.mkdtemp(prefix=_SCRATCH_PREFIX))
    if telemetry_missing:
        telemetry_path = scratch / telemetry_path.name
    if host_missing:
        host_path = scratch / host_path.name
    return telemetry_path, host_path, scratch


def telemetry_active(settings: Any) -> bool:
    """Whether this app has a durable telemetry store worth maintaining."""
    return not (is_memory_db(settings.db_path) and not settings.telemetry_db_path)


def configure(app: FastAPI, settings: Any, db: Any = None) -> None:
    """Open the telemetry store and writer (without starting the thread yet)."""
    del db  # the telemetry store is separate from the core app database
    telemetry_db_path, host_db_path, scratch_dir = resolve_storage_paths(settings)
    telemetry_conn = connect_telemetry_db(telemetry_db_path)
    ensure_telemetry_schema(telemetry_conn)
    app.state.telemetry_db_path = telemetry_db_path
    app.state.host_db_path = host_db_path
    app.state.telemetry_conn = telemetry_conn
    app.state.telemetry_writer = TelemetryWriter(telemetry_db_path)
    app.state._telemetry_scratch_dir = scratch_dir
    app.state.telemetry_maintenance_task = None


async def _telemetry_maintenance_loop(
    conn,
    *,
    rollup_interval_s: float = TELEMETRY_ROLLUP_INTERVAL_SEC,
    prune_interval_s: float = TELEMETRY_PRUNE_INTERVAL_SEC,
) -> None:
    """Keep the telemetry rollups fresh and old frames pruned.

    Every tick rebuilds the last closed buckets; every ``prune_interval_s`` the
    default retention windows are applied as well, followed by a bounded
    incremental vacuum that returns freed pages to the filesystem. All of this
    runs in a worker thread: a rollup touches three tiers and a prune deletes in
    commits, either of which would stall the event loop. Failures are logged,
    never raised: telemetry is a monitoring sidecar, and a locked or corrupt
    store must not take the core down with it.
    """
    last_prune = time.monotonic()
    while True:
        try:
            await run_in_thread(maintain_rollups, conn)
            # A suspend/resume or a stalled tick can skip more closed buckets
            # than the steady-state pass rebuilds. Catch up the gap here too,
            # but only when the watermark (or a missing recent tail) says one
            # exists; a current store must not be rebuilt every tick.
            if await run_in_thread(needs_catch_up, conn):
                await run_in_thread(catch_up_rollups, conn)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("telemetry maintenance: rollup/catch-up failed")
        if time.monotonic() - last_prune >= prune_interval_s:
            try:
                await run_in_thread(prune_telemetry, conn)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("telemetry maintenance: prune failed")
            last_prune = time.monotonic()
        await asyncio.sleep(rollup_interval_s)


async def startup(app: FastAPI) -> None:
    """Start the writer thread and, when durable, telemetry maintenance."""
    settings = app.state.settings
    writer = app.state.telemetry_writer
    conn = app.state.telemetry_conn
    # The writer thread starts only when the app actually serves requests:
    # creating the app (imports, CLI one-offs, route tests) must not spawn a
    # thread that nobody stops.
    writer.start()
    if not telemetry_active(settings):
        return
    # Close any restart gap before the periodic last-two-buckets pass: a rollup
    # touches three tiers and may span days, so keep it off the event loop. A
    # failure is logged and periodic maintenance still starts; telemetry must
    # never keep the core from serving.
    try:
        await run_in_thread(catch_up_rollups, conn)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("telemetry maintenance: startup catch-up failed")
    app.state.telemetry_maintenance_task = asyncio.create_task(
        _telemetry_maintenance_loop(conn), name="telemetry-maintenance"
    )


async def shutdown(app: FastAPI) -> None:
    """Stop maintenance, drain the writer, close the store, and clean scratch."""
    maintenance_task = getattr(app.state, "telemetry_maintenance_task", None)
    if maintenance_task is not None:
        maintenance_task.cancel()
        with suppress(asyncio.CancelledError):
            await maintenance_task
    # Every producer (bridges in particular) is disconnected by now, so nothing
    # new is queued; stop() drains what is left before its connection closes.
    # The join can take a flush interval, hence the worker thread rather than
    # blocking the loop during shutdown.
    writer = getattr(app.state, "telemetry_writer", None)
    if writer is not None:
        await asyncio.to_thread(writer.stop)
    conn = getattr(app.state, "telemetry_conn", None)
    if conn is not None:
        conn.close()
    scratch = getattr(app.state, "_telemetry_scratch_dir", None)
    if scratch is not None:
        shutil.rmtree(scratch, ignore_errors=True)
