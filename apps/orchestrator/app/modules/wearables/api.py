"""Wearable edge-node endpoints at `/v1/wearables`.

Every route authenticates via ``require_device`` and scopes reads and writes to
the authenticated device's user. High-frequency sample payloads are verified,
compressed, and stored on disk by :class:`WearablesStore`; SQLite tracks
session manifests, idempotent chunk receipts, device inventories, and an
allow-listed actuator command queue.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any, Literal

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    Header,
    HTTPException,
    Path,
    Query,
    Request,
    status,
)
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from app.api.rate_limit import enforce_rate_limit
from app.auth.dependencies import AuthContext, get_db, require_device
from app.auth.pairing import PairingService
from app.modules.wearables.repo import (
    TERMINAL_SESSION_STATUSES,
    WearableAnalyticsRepo,
    WearableAudioRepo,
    WearableChunk,
    WearableChunkRepo,
    WearableCommand,
    WearableCommandRepo,
    WearableConfigRepo,
    WearableConflictError,
    WearableInventoryRepo,
    WearableNotFoundError,
    WearableSession,
    WearableSessionRepo,
)
from app.modules.wearables.audio_notes import run_background_audio_transcription
from app.modules.wearables.config import (
    MIN_APP_VERSION_CODE,
    ConfigGuardrailError,
    ConfigValidationError,
    config_spec_dict,
    legacy_wake_hint_params,
)
from app.modules.wearables.processing import chunk_fingerprint
from app.modules.wearables.rollups import (
    is_analysis_pending,
    offset_tz_name_for_query,
    query_series,
    run_analysis_sync,
    run_background_analysis,
    trigger_background_analysis,
)
from app.modules.wearables.store import (
    SAFE_ID_RE,
    ChunkTooLargeError,
    ChunkValidationError,
    WearablesStore,
    validate_stream_name,
)

router = APIRouter(prefix="/v1/wearables", tags=["wearables"])
logger = logging.getLogger(__name__)

# 120 s spec ceiling for real audio content. Watch wall-clock duration can
# overshoot slightly on rollover stops, so the upload query allows 1 s slack.
MAX_AUDIO_DURATION_MS = 120_000
AUDIO_DURATION_TOLERANCE_MS = 1_000
MAX_ACCEPTED_AUDIO_DURATION_MS = MAX_AUDIO_DURATION_MS + AUDIO_DURATION_TOLERANCE_MS

# 2025-01-01T00:00:00Z — anything earlier strongly indicates an unsynced watch RTC.
_MIN_PLAUSIBLE_ANCHOR_UTC_MS = 1_735_689_600_000
_MAX_FUTURE_SKEW_MS = 24 * 60 * 60 * 1000

ID_PATH_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$"
SessionStatusTerminal = Literal["completed", "abandoned"]
CommandAction = Literal[
    "haptic_pattern", "show_prompt", "dismiss_prompt", "stop_session", "set_config"
]


SessionStatusFilter = Literal["recording", "completed", "abandoned"]
TrendMetric = Literal[
    "hrv_rmssd_ms",
    "steps_delta",
    "hr_mean",
    "sleep_tst_min",
    "resting_hr_bpm",
    "activity_min",
    "sleep_efficiency",
    "sedentary_min",
    "light_min",
    "worn_min",
    "coverage_pct",
    "hrv_sdnn_ms",
]
SeriesStream = Literal["hr_bpm", "ppg_filtered", "acc_mag"]


def _enforce_wearables_rate_limit(request: Request, ctx: AuthContext, bucket: str, setting: str, default: int) -> None:
    """Per-device budget for expensive analysis routes (movement mirror)."""
    limit = getattr(request.app.state.settings, setting, default)
    enforce_rate_limit(request, f"wearables:{bucket}:{ctx.device_id}", int(limit))


def _get_store(request: Request) -> WearablesStore:
    store = getattr(request.app.state, "wearables_store", None)
    if store is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="wearables store unavailable",
        )
    return store


async def _read_body_capped(
    request: Request, max_bytes: int, *, detail: str
) -> bytes:
    """Read a request body while enforcing an incremental byte cap.

    ``request.body()`` buffers the whole payload before any size check, so an
    upload without (or with a lying) ``Content-Length`` could exhaust memory
    ahead of the store's limit. Streaming piece by piece lets oversized bodies
    fail fast with 413 instead.
    """
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            if int(declared) > max_bytes:
                raise HTTPException(
                    status_code=status.HTTP_413_CONTENT_TOO_LARGE, detail=detail
                )
        except ValueError:
            pass

    body = bytearray()
    async for piece in request.stream():
        if len(body) + len(piece) > max_bytes:
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE, detail=detail
            )
        body.extend(piece)
    return bytes(body)


#: Per-field cap for free-form JSON blobs (inventory snapshots, session
#: manifests) that sit under the 1 MiB wearable JSON body cap.
MAX_FREEFORM_FIELD_BYTES = 256 * 1024


def _guard_freeform_field_size(value: Any, *, label: str) -> None:
    """Reject a serialized free-form field over 256 KiB with 400."""
    try:
        serialized = json.dumps(
            value, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{label} must be JSON serializable",
        ) from exc
    if len(serialized) > MAX_FREEFORM_FIELD_BYTES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{label} exceeds maximum size of 256 KiB",
        )


def _iso_utc(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat(timespec="seconds")


class WearablesHealthResponse(BaseModel):
    ok: bool = True
    user_id: str
    device_id: str
    server_time_ms: int


class SessionCreateIn(BaseModel):
    id: str = Field(pattern=ID_PATH_PATTERN)
    device_pseudonym: str = Field(default="", max_length=128)
    schema_version: int = Field(default=1, ge=1, le=10)
    app_version: str = Field(default="", max_length=64)
    firmware_fingerprint: str = Field(default="", max_length=256)
    os_sdk: int | None = Field(default=None, ge=1, le=100)
    profile: str = Field(default="custom", max_length=64)
    started_at: datetime
    tz_offset_min: int = Field(default=0, ge=-1440, le=1440)
    anchor_utc_ms: int = Field(ge=0)
    anchor_elapsed_ns: int
    streams: list[Any] = Field(default_factory=list)
    manifest: dict[str, Any] = Field(default_factory=dict)
    battery_start: int | None = Field(default=None, ge=0, le=100)


class SessionCompleteIn(BaseModel):
    ended_at: datetime
    status: SessionStatusTerminal = "completed"
    observed: dict[str, Any] = Field(default_factory=dict)
    battery_end: int | None = Field(default=None, ge=0, le=100)


class ChunkReceiptOut(BaseModel):
    session_id: str
    chunk_id: str
    stream: str
    sequence: int
    sample_count: int
    byte_size: int
    uncompressed_bytes: int
    sha256: str
    first_elapsed_ns: int | None
    last_elapsed_ns: int | None
    first_utc_ms: int | None
    last_utc_ms: int | None
    received_at: str

    @classmethod
    def from_chunk(cls, chunk: WearableChunk) -> ChunkReceiptOut:
        return cls(
            session_id=chunk.session_id,
            chunk_id=chunk.chunk_id,
            stream=chunk.stream,
            sequence=chunk.sequence,
            sample_count=chunk.sample_count,
            byte_size=chunk.byte_size,
            uncompressed_bytes=chunk.uncompressed_bytes,
            sha256=chunk.sha256,
            first_elapsed_ns=chunk.first_elapsed_ns,
            last_elapsed_ns=chunk.last_elapsed_ns,
            first_utc_ms=chunk.first_utc_ms,
            last_utc_ms=chunk.last_utc_ms,
            received_at=chunk.received_at,
        )


class SessionOut(BaseModel):
    id: str
    user_id: str
    device_id: str
    device_pseudonym: str
    schema_version: int
    app_version: str
    firmware_fingerprint: str
    os_sdk: int | None
    profile: str
    status: str
    started_at: str
    ended_at: str | None
    tz_offset_min: int
    anchor_utc_ms: int
    anchor_elapsed_ns: int
    streams: list[Any]
    manifest: dict[str, Any]
    observed: dict[str, Any]
    battery_start: int | None
    battery_end: int | None
    created_at: str
    updated_at: str
    chunks: list[ChunkReceiptOut] | None = None

    @classmethod
    def from_session(
        cls, session: WearableSession, chunks: list[WearableChunk] | None = None
    ) -> SessionOut:
        return cls(
            id=session.id,
            user_id=session.user_id,
            device_id=session.device_id,
            device_pseudonym=session.device_pseudonym,
            schema_version=session.schema_version,
            app_version=session.app_version,
            firmware_fingerprint=session.firmware_fingerprint,
            os_sdk=session.os_sdk,
            profile=session.profile,
            status=session.status,
            started_at=session.started_at,
            ended_at=session.ended_at,
            tz_offset_min=session.tz_offset_min,
            anchor_utc_ms=session.anchor_utc_ms,
            anchor_elapsed_ns=session.anchor_elapsed_ns,
            streams=session.streams,
            manifest=session.manifest,
            observed=session.observed,
            battery_start=session.battery_start,
            battery_end=session.battery_end,
            created_at=session.created_at,
            updated_at=session.updated_at,
            chunks=(
                [ChunkReceiptOut.from_chunk(c) for c in chunks]
                if chunks is not None
                else None
            ),
        )


class SessionListOut(BaseModel):
    sessions: list[SessionOut]
    # Pagination metadata (additive; old clients reading only ``sessions``
    # are unaffected).
    total: int | None = None
    offset: int | None = None
    limit: int | None = None


class ChunkUploadAck(BaseModel):
    duplicate: bool
    chunk: ChunkReceiptOut


class InventoryIn(BaseModel):
    inventory: dict[str, Any] = Field(default_factory=dict)


class CommandCreateIn(BaseModel):
    device_id: str | None = Field(default=None, min_length=1, max_length=128)
    action: CommandAction
    parameters: dict[str, Any] = Field(default_factory=dict)
    ttl_sec: int = Field(default=60, ge=5, le=300)


class CommandOut(BaseModel):
    id: str
    device_id: str
    sequence: int
    action: str
    parameters: dict[str, Any]
    issued_at: str
    expires_at: str
    status: str
    result: dict[str, Any] | None
    acked_at: str | None

    @classmethod
    def from_command(cls, cmd: WearableCommand) -> CommandOut:
        return cls(
            id=cmd.id,
            device_id=cmd.device_id,
            sequence=cmd.sequence,
            action=cmd.action,
            parameters=cmd.parameters,
            issued_at=cmd.issued_at,
            expires_at=cmd.expires_at,
            status=cmd.status,
            result=cmd.result,
            acked_at=cmd.acked_at,
        )


class CommandListOut(BaseModel):
    commands: list[CommandOut]
    server_time_ms: int | None = None


class CommandAckIn(BaseModel):
    accepted: bool = True
    result: dict[str, Any] = Field(default_factory=dict)


class DeviceConfigPutIn(BaseModel):
    overrides: dict[str, Any] = Field(default_factory=dict)
    config: dict[str, Any] | None = None
    base_revision: int | None = Field(default=None, ge=1)
    note: str | None = Field(default=None, max_length=256)
    force_aggressive: bool = False


class DeviceConfigAckIn(BaseModel):
    revision: int | None = Field(default=None, ge=1)
    config_revision: int | None = Field(default=None, ge=1)
    ack_status: str | None = None
    status: str | None = None
    applied_config: dict[str, Any] | None = None
    detail: dict[str, Any] = Field(default_factory=dict)
    ack_detail: dict[str, Any] | None = None


class DeviceConfigRollbackIn(BaseModel):
    revision: int | None = Field(default=None, ge=1)
    target_revision: int | None = Field(default=None, ge=1)
    note: str | None = Field(default=None, max_length=256)


@router.get("/health", response_model=WearablesHealthResponse)
def wearables_health(
    ctx: Annotated[AuthContext, Depends(require_device)],
) -> WearablesHealthResponse:
    """Authenticated connectivity and device-identity check."""
    return WearablesHealthResponse(
        ok=True,
        user_id=ctx.user_id,
        device_id=ctx.device_id,
        server_time_ms=int(datetime.now(UTC).timestamp() * 1000),
    )


@router.put("/inventory")
def put_inventory(
    payload: InventoryIn,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> dict[str, Any]:
    """Store the calling device's latest app-level sensor/capability snapshot."""
    _guard_freeform_field_size(payload.inventory, label="inventory")
    return WearableInventoryRepo(db).upsert(
        device_id=ctx.device_id, user_id=ctx.user_id, inventory=payload.inventory
    )


