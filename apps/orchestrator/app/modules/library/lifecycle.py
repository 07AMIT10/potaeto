"""Library module lifecycle: conditional routers and background workers."""

from __future__ import annotations

import asyncio
from contextlib import suppress

from fastapi import FastAPI

from app.modules.library import (
    api,
    api_hls,
    api_imports,
    api_player,
    api_reading,
)
from app.modules.library.reading.settings import reading_settings
from app.modules.library.runtime import run_ingest_worker, run_transcode_worker
from app.modules.library.settings import library_settings


def configured_routers():
    """Return routers gated by the library and reading feature flags."""
    routers = []
    if library_settings().enabled:
        routers.extend(
            [api.router, api_hls.router, api_imports.router, api_player.router]
        )
    if reading_settings().enabled:
        routers.append(api_reading.router)
    return tuple(routers)


def startup(app: FastAPI) -> None:
    """Start ingest/transcode workers when library workers + cron are enabled."""
    settings = app.state.settings
    cfg = library_settings()
    tasks: list[asyncio.Task] = []
    app.state.library_worker_tasks = tasks
    if cfg.enabled and cfg.worker_enabled and settings.scheduler_enabled:
        tasks.extend(
            [
                asyncio.create_task(
                    run_ingest_worker(app.state.db, settings=cfg),
                    name="library-ingest",
                ),
                asyncio.create_task(
                    run_transcode_worker(app.state.db, settings=cfg),
                    name="library-transcode",
                ),
            ]
        )


async def shutdown(app: FastAPI) -> None:
    """Cancel and await any library worker tasks."""
    for task in getattr(app.state, "library_worker_tasks", []):
        task.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await task
