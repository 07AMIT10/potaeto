"""Public health endpoint."""

from __future__ import annotations

import sqlite3
import time
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.db.repositories.base import fetch_one
from app.hardware.unified_bridge import get_unified_bridge

router = APIRouter(prefix="/v1", tags=["health"])

#: A telemetry frame older than this makes the deep health check fail.
TELEMETRY_STALE_AFTER_SEC = 180.0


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