@router.get("/inventory")
def get_inventory(
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    device_id: Annotated[str | None, Query(pattern=ID_PATH_PATTERN)] = None,
) -> dict[str, Any]:
    """Retrieve the latest stored capability snapshot for this or a user device."""
    target = device_id or ctx.device_id
    record = WearableInventoryRepo(db).get(target, ctx.user_id)
    if record is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="wearable inventory not found"
        )
    return record


@router.get("/sessions", response_model=SessionListOut)
def list_sessions(
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    from_at: Annotated[datetime | None, Query(alias="from")] = None,
    to_at: Annotated[datetime | None, Query(alias="to")] = None,
    status_filter: Annotated[SessionStatusFilter | None, Query(alias="status")] = None,
) -> SessionListOut:
    """List wearable capture sessions owned by the authenticated user.

    Pagination/filter params are additive: the bare ``?limit=`` call returns
    exactly the old shape (plus total/offset/limit metadata).
    """
    repo = WearableSessionRepo(db)
    from_iso = _iso_utc(from_at) if from_at is not None else None
    to_iso = _iso_utc(to_at) if to_at is not None else None
    sessions = repo.list(
        ctx.user_id,
        limit=limit,
        offset=offset,
        from_at=from_iso,
        to_at=to_iso,
        status=status_filter,
    )
    total = repo.count(
        ctx.user_id, from_at=from_iso, to_at=to_iso, status=status_filter
    )
    return SessionListOut(
        sessions=[SessionOut.from_session(s) for s in sessions],
        total=total,
        offset=offset,
        limit=limit,
    )


