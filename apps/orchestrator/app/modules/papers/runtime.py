"""Papers module runtime: service wiring, scratch cleanup, scheduled consolidation."""

from __future__ import annotations

import logging
import shutil
from pathlib import Path
from typing import Any

from fastapi import FastAPI

from app.modules.papers.service import PaperService, ensure_paper_consolidation_job
from app.modules.papers.storage import resolve_papers_paths
from app.runtime_support import is_memory_db

logger = logging.getLogger(__name__)


def configure(app: FastAPI, settings: Any, db: Any) -> None:
    """Resolve the paper storage tree and build the shared PaperService.

    Resolved once at app creation so the API router and the service share the
    exact same root (and an in-memory test app never drops a papers tree into
    the working directory).
    """
    paths = resolve_papers_paths(settings)
    scratch: Path | None = None
    if is_memory_db(settings.db_path) and not str(settings.papers_dir or "").strip():
        parent = paths.root.parent
        if parent.name.startswith("potaeto-papers-"):
            scratch = parent
    service = PaperService(db, settings, paths=paths)
    app.state.paper_paths = paths
    app.state.paper_service = service
    app.state._paper_scratch_dir = scratch


def attach_paper_task_engine(app: FastAPI) -> None:
    """Point the paper service at the live task engine (and live DB)."""
    service = getattr(app.state, "paper_service", None)
    if service is None:
        return
    live_db = getattr(app.state, "db", None)
    if live_db is not None and getattr(service, "app_db", None) is not live_db:
        try:
            service.app_db = live_db
            service.repo = service.repo.__class__(live_db)
        except Exception:
            logger.debug("papers: could not rebind paper service db", exc_info=True)
    setter = getattr(service, "set_task_engine", None)
    if callable(setter):
        setter(getattr(app.state, "task_engine", None))


def startup(app: FastAPI) -> None:
    """Attach the task engine and seed the paper consolidation job."""
    attach_paper_task_engine(app)
    settings = app.state.settings
    if not settings.scheduler_enabled:
        return
    # Paper telemetry consolidation: seeded enabled every half hour.
    # Idempotent by key; a seeding failure never blocks boot.
    try:
        created = ensure_paper_consolidation_job(
            app.state.db, timezone=settings.user_tz
        )
        if created:
            logger.info("papers: seeded %s scheduled job(s)", len(created))
    except Exception:
        logger.exception("papers: scheduled job seeding failed")


def shutdown(app: FastAPI) -> None:
    """Close the PaperService and remove any in-memory scratch tree."""
    service = getattr(app.state, "paper_service", None)
    if service is not None:
        try:
            service.close()
        except Exception:
            logger.exception("papers: service shutdown failed")
    scratch = getattr(app.state, "_paper_scratch_dir", None)
    if scratch is not None:
        shutil.rmtree(scratch, ignore_errors=True)
