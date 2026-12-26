"""Memory module runtime: background markdown-memory indexer."""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from pathlib import Path

from fastapi import FastAPI

from app.modules.memory.indexer import MemoryIndexer
from app.runtime_support import run_in_thread

logger = logging.getLogger(__name__)


def _start_memory_indexer(app: FastAPI) -> asyncio.Task | None:
    """Index ``POTAETO_MEMORY_DIR`` in the background when the tree exists."""
    configured = app.state.settings.memory_dir
    if not configured:
        return None
    root = Path(configured).expanduser()
    if not root.exists():
        logger.warning("memory dir %s does not exist; skipping index", root)
        return None

    async def index_once() -> None:
        try:
            changed = await run_in_thread(
                MemoryIndexer(app.state.db).reindex, root
            )
            logger.info(
                "memory index: %s node(s) updated from %s", changed, root
            )
        except Exception:
            logger.exception("memory index failed for %s", root)

    return asyncio.create_task(index_once(), name="memory-indexer")


def startup(app: FastAPI) -> None:
    """Start the one-shot memory index task when a memory tree is configured."""
    app.state.memory_index_task = _start_memory_indexer(app)


async def shutdown(app: FastAPI) -> None:
    """Wait for the indexer instead of closing the shared DB under it."""
    task = getattr(app.state, "memory_index_task", None)
    if task is None:
        return
    # The indexer runs in a thread via run_in_thread; cancelling waits for the
    # worker to return instead of closing the shared connection underneath it.
    if not task.done():
        task.cancel()
    with suppress(asyncio.CancelledError, Exception):
        await task