@router.post("/sessions", response_model=SessionOut)
def create_session(
    payload: SessionCreateIn,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> JSONResponse:
    """Idempotently register a wearable capture session manifest."""
    _guard_freeform_field_size(payload.manifest, label="manifest")
    if not SAFE_ID_RE.match(payload.id):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="invalid session_id",
        )
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    if (
        payload.anchor_utc_ms < _MIN_PLAUSIBLE_ANCHOR_UTC_MS
        or payload.anchor_utc_ms > now_ms + _MAX_FUTURE_SKEW_MS
    ):
        logger.warning(
            "wearable session %s registered with implausible anchor_utc_ms=%s (server_now_ms=%s)",
            payload.id,
            payload.anchor_utc_ms,
            now_ms,
        )
    try:
        session, created = WearableSessionRepo(db).create(
            session_id=payload.id,
            user_id=ctx.user_id,
            device_id=ctx.device_id,
            device_pseudonym=payload.device_pseudonym,
            schema_version=payload.schema_version,
            app_version=payload.app_version,
            firmware_fingerprint=payload.firmware_fingerprint,
            os_sdk=payload.os_sdk,
            profile=payload.profile,
            started_at=_iso_utc(payload.started_at),
            tz_offset_min=payload.tz_offset_min,
            anchor_utc_ms=payload.anchor_utc_ms,
            anchor_elapsed_ns=payload.anchor_elapsed_ns,
            streams=payload.streams,
            manifest=payload.manifest,
            battery_start=payload.battery_start,
        )
    except WearableNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except WearableConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc

    body = SessionOut.from_session(session).model_dump()
    return JSONResponse(
        status_code=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        content=body,
    )


