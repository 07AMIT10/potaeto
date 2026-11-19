"""Application logging configuration shared by core and the voice worker."""

from __future__ import annotations

import logging
import sys


def configure_logging() -> None:
    """Make ``app.*`` INFO logs visible under uvicorn/systemd.

    Uvicorn configures only its own loggers; left alone, the application tree
    falls back to the last-resort handler, which drops everything below WARNING
    — the reason ``context turn …`` never reached journald. The voice worker
    needs the same setting so ``voice auth=…`` decisions are observable.
    """
    logging.getLogger("app").setLevel(logging.INFO)
    root = logging.getLogger()
    if not root.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
        root.addHandler(handler)
    if root.getEffectiveLevel() > logging.INFO:
        root.setLevel(logging.INFO)
