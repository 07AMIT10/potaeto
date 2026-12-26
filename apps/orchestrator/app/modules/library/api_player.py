"""Player heartbeat, state, and the client command queue.

The library UI and the chat surface both mount a player bridge. That bridge
writes ``PUT /v1/library/player`` on state changes and polls
``GET /v1/library/player/commands`` for agent-issued transport commands. All
rows are scoped by the authenticated device's user.
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app.auth.dependencies import AuthContext, get_db, require_device
from app.modules.library.playback import (
    NoActivePlayerError,
    PlaybackService,
)

router = APIRouter(prefix="/v1/library", tags=["library"])

PlayerAction = Literal[
    "play",
    "pause",
    "resume",
    "seek",
    "next_chapter",
    "prev_chapter",
    "set_speed",
]


class PlayerStatePut(BaseModel):
    work_id: str | None = None
    chapter_id: str | None = None
    asset_id: str | None = None
    position_seconds: float | None = Field(default=None, ge=0)
    status: Literal["idle", "playing", "paused"] | None = None
    rate: float | None = Field(default=None, ge=0.5, le=3.0)
    volume: float | None = Field(default=None, ge=0, le=1)
    device_id: str | None = None


class PlayerCommandCreate(BaseModel):
    action: PlayerAction
    work_id: str | None = None
    chapter_id: str | None = None
    asset_id: str | None = None
    position_seconds: float | None = Field(default=None, ge=0)
    rate: float | None = Field(default=None, ge=0.5, le=3.0)


class PlayerCommandAck(BaseModel):
    status: Literal["applied", "failed"]
    result: dict[str, Any] | None = None


def _service(db) -> PlaybackService:
    return PlaybackService(db)


def _http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, NoActivePlayerError):
        return HTTPException(status_code=409, detail="no_active_player")
    if isinstance(exc, LookupError):
        detail = str(exc) or "not_found"
        return HTTPException(status_code=404, detail=detail)
    return HTTPException(status_code=400, detail=str(exc) or "invalid_request")


@router.get("/player")
def get_player_state(
    auth: AuthContext = Depends(require_device),
    db=Depends(get_db),
) -> dict[str, Any]:
    """Return the current player state and heartbeat freshness."""
    return _service(db).state(auth.user_id)


@router.put("/player")
def put_player_state(
    body: PlayerStatePut,
    auth: AuthContext = Depends(require_device),
    db=Depends(get_db),
) -> dict[str, Any]:
    """Upsert the client heartbeat/state and mirror the position into progress."""
    provided = body.model_dump(exclude_unset=True)
    service = _service(db)
    try:
        # A surface with no loaded book only needs to say "I am here"; it must
        # not reset the position/status of a native player that is still
        # running in the background.
        if not (set(provided) - {"device_id"}):
            return service.heartbeat(auth.user_id, device_id=body.device_id)
        return service.put_state(
            auth.user_id,
            work_id=body.work_id,
            chapter_id=body.chapter_id,
            asset_id=body.asset_id,
            position_seconds=body.position_seconds,
            status=body.status,
            rate=body.rate,
            volume=body.volume,
            device_id=body.device_id,
        )
    except (LookupError, ValueError) as exc:
        raise _http_error(exc) from exc


@router.post("/player/commands", status_code=201)
def create_player_command(
    body: PlayerCommandCreate,
    auth: AuthContext = Depends(require_device),
    db=Depends(get_db),
) -> dict[str, Any]:
    """Resolve a target and enqueue one transport command for this user."""
    try:
        return _service(db).enqueue(
            body.action,
            auth.user_id,
            work_id=body.work_id,
            chapter_id=body.chapter_id,
            asset_id=body.asset_id,
            position_seconds=body.position_seconds,
            rate=body.rate,
        )
    except (NoActivePlayerError, LookupError, ValueError) as exc:
        raise _http_error(exc) from exc


@router.get("/player/commands")
def list_player_commands(
    after_id: str | None = Query(default=None),
    auth: AuthContext = Depends(require_device),
    db=Depends(get_db),
) -> dict[str, Any]:
    """Return unexpired pending commands after ``after_id`` (oldest first)."""
    service = _service(db)
    commands = service.pending(auth.user_id, after_id=after_id)
    return {
        "commands": commands,
        "latest_id": commands[-1]["id"] if commands else after_id,
    }


@router.post("/player/commands/{command_id}/ack")
def ack_player_command(
    command_id: str,
    body: PlayerCommandAck,
    auth: AuthContext = Depends(require_device),
    db=Depends(get_db),
) -> dict[str, Any]:
    """Acknowledge a command; a repeated ack is an idempotent success."""
    try:
        return _service(db).ack(
            command_id,
            auth.user_id,
            body.status,
            body.result,
        )
    except (LookupError, ValueError) as exc:
        raise _http_error(exc) from exc