@router.put("/sessions/{session_id}/chunks/{chunk_id}", response_model=ChunkUploadAck)
async def put_chunk(
    request: Request,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    store: Annotated[WearablesStore, Depends(_get_store)],
    session_id: Annotated[str, Path(pattern=ID_PATH_PATTERN)],
    chunk_id: Annotated[str, Path(pattern=ID_PATH_PATTERN)],
    x_potaeto_sha256: Annotated[str, Header()],
    x_potaeto_stream: Annotated[str, Header()],
    x_potaeto_sequence: Annotated[int, Header(ge=0)],
    x_potaeto_samples: Annotated[int, Header(ge=0)],
    x_potaeto_first_ns: Annotated[int | None, Header()] = None,
    x_potaeto_last_ns: Annotated[int | None, Header()] = None,
    x_potaeto_first_utc_ms: Annotated[int | None, Header(ge=0)] = None,
    x_potaeto_last_utc_ms: Annotated[int | None, Header(ge=0)] = None,
) -> JSONResponse:
    """Validate and store a compressed NDJSON chunk idempotently."""
    try:
        stream = validate_stream_name(x_potaeto_stream.strip())
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc

    session_repo = WearableSessionRepo(db)
    session = session_repo.get(session_id, ctx.user_id)
    if session is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="wearable session not found"
        )

    chunk_repo = WearableChunkRepo(db)
    normalized_sha = x_potaeto_sha256.strip().lower()

    # Fast-path idempotency / conflict check before reading/gunzipping huge bodies
    existing_by_id = chunk_repo.get(session_id, chunk_id, ctx.user_id)
    if existing_by_id is not None:
        if (
            existing_by_id.sha256 == normalized_sha
            and existing_by_id.stream == stream
            and existing_by_id.sequence == x_potaeto_sequence
        ):
            ack = ChunkUploadAck(
                duplicate=True, chunk=ChunkReceiptOut.from_chunk(existing_by_id)
            )
            return JSONResponse(status_code=status.HTTP_200_OK, content=ack.model_dump())
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="chunk id already exists with conflicting hash or sequence",
        )

    # /complete seals the session. The watch only completes once its local
    # backlog is empty, so a *new* chunk after that is a protocol error: reject
    # it before reading the body. Exact replays above stay idempotent because a
    # lost ack may make the watch retry a chunk that is already stored.
    if session.status in TERMINAL_SESSION_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="wearable session is sealed; late chunks are not accepted",
        )

    existing_by_seq = chunk_repo.get_by_stream_seq(
        session_id, stream, x_potaeto_sequence, ctx.user_id
    )
    if existing_by_seq is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="stream sequence already acknowledged under another chunk id",
        )

    body = await _read_body_capped(
        request,
        store.max_compressed_bytes,
        detail="compressed chunk exceeds maximum size",
    )
    try:
        stored = store.write_chunk(
            user_id=ctx.user_id,
            session_id=session_id,
            stream=stream,
            chunk_id=chunk_id,
            expected_sha256=normalized_sha,
            expected_samples=x_potaeto_samples,
            body=body,
        )
    except ChunkTooLargeError as exc:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE, detail=str(exc)
        ) from exc
    except (ChunkValidationError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc

    first_ns = (
        x_potaeto_first_ns if x_potaeto_first_ns is not None else stored.first_elapsed_ns
    )
    last_ns = (
        x_potaeto_last_ns if x_potaeto_last_ns is not None else stored.last_elapsed_ns
    )
    first_utc = (
        x_potaeto_first_utc_ms
        if x_potaeto_first_utc_ms is not None
        else stored.first_utc_ms
    )
    last_utc = (
        x_potaeto_last_utc_ms
        if x_potaeto_last_utc_ms is not None
        else stored.last_utc_ms
    )

    try:
        chunk_row, created = chunk_repo.add(
            session_id=session_id,
            chunk_id=chunk_id,
            user_id=ctx.user_id,
            stream=stream,
            sequence=x_potaeto_sequence,
            sample_count=stored.sample_count,
            byte_size=stored.compressed_bytes,
            uncompressed_bytes=stored.uncompressed_bytes,
            sha256=stored.sha256,
            first_elapsed_ns=first_ns,
            last_elapsed_ns=last_ns,
            first_utc_ms=first_utc,
            last_utc_ms=last_utc,
            rel_path=stored.rel_path,
        )
    except WearableNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except WearableConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc

    ack = ChunkUploadAck(
        duplicate=not created, chunk=ChunkReceiptOut.from_chunk(chunk_row)
    )
    return JSONResponse(
        status_code=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        content=ack.model_dump(),
    )


@router.post("/sessions/{session_id}/complete", response_model=SessionOut)
def complete_session(
    payload: SessionCompleteIn,
    request: Request,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    session_id: Annotated[str, Path(pattern=ID_PATH_PATTERN)],
) -> SessionOut:
    """Seal a wearable session and return it immediately.

    Analysis runs in the background (single-flight, as on the ``/analyze``
    202 path): the watch read timeout is far shorter than a multi-hour
    session's DSP, so blocking here only invites client retries that
    recompute. An idempotent re-complete whose chunk fingerprint still
    matches the cached summary schedules nothing.
    """
    _enforce_wearables_rate_limit(
        request, ctx, "complete", "rate_limit_wearables_complete_per_min", 10
    )
    try:
        session = WearableSessionRepo(db).complete(
            session_id=session_id,
            user_id=ctx.user_id,
            ended_at=_iso_utc(payload.ended_at),
            status=payload.status,
            observed=payload.observed,
            battery_end=payload.battery_end,
        )
    except WearableNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except WearableConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc

    store = _get_store(request)
    chunks = WearableChunkRepo(db).list(session_id, ctx.user_id)
    current_fingerprint = chunk_fingerprint(store.root_dir, chunks)
    cached = WearableAnalyticsRepo(db).get(session_id, ctx.user_id)
    if cached is None or cached.get("chunk_fingerprint") != current_fingerprint:
        trigger_background_analysis(
            db, store, session_id=session_id, user_id=ctx.user_id
        )

    return SessionOut.from_session(session, chunks)


@router.get("/sessions/{session_id}", response_model=SessionOut)
def get_session(
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    session_id: Annotated[str, Path(pattern=ID_PATH_PATTERN)],
) -> SessionOut:
    """Return session metadata and acknowledged chunk receipts (no file paths)."""
    session = WearableSessionRepo(db).get(session_id, ctx.user_id)
    if session is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="wearable session not found"
        )
    chunks = WearableChunkRepo(db).list(session_id, ctx.user_id)
    return SessionOut.from_session(session, chunks)


@router.post(
    "/commands",
    response_model=CommandOut,
    status_code=status.HTTP_201_CREATED,
)
def create_command(
    payload: CommandCreateIn,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> CommandOut:
    """Queue an allow-listed downlink actuator/prompt command for a paired watch."""
    target_device = payload.device_id or ctx.device_id
    try:
        cmd = WearableCommandRepo(db).enqueue(
            user_id=ctx.user_id,
            device_id=target_device,
            action=payload.action,
            parameters=payload.parameters,
            ttl_sec=payload.ttl_sec,
        )
    except WearableNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
    except sqlite3.IntegrityError as exc:
        # e.g. a database whose wearable_commands CHECK predates `set_config`;
        # surface a clean conflict instead of a 500 while migrations catch up.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="wearable command rejected by storage schema",
        ) from exc
    return CommandOut.from_command(cmd)


@router.get("/commands", response_model=CommandListOut)
def poll_commands(
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    after: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
) -> CommandListOut:
    """Poll unexpired pending commands for the calling wearable device."""
    cmds = WearableCommandRepo(db).poll_pending(
        device_id=ctx.device_id, user_id=ctx.user_id, after_sequence=after, limit=limit
    )
    return CommandListOut(
        commands=[CommandOut.from_command(c) for c in cmds],
        server_time_ms=int(datetime.now(UTC).timestamp() * 1000),
    )


@router.post("/commands/{command_id}/ack", response_model=CommandOut)
def ack_command(
    payload: CommandAckIn,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    command_id: Annotated[str, Path(pattern=ID_PATH_PATTERN)],
) -> CommandOut:
    """Acknowledge or reject an executed wearable command idempotently."""
    try:
        cmd = WearableCommandRepo(db).ack(
            command_id=command_id,
            device_id=ctx.device_id,
            user_id=ctx.user_id,
            accepted=payload.accepted,
            result=payload.result,
        )
    except WearableNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except WearableConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc
    return CommandOut.from_command(cmd)


def _config_http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, ConfigGuardrailError):
        return HTTPException(status_code=422, detail=str(exc))
    if isinstance(exc, WearableConflictError):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    if isinstance(exc, WearableNotFoundError):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
    )


