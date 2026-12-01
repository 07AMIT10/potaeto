"""Public health endpoint."""

from __future__ import annotations

import logging
import sqlite3
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.db.repositories.base import fetch_one
from app.hardware.unified_bridge import get_unified_bridge

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1", tags=["health"])

#: A telemetry frame older than this makes the deep health check fail.
TELEMETRY_STALE_AFTER_SEC = 180.0


class LiveResponse(BaseModel):
    status: str
    version: str
    uptime_sec: float


class HealthResponse(BaseModel):
    status: str
    version: str
    db: str
    uptime_sec: float


class DeepHealthResponse(HealthResponse):
    deep: bool
    checks: dict[str, Any]


def _hardware_check() -> dict[str, Any]:
    """Report bridge connectivity and the age of the last telemetry frame."""
    bridge = get_unified_bridge()
    connected = bool(getattr(bridge, "is_connected", False))
    last_telemetry_at = getattr(bridge, "last_telemetry_at", None)
    age = None
    if last_telemetry_at is not None:
        age = round(max(0.0, time.time() - last_telemetry_at), 1)
    return {"connected": connected, "last_telemetry_age_s": age}


def _db_size_mb(path: str | Path | None) -> float:
    """On-disk size of a SQLite store, including its write-ahead log.

    WAL frames still count as stored rows until a checkpoint folds them into
    the main file, so a size read from the main file alone under-reports a
    busy writer. The shared-memory index (``-shm``) is a transient bitmap and
    is skipped.
    """
    if path is None:
        return 0.0
    db_path = Path(path)
    total = 0
    for candidate in (db_path, Path(f"{db_path}-wal")):
        try:
            total += candidate.stat().st_size
        except OSError:
            continue
    return round(total / (1024 * 1024), 2)


def _telemetry_check(request: Request) -> dict[str, Any]:
    """Report writer backpressure and store size without opening the store.

    The writer owns the only long-lived telemetry connection; a health probe
    that opened its own writer handle would contend for the same locks the
    history readers avoid. ``stats()`` is a cheap in-memory snapshot.
    """
    state = request.app.state
    stats: dict[str, Any] = {}
    writer = getattr(state, "telemetry_writer", None)
    if writer is not None:
        try:
            stats = writer.stats()
        except Exception:  # health must not 500 because stats hiccuped
            logger.exception("health: telemetry writer stats failed")
    db_path = getattr(state, "telemetry_db_path", None)
    return {
        "queue_depth": int(stats.get("queue_depth", 0)),
        "dropped": int(stats.get("dropped", 0)),
        "written": int(stats.get("written", 0)),
        "db_path": str(db_path) if db_path is not None else None,
        "db_size_mb": _db_size_mb(db_path),
    }


@router.get("/live", response_model=LiveResponse)
async def live(request: Request) -> LiveResponse:
    """Report liveness without touching SQLite.

    The watchdog restarts the core when ``/v1/health`` misses its budget, and a
    health probe executes ``SELECT 1`` on the shared connection. A long
    telemetry aggregation must not turn a busy database into a false "down":
    this endpoint only proves that the event loop is still scheduling requests.
    Readiness stays on ``/v1/health`` (including its ``?deep=1`` checks).
    """
    settings = request.app.state.settings
    return LiveResponse(
        status="ok",
        version=settings.version,
        uptime_sec=round(time.monotonic() - request.app.state.started_at, 3),
    )


@router.get("/health", response_model=HealthResponse)
def health(request: Request, deep: bool = False) -> HealthResponse | JSONResponse:
    """Report liveness plus a cheap database probe. Public by design.

    ``?deep=1`` additionally checks hardware telemetry and reports the
    Telegram/scheduler wiring, returning HTTP 503 when anything is degraded.
    """
    try:
        fetch_one(request.app.state.db, "SELECT 1")
        db_status = "ok"
    except sqlite3.Error:
        db_status = "error"

    settings = request.app.state.settings
    uptime = time.monotonic() - request.app.state.started_at

    if not deep:
        return HealthResponse(
            status="ok" if db_status == "ok" else "degraded",
            version=settings.version,
            db=db_status,
            uptime_sec=round(uptime, 3),
        )

    hardware = _hardware_check()
    age = hardware["last_telemetry_age_s"]
    hardware_stale = age is not None and age > TELEMETRY_STALE_AFTER_SEC
    hardware_ok = hardware["connected"] and not hardware_stale

    checks = {
        "hardware": hardware,
        "telemetry": _telemetry_check(request),
        "host_db_path": (
            str(request.app.state.host_db_path)
            if getattr(request.app.state, "host_db_path", None) is not None
            else None
        ),
        "telegram": "configured" if settings.telegram.enabled else "disabled",
        "scheduler": "running"
        if request.app.state.job_runner is not None
        else "disabled",
    }
    healthy = db_status == "ok" and hardware_ok
    payload = DeepHealthResponse(
        status="ok" if healthy else "degraded",
        version=settings.version,
        db=db_status,
        uptime_sec=round(uptime, 3),
        deep=True,
        checks=checks,
    )
    return JSONResponse(
        status_code=200 if healthy else 503, content=payload.model_dump()
    )
