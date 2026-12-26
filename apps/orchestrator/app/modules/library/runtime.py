"""Async loops for the audiobook ingest and transcode workers.

The workers themselves are synchronous (SQLite + subprocess pipelines), so the
event loop runs each ``run_once`` in a thread and sleeps between empty polls.
This keeps FastAPI responsive while a 12-hour transcode runs.
"""

from __future__ import annotations

import asyncio
import logging

from app.modules.library.capabilities import detect_capabilities
from app.modules.library.ingest.worker import LibraryIngestWorker
from app.modules.library.settings import LibrarySettings, library_settings
from app.modules.library.storage import LibraryPaths
from app.modules.library.transcode import TranscodeWorker
from app.runtime_support import run_in_thread

logger = logging.getLogger(__name__)


async def run_ingest_worker(
    db,
    *,
    settings: LibrarySettings | None = None,
    poll_seconds: float = 2.0,
) -> None:
    settings = settings or library_settings()
    worker = LibraryIngestWorker(
        db,
        settings,
        detect_capabilities(),
        paths=LibraryPaths(settings.root),
    )
    while True:
        try:
            processed = await run_in_thread(worker.run_once)
        except Exception:  # noqa: BLE001 - keep the worker alive, log the cause
            logger.exception("library ingest worker iteration failed")
            processed = 0
        if not processed:
            await asyncio.sleep(poll_seconds)


async def run_transcode_worker(
    db,
    *,
    settings: LibrarySettings | None = None,
    poll_seconds: float = 2.0,
) -> None:
    settings = settings or library_settings()
    worker = TranscodeWorker(
        db,
        settings,
        detect_capabilities(),
        paths=LibraryPaths(settings.root),
    )
    while True:
        try:
            processed = await run_in_thread(worker.run_once)
        except Exception:  # noqa: BLE001 - keep the worker alive, log the cause
            logger.exception("library transcode worker iteration failed")
            processed = 0
        if not processed:
            await asyncio.sleep(poll_seconds)