@router.get("/config/spec")
def get_config_spec(
    ctx: Annotated[AuthContext, Depends(require_device)],
) -> dict[str, Any]:
    """Config spec metadata (types, bounds, defaults, scopes) for dashboards."""
    del ctx
    return {
        "config_schema": 1,
        "min_app_version_code": MIN_APP_VERSION_CODE,
        "spec": config_spec_dict(),
    }


@router.get("/config")
def get_watch_config(
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    since_revision: Annotated[int | None, Query(ge=0)] = None,
    app_version_code: Annotated[int | None, Query(ge=0)] = None,
) -> dict[str, Any]:
    """Desired config for the calling device, with unchanged short-circuit."""
    repo = WearableConfigRepo(db)
    try:
        effective = repo.get_effective(
            ctx.user_id, ctx.device_id, app_version_code=app_version_code
        )
    except (WearableNotFoundError, ConfigValidationError) as exc:
        raise _config_http_error(exc) from exc
    server_time_ms = int(datetime.now(UTC).timestamp() * 1000)
    version_capability_changed = False
    if app_version_code is not None:
        reported = repo.last_reported_app_version_code(
            user_id=ctx.user_id, device_id=ctx.device_id
        )
        reported_capable = reported is not None and reported >= MIN_APP_VERSION_CODE
        current_capable = app_version_code >= MIN_APP_VERSION_CODE
        version_capability_changed = reported_capable != current_capable
    if (
        since_revision is not None
        and since_revision == effective["desired_revision"]
        and not version_capability_changed
    ):
        return {
            "device_id": effective["device_id"],
            "unchanged": True,
            "config_revision": effective["config_revision"],
            "desired_revision": effective["desired_revision"],
            "applied_revision": effective["applied_revision"],
            "ack_status": effective["ack_status"],
            "config_schema": effective["config_schema"],
            "config_sha256": effective["config_sha256"],
            "min_app_version_code": effective["min_app_version_code"],
            "last_ack_at": effective["last_ack_at"],
            "updated_at": effective["updated_at"],
            "server_time_ms": server_time_ms,
        }
    return {**effective, "server_time_ms": server_time_ms}


@router.post("/config/ack")
def ack_watch_config(
    payload: DeviceConfigAckIn,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> dict[str, Any]:
    """Record the calling device's applied/pending_restart/rejected ack."""
    revision = payload.revision if payload.revision is not None else payload.config_revision
    if revision is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="revision (or config_revision) is required",
        )
    outcome = payload.ack_status or payload.status
    if payload.ack_status and payload.status and payload.ack_status != payload.status:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="ack_status and status disagree",
        )
    if outcome is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="ack_status (or status) is required",
        )
    repo = WearableConfigRepo(db)
    try:
        repo.ack(
            user_id=ctx.user_id,
            device_id=ctx.device_id,
            revision=revision,
            ack_status=outcome,
            applied_config=payload.applied_config,
            ack_detail=payload.ack_detail,
            detail=payload.detail,
        )
        return repo.get_effective(ctx.user_id, ctx.device_id)
    except (WearableNotFoundError, WearableConflictError, ConfigValidationError) as exc:
        raise _config_http_error(exc) from exc


@router.get("/devices/{device_id}/config")
def get_device_config(
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    device_id: Annotated[str, Path(pattern=ID_PATH_PATTERN)],
) -> dict[str, Any]:
    """Desired vs applied config state for one of the caller's devices."""
    try:
        effective = WearableConfigRepo(db).get_effective(ctx.user_id, device_id)
    except (WearableNotFoundError, ConfigValidationError) as exc:
        raise _config_http_error(exc) from exc
    return {**effective, "spec": config_spec_dict()}


@router.put("/devices/{device_id}/config")
def put_device_config(
    payload: DeviceConfigPutIn,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    device_id: Annotated[str, Path(pattern=ID_PATH_PATTERN)],
) -> dict[str, Any]:
    """Merge partial overrides into the desired config (optimistic revision).

    For devices whose determinable app version predates the generic config
    transport (< 4 or unknown), also enqueues the legacy ``set_config``
    subset as a wake-hint with a 300s TTL.
    """
    overrides: dict[str, Any] = dict(payload.config or {})
    overrides.update(payload.overrides)
    repo = WearableConfigRepo(db)
    try:
        repo.put(
            user_id=ctx.user_id,
            device_id=device_id,
            overrides=overrides,
            base_revision=payload.base_revision,
            source="api",
            note=payload.note,
            updated_by=ctx.user_id,
            force_aggressive=payload.force_aggressive,
        )
    except (
        WearableNotFoundError,
        WearableConflictError,
        ConfigValidationError,
    ) as exc:
        raise _config_http_error(exc) from exc

    legacy_enqueued = False
    legacy_command_id: str | None = None
    version_code = repo.last_reported_app_version_code(
        user_id=ctx.user_id, device_id=device_id
    )
    if version_code is None or version_code < MIN_APP_VERSION_CODE:
        subset = legacy_wake_hint_params(overrides)
        if subset:
            try:
                cmd = WearableCommandRepo(db).enqueue(
                    user_id=ctx.user_id,
                    device_id=device_id,
                    action="set_config",
                    parameters=subset,
                    ttl_sec=300,
                )
                legacy_enqueued = True
                legacy_command_id = cmd.id
            except (
                ValueError,
                WearableNotFoundError,
                WearableConflictError,
                sqlite3.IntegrityError,
            ) as exc:
                # Best-effort wake-hint: the desired-state PUT already landed.
                logger.warning(
                    "legacy set_config wake-hint enqueue failed for device %s: %s",
                    device_id,
                    exc,
                )

    effective = repo.get_effective(ctx.user_id, device_id)
    return {
        **effective,
        "legacy_wake_hint_enqueued": legacy_enqueued,
        "legacy_command_id": legacy_command_id,
    }


