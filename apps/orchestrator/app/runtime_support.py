"""Small runtime helpers shared by the core and feature modules."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from pathlib import Path


def is_memory_db(path: str | Path) -> bool:
    """Whether ``path`` names an in-memory SQLite database."""
    value = str(path)
    return value == ":memory:" or "mode=memory" in value


__all__ = ["is_memory_db", "run_in_thread"]


async def run_in_thread(func, *args):
    """Run blocking work in a worker thread and wait for it before cancelling.

    ``asyncio.to_thread`` cancels the awaiting task immediately while the worker
    keeps using shared state (for example the shared SQLite connection). During
    lifespan shutdown that lets the connection close under a live query
    (observed as a native crash), so cancellation waits for the worker to
    return before propagating.
    """
    future = asyncio.ensure_future(asyncio.to_thread(func, *args))
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        with suppress(Exception):
            await asyncio.shield(future)
        raise