@router.get("/devices/{device_id}/config/history")
def get_device_config_history(
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    device_id: Annotated[str, Path(pattern=ID_PATH_PATTERN)],
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> dict[str, Any]:
    """Newest-first config revision history for one of the caller's devices."""
    try:
        entries = WearableConfigRepo(db).history(
            user_id=ctx.user_id, device_id=device_id, limit=limit
        )
    except WearableNotFoundError as exc:
        raise _config_http_error(exc) from exc
    return {
        "device_id": device_id,
        "history": [entry.to_dict() for entry in entries],
    }


@router.post("/devices/{device_id}/config/rollback")
def rollback_device_config(
    payload: DeviceConfigRollbackIn,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    device_id: Annotated[str, Path(pattern=ID_PATH_PATTERN)],
) -> dict[str, Any]:
    """Restore a historical config snapshot as a new desired revision."""
    revision = (
        payload.revision if payload.revision is not None else payload.target_revision
    )
    if revision is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="revision (or target_revision) is required",
        )
    repo = WearableConfigRepo(db)
    try:
        repo.rollback(
            user_id=ctx.user_id,
            device_id=device_id,
            revision=revision,
            note=payload.note,
            updated_by=ctx.user_id,
        )
        return repo.get_effective(ctx.user_id, device_id)
    except (
        WearableNotFoundError,
        WearableConflictError,
        ConfigValidationError,
    ) as exc:
        raise _config_http_error(exc) from exc


def _resolve_daily_tz(tz: str | None, reference: date) -> str | None:
    if not tz:
        return None
    try:
        return offset_tz_name_for_query(tz, reference=reference)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc


@router.get("/daily")
def get_wearable_daily(
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    from_date: Annotated[date | None, Query(alias="from")] = None,
    to_date: Annotated[date | None, Query(alias="to")] = None,
    tz: Annotated[str | None, Query()] = None,
    tz_name: Annotated[str | None, Query()] = None,
) -> dict[str, Any]:
    """Per-day wearable rollups over a local-date range (movement-summary shape).

    Defaults to the last 30 days ending today (UTC). ``tz`` accepts an offset
    (``UTC+05:30``) or an IANA zone (resolved to its offset tz_name; sessions
    store fixed offsets, see ``app.modules.wearables.rollups``).
    """
    from app.modules.wearables.repo import WearableDailyRollupRepo

    end = to_date or datetime.now(UTC).date()
    start = from_date or (end - timedelta(days=29))
    if start > end:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="from date is after to date"
        )
    if (end - start).days > 366:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="date range exceeds maximum span of 366 days",
        )
    tz = tz or tz_name
    tz_name = _resolve_daily_tz(tz, end)
    rows = WearableDailyRollupRepo(db).list_range(
        ctx.user_id, start.isoformat(), end.isoformat(), tz_name
    )
    days = []
    for row in rows:
        day = {
            k: v
            for k, v in row.items()
            if k not in ("user_id", "device_ids_json", "body_json")
        }
        day["date"] = row["local_date"]
        days.append(day)
    return {
        "from_date": start.isoformat(),
        "to_date": end.isoformat(),
        "tz": tz_name,
        "days": days,
    }


@router.get("/trends")
def get_wearable_trends(
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    metric: Annotated[TrendMetric, Query()] = "hrv_rmssd_ms",
    weeks: Annotated[int, Query(ge=1, le=104)] = 12,
    tz: Annotated[str | None, Query()] = None,
    tz_name: Annotated[str | None, Query()] = None,
) -> dict[str, Any]:
    """Daily series for one metric over the last ``weeks`` weeks (oldest first).

    Missing days are included with ``value: null``. ``hrv_rmssd_ms`` values
    are the pooled daily rollups, never averages of per-burst RMSSDs.
    """
    from app.modules.wearables.repo import WearableDailyRollupRepo

    today_utc = datetime.now(UTC).date()
    tz_name = _resolve_daily_tz(tz or tz_name, today_utc)
    if tz_name:
        sign = -1 if tz_name[3] == "-" else 1
        off_h, off_m = tz_name[4:6], tz_name[7:9]
        offset_min = sign * (int(off_h) * 60 + int(off_m))
        end = (datetime.now(UTC) + timedelta(minutes=offset_min)).date()
    else:
        end = today_utc
    total_days = weeks * 7
    start = end - timedelta(days=total_days - 1)
    rows = WearableDailyRollupRepo(db).list_range(
        ctx.user_id, start.isoformat(), end.isoformat(), tz_name
    )
    by_date: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_date.setdefault(row["local_date"], []).append(row)
    days: list[dict[str, Any]] = []
    for i in range(total_days):
        d = (start + timedelta(days=i)).isoformat()
        candidates = by_date.get(d, [])
        value = None
        if len(candidates) == 1:
            value = candidates[0].get(metric)
        elif candidates:
            vals = [c.get(metric) for c in candidates if c.get(metric) is not None]
            if vals:
                value = sum(vals) if metric == "steps_delta" else vals[0]
        days.append({"date": d, "value": value})
    return {
        "metric": metric,
        "from_date": start.isoformat(),
        "to_date": end.isoformat(),
        "tz": tz_name,
        "weeks": weeks,
        "days": days,
        "series": days,
    }


def _parse_series_time(value: str, label: str) -> datetime:
    """Parse a series bound: ISO-8601 datetime or epoch seconds/milliseconds.

    The telemetry history API speaks epoch seconds; the wearables series
    contract speaks ISO ``from``/``to``. Accepting both keeps either client
    shape working (values above ~1e12 read as milliseconds).
    """
    candidate = value.strip()
    try:
        numeric = float(candidate)
    except ValueError:
        numeric = None
    if numeric is not None:
        seconds = numeric / 1000.0 if abs(numeric) > 1e12 else numeric
        try:
            return datetime.fromtimestamp(seconds, tz=UTC)
        except (OverflowError, ValueError, OSError) as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"invalid {label} time: {value!r}",
            ) from exc
    try:
        parsed = datetime.fromisoformat(candidate)
    except (ValueError, OverflowError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"invalid {label} time: {value!r}",
        ) from exc
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


@router.get("/series")
def get_wearable_series(
    request: Request,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    stream: Annotated[SeriesStream, Query()],
    from_raw: Annotated[str, Query(alias="from")],
    to_raw: Annotated[str, Query(alias="to")],
    bucket_s: Annotated[int | None, Query(ge=1)] = None,
    bucket: Annotated[int | None, Query(ge=1)] = None,
    max_points: Annotated[int, Query(ge=1, le=2000)] = 2000,
) -> dict[str, Any]:
    """Bucketed multi-session time series (telemetry-query shape).

    Reads raw chunk files via a streaming scan limited to sessions
    overlapping the range (stored per-session series are single-session and
    capped, so they cannot serve multi-day ranges); see
    ``app.modules.wearables.rollups.query_series`` for the cost note. The bucket
    widens so at most ``max_points`` points are returned.
    """
    _enforce_wearables_rate_limit(
        request, ctx, "analysis", "rate_limit_wearables_analysis_per_min", 30
    )
    store = _get_store(request)
    from_dt = _parse_series_time(from_raw, "from")
    to_dt = _parse_series_time(to_raw, "to")
    try:
        return query_series(
            db,
            store,
            user_id=ctx.user_id,
            stream=stream,
            from_dt=from_dt,
            to_dt=to_dt,
            bucket_s=bucket_s if bucket_s is not None else bucket,
            max_points=max_points,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc


@router.get("/overview")
def wearables_overview(
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> dict[str, Any]:
    """Combined dashboard view: inventories, sessions, DSP analytics, command log, audio clips."""
    inventories = WearableInventoryRepo(db).list_for_user(ctx.user_id)
    sessions = [SessionOut.from_session(s).model_dump() for s in WearableSessionRepo(db).list(ctx.user_id, limit=30)]
    analytics_by_id = {
        a["session_id"]: a for a in WearableAnalyticsRepo(db).list_for_user(ctx.user_id, limit=50)
    }
    chunk_counts = {
        row["session_id"]: int(row["n"])
        for row in db.execute(
            "SELECT session_id, COUNT(*) AS n FROM wearable_chunks "
            "WHERE user_id = ? GROUP BY session_id",
            (ctx.user_id,),
        ).fetchall()
    }
    for s in sessions:
        cached = analytics_by_id.get(s["id"])
        # Only serve analytics computed from the current chunk set; a stale
        # summary must never leak into the dashboard after new chunks arrive.
        if cached is not None and cached.get("chunk_count") == chunk_counts.get(s["id"], 0):
            s["analytics"] = cached
        else:
            s["analytics"] = None
    commands = [
        CommandOut.from_command(c).model_dump()
        for c in WearableCommandRepo(db).list_history(user_id=ctx.user_id, limit=30)
    ]
    clips = WearableAudioRepo(db).list_for_user(ctx.user_id, limit=20)
    dev_rows = db.execute(
        "SELECT id, name, last_seen, created_at FROM devices "
        "WHERE user_id = ? AND revoked_at IS NULL ORDER BY created_at DESC",
        (ctx.user_id,),
    ).fetchall()
    # Only auto-seed config rows for devices with actual wearable activity so
    # unrelated API devices (journal/papers/QA tokens) do not pollute
    # wearable_device_configs with permanently pending rows.
    wearable_device_ids = {
        str(row["device_id"])
        for row in db.execute(
            "SELECT device_id FROM wearable_inventories WHERE user_id = ? "
            "UNION SELECT device_id FROM wearable_sessions WHERE user_id = ? "
            "UNION SELECT device_id FROM wearable_commands WHERE user_id = ? "
            "UNION SELECT device_id FROM wearable_device_configs WHERE user_id = ?",
            (ctx.user_id, ctx.user_id, ctx.user_id, ctx.user_id),
        ).fetchall()
    }
    config_repo = WearableConfigRepo(db)
    for dev_row in dev_rows:
        if str(dev_row["id"]) in wearable_device_ids:
            config_repo.ensure_seeded(user_id=ctx.user_id, device_id=dev_row["id"])
    device_configs = config_repo.list_statuses(ctx.user_id)
    return {
        "devices": [dict(r) for r in dev_rows],
        "device_configs": device_configs,
        "inventories": inventories,
        "sessions": sessions,
        "commands": commands,
        "audio_clips": clips,
    }


@router.post("/sessions/{session_id}/analyze")
def analyze_session_now(
    request: Request,
    background_tasks: BackgroundTasks,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    session_id: Annotated[str, Path(pattern=ID_PATH_PATTERN)],
) -> JSONResponse:
    """Recompute server DSP analytics for a session (used after periodic syncs).

    Async single-flight: when a compute is needed this returns
    ``202 {status: "pending"}`` and runs it on a background thread (see
    ``app.modules.wearables.rollups.trigger_background_analysis``); concurrent calls
    for the same session coalesce onto the one running compute. When the
    cached summary already matches the current chunk fingerprint and nothing
    is pending, the cached summary is returned with 200 instead.
    """
    _enforce_wearables_rate_limit(
        request, ctx, "analyze", "rate_limit_wearables_analyze_per_min", 10
    )
    store = _get_store(request)
    session = WearableSessionRepo(db).get(session_id, ctx.user_id)
    if session is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="wearable session not found"
        )
    chunk_rows = WearableChunkRepo(db).list(session_id, ctx.user_id)
    current_fingerprint = chunk_fingerprint(store.root_dir, chunk_rows)
    cached = WearableAnalyticsRepo(db).get(session_id, ctx.user_id)
    pending = is_analysis_pending(db, session_id=session_id, user_id=ctx.user_id)
    if (
        cached is not None
        and cached.get("chunk_fingerprint") == current_fingerprint
        and not pending
    ):
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={**cached, "stale": False, "pending": False},
        )
    # Response first (202), compute after in the threadpool; the guarded
    # runner coalesces concurrent schedules onto one compute.
    background_tasks.add_task(
        run_background_analysis, db, store, session_id=session_id, user_id=ctx.user_id
    )
    return JSONResponse(
        status_code=status.HTTP_202_ACCEPTED,
        content={
            "session_id": session_id,
            "status": "pending",
            "pending": True,
            "stale": cached is None
            or cached.get("chunk_fingerprint") != current_fingerprint,
        },
    )


@router.get("/sessions/{session_id}/analysis")
def get_session_analysis(
    request: Request,
    background_tasks: BackgroundTasks,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    session_id: Annotated[str, Path(pattern=ID_PATH_PATTERN)],
) -> dict[str, Any]:
    """Return derived DSP metrics and downsampled series for a wearable session.

    Cache semantics: a fresh cached summary is served as-is. A stale cached
    summary (chunk fingerprint changed, or a recompute is pending) is served
    immediately with ``stale: true, pending: true`` while a background
    recompute runs — GET never blocks on a re-analysis the caller already
    has data for. Only when no summary exists at all is the compute run
    synchronously under the single-flight lock (first-view latency).
    """
    _enforce_wearables_rate_limit(
        request, ctx, "analysis", "rate_limit_wearables_analysis_per_min", 30
    )
    session = WearableSessionRepo(db).get(session_id, ctx.user_id)
    if session is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="wearable session not found"
        )
    store = _get_store(request)
    chunk_rows = WearableChunkRepo(db).list(session_id, ctx.user_id)
    current_fingerprint = chunk_fingerprint(store.root_dir, chunk_rows)
    cached = WearableAnalyticsRepo(db).get(session_id, ctx.user_id)
    pending = is_analysis_pending(db, session_id=session_id, user_id=ctx.user_id)
    if cached is not None and cached.get("chunk_fingerprint") == current_fingerprint and not pending:
        return {**cached, "stale": False, "pending": False}
    if cached is not None:
        background_tasks.add_task(
            run_background_analysis,
            db,
            store,
            session_id=session_id,
            user_id=ctx.user_id,
        )
        return {**cached, "stale": True, "pending": True}
    computed = run_analysis_sync(db, store, session_id=session_id, user_id=ctx.user_id)
    if computed is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="wearable session not found"
        )
    return {**computed, "stale": False, "pending": False}


@router.get("/commands/history", response_model=CommandListOut)
def command_history(
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    device_id: Annotated[str | None, Query(pattern=ID_PATH_PATTERN)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
) -> CommandListOut:
    """List recent commands and watch responses for dashboard display."""
    cmds = WearableCommandRepo(db).list_history(
        user_id=ctx.user_id, device_id=device_id, limit=limit
    )
    return CommandListOut(
        commands=[CommandOut.from_command(c) for c in cmds],
        server_time_ms=int(datetime.now(UTC).timestamp() * 1000),
    )


@router.post("/pair-code")
def create_watch_pair_code(
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> dict[str, Any]:
    """Mint a short-lived one-time pairing code for the watch from a paired web session."""
    code = PairingService(db).create_code(ctx.user_id)
    return {"code": code, "expires_sec": 300}


@router.post("/audio", status_code=status.HTTP_201_CREATED)
async def upload_audio_clip(
    request: Request,
    background_tasks: BackgroundTasks,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    clip_id: Annotated[str, Query(pattern=ID_PATH_PATTERN)],
    session_id: Annotated[str | None, Query(pattern=ID_PATH_PATTERN)] = None,
    duration_ms: Annotated[int, Query(ge=1, le=MAX_ACCEPTED_AUDIO_DURATION_MS)] = 1000,
    sample_rate: Annotated[int, Query(ge=8_000, le=48_000)] = 16_000,
    chain_id: Annotated[str | None, Query(pattern=ID_PATH_PATTERN)] = None,
    part_index: Annotated[int, Query(ge=0, le=100)] = 0,
    is_final: Annotated[bool, Query()] = True,
    captured_utc_ms: Annotated[int | None, Query(ge=0)] = None,
    clock_source: Annotated[str | None, Query(max_length=32)] = None,
    x_potaeto_sha256: Annotated[str, Header(alias="X-Potaeto-SHA256")] = ...,
) -> JSONResponse:
    """Store an opt-in watch voice-note WAV clip and transcribe it in the background.

    Supports up to 120-second chained segments (1 s wall-clock tolerance on the
    query bound) with ``chain_id``/``part_index``/``is_final`` and capture clock
    provenance; a newly created clip enqueues asynchronous Whisper
    transcription into the Notes section.
    """
    if session_id is not None:
        session = WearableSessionRepo(db).get(session_id, ctx.user_id)
        if session is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="wearable session not found",
            )

    audio_repo = WearableAudioRepo(db)
    normalized_sha = x_potaeto_sha256.strip().lower()
    try:
        # Reject foreign ids and conflicting replays before writing any bytes.
        existing = audio_repo.check_upload(
            clip_id=clip_id, user_id=ctx.user_id, sha256=normalized_sha
        )
    except WearableConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc
    if existing is not None:
        return JSONResponse(status_code=status.HTTP_200_OK, content=existing)

    store = _get_store(request)
    body = await _read_body_capped(
        request,
        store.max_compressed_bytes,
        detail="audio clip exceeds maximum size",
    )
    try:
        rel_path, actual_sha = store.write_audio_clip(
            user_id=ctx.user_id,
            clip_id=clip_id,
            expected_sha256=normalized_sha,
            body=body,
        )
    except ChunkTooLargeError as exc:
        raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail=str(exc)) from exc
    except (ChunkValidationError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    try:
        clip, created = audio_repo.add(
            clip_id=clip_id,
            user_id=ctx.user_id,
            device_id=ctx.device_id,
            session_id=session_id,
            duration_ms=duration_ms,
            sample_rate=sample_rate,
            byte_size=len(body),
            sha256=actual_sha,
            rel_path=rel_path,
            chain_id=chain_id,
            part_index=part_index,
            is_final=is_final,
            captured_utc_ms=captured_utc_ms,
            clock_source=clock_source,
        )
    except WearableNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except WearableConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc
    if created:
        background_tasks.add_task(
            run_background_audio_transcription,
            db,
            store,
            clip_id=clip_id,
            user_id=ctx.user_id,
            stt_factory=getattr(
                request.app.state, "wearables_stt_factory", None
            ),
        )
    return JSONResponse(
        status_code=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        content=clip,
    )


@router.get("/audio")
def list_audio_clips(
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> dict[str, Any]:
    return {"clips": WearableAudioRepo(db).list_for_user(ctx.user_id)}


@router.get("/audio/{clip_id}.wav")
def download_audio_clip(
    request: Request,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    clip_id: Annotated[str, Path(pattern=ID_PATH_PATTERN)],
) -> Response:
    rec = WearableAudioRepo(db).get(clip_id, ctx.user_id)
    if rec is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="audio clip not found")
    path = (_get_store(request).root_dir / rec["rel_path"]).resolve()
    if not path.is_file() or not path.is_relative_to(_get_store(request).root_dir.resolve()):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="audio file missing")
    return Response(content=path.read_bytes(), media_type="audio/wav")
