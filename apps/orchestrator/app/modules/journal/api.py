"""Self Journal ingest/read endpoints at ``/v1/journal``.

Per-segment uploads are streamed to a ``.part`` file (1 MiB chunks),
SHA-256 verified, atomically renamed into the journal tree, and only
then recorded and ACKed (spec §6.3). Every entry read/write is scoped
to the authenticated device's user: a foreign id is indistinguishable
from a missing one (404), mirroring the movement router. Below the
500 MB disk reserve (``JournalSettings.DISK_RESERVE_BYTES``) new
segments are rejected with 507 before any byte is written.

The calendar (``.ics``) feed is the sole unauthenticated route: calendar
clients cannot send auth headers, so it carries a revocable capability
token whose SHA-256 hash — never the raw token — is stored in settings.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
import secrets
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path as FilePath
from typing import Annotated, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Path,
    Query,
    Request,
)
from fastapi import status as http_status
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from app.modules.library import ticket_signer
from app.auth.dependencies import AuthContext, get_db, require_device
from app.modules.journal.repo import JournalRepo
from app.modules.journal.crisis_resources import RESOURCES_TEXT
from app.modules.journal.reminders import sync_journal_missed_day_job, sync_journal_reminder_job
from app.modules.journal.settings import JournalSettings
from app.modules.journal.storage import JournalPaths, resolve_journal_paths
from app.modules.library import MediaTicketError
from app.modules.library import local_media_response

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/journal", tags=["journal"])

#: Settings key holding only the SHA-256 hash of the calendar token.
ICS_TOKEN_KEY = "ics_token_hash"
#: Reminder time used until the user configures one (spec §9 default).
DEFAULT_REMINDER_TIME = "21:30"
_CHUNK_SIZE = 1024 * 1024
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_REMINDER_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)$", re.IGNORECASE)
_EXT_BY_CONTENT_TYPE = {
    "video/webm": "webm",
    "audio/webm": "webm",
    "video/mp4": "mp4",
    "audio/mp4": "m4a",
    "video/quicktime": "mov",
    "video/x-m4v": "m4v",
    "video/ogg": "ogv",
    "audio/ogg": "ogg",
}
_MEDIA_TYPE_BY_EXT = {
    "webm": "video/webm",
    "mp4": "video/mp4",
    "mov": "video/quicktime",
    "m4v": "video/mp4",
    "ogv": "video/ogg",
    "mkv": "video/x-matroska",
    "m4a": "audio/mp4",
    "mp3": "audio/mpeg",
    "ogg": "audio/ogg",
    "opus": "audio/ogg",
    "wav": "audio/wav",
}


def _not_found() -> HTTPException:
    return HTTPException(
        status_code=http_status.HTTP_404_NOT_FOUND,
        detail="journal entry not found",
    )


def _bad_request(exc: ValueError) -> HTTPException:
    return HTTPException(status_code=http_status.HTTP_400_BAD_REQUEST, detail=str(exc))


def _journal_paths(request: Request) -> JournalPaths:
    """Resolve the journal tree for this app (injectable for tests)."""
    injected = getattr(request.app.state, "journal_paths", None)
    settings = getattr(request.app.state, "settings", None)
    paths = resolve_journal_paths(settings, state_injected=injected)
    if injected is None:
        db_path = str(getattr(settings, "db_path", "") or "")
        if db_path == ":memory:" or "mode=memory" in db_path:
            # Cache the scratch tree so later requests reuse the same root.
            request.app.state.journal_paths = paths
    return paths


def _entry_repr(
    entry: dict[str, Any],
    *,
    duplicate: bool | None = None,
    detail: bool = False,
    segments: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    body = dict(entry)
    body.setdefault("entry_id", body.get("id"))
    if duplicate is not None:
        body["duplicate"] = duplicate
    if detail:
        # Detail-only segment durations: segments are sealed 30 s pieces
        # except the last, whose length is the entry duration minus the
        # sealed prefix (clamped at 0). Audio-only follows the same rule.
        if segments is not None:
            seqs: list[int] = []
            for index, segment in enumerate(segments):
                try:
                    seqs.append(int(segment.get("seq", index)))
                except (TypeError, ValueError, AttributeError):
                    seqs.append(index)
            seqs.sort()
        elif isinstance(entry.get("segments"), list):
            seqs = list(range(len(entry["segments"])))
        else:
            try:
                count = int(entry.get("segment_count") or 0)
            except (TypeError, ValueError):
                count = 0
            seqs = list(range(max(0, count)))
        try:
            duration = float(entry.get("duration_sec") or 0)
        except (TypeError, ValueError):
            duration = 0.0
        total = len(seqs)
        body["segments"] = [
            {
                "seq": seq,
                "duration_sec": (
                    30
                    if index < total - 1
                    else max(0.0, duration - 30 * (total - 1))
                ),
            }
            for index, seq in enumerate(seqs)
        ]
        if entry.get("crisis_flag"):
            body["crisis_resources"] = RESOURCES_TEXT
    return body


def _require_entry(repo: JournalRepo, user_id: str, entry_id: str) -> dict[str, Any]:
    entry = repo.get_entry(user_id, entry_id)
    if entry is None or entry.get("deleted_at") or entry.get("state") == "deleted":
        raise _not_found()
    return entry


def _default_timezone(request: Request) -> str:
    settings = getattr(request.app.state, "settings", None)
    candidate = str(getattr(settings, "user_tz", "") or "").strip()
    if candidate:
        try:
            ZoneInfo(candidate)
        except (ZoneInfoNotFoundError, ValueError):
            return "UTC"
        return candidate
    return "UTC"


def _settings_view(repo: JournalRepo, user_id: str, request: Request) -> dict[str, str]:
    stored = repo.get_settings(user_id)
    values = stored if isinstance(stored, dict) else {}
    return {
        "reminder_time": str(values.get("reminder_time") or DEFAULT_REMINDER_TIME),
        "timezone": str(values.get("timezone") or _default_timezone(request)),
    }


def _ext_for_content_type(content_type: str | None) -> str:
    base = (content_type or "").split(";", 1)[0].strip().lower()
    return _EXT_BY_CONTENT_TYPE.get(base, "webm")


def _parse_content_range(value: str) -> tuple[int, int, int | None]:
    match = _CONTENT_RANGE_RE.match(value.strip())
    if match is None:
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail=f"invalid Content-Range header: {value!r}",
        )
    start = int(match.group(1))
    end = int(match.group(2))
    total = None if match.group(3) == "*" else int(match.group(3))
    if end < start or (total is not None and (end >= total or total <= 0)):
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail=f"invalid Content-Range header: {value!r}",
        )
    return start, end, total


def _hash_file(path: FilePath) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(_CHUNK_SIZE)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def _purge_entry_files(
    paths: JournalPaths, entry: dict[str, Any], segments: list[dict[str, Any]]
) -> None:
    """Best-effort filesystem purge after the DB delete has committed."""
    entry_id = str(entry.get("id") or "")
    for segment in segments:
        rel = segment.get("path")
        if rel:
            try:
                paths.managed_path(str(rel)).unlink(missing_ok=True)
            except (OSError, ValueError):
                logger.warning("journal: could not purge segment file for %s", entry_id)
    for resolve in (paths.audio_path, paths.thumb_path):
        try:
            resolve(entry_id).unlink(missing_ok=True)
        except (OSError, ValueError):
            logger.warning("journal: could not purge media file for %s", entry_id)
    try:
        entry_dir = paths.entry_video_dir(entry_id, str(entry.get("captured_at") or ""))
    except ValueError:
        return
    try:
        if entry_dir.exists():
            shutil.rmtree(entry_dir, ignore_errors=True)
    except OSError:
        logger.warning("journal: could not purge entry dir for %s", entry_id)


class SessionCreateIn(BaseModel):
    """Envelope opened before any segment is uploaded."""

    entry_id: str | None = None
    device_id: str
    session_id: str
    captured_at: str | None = None
    tz_offset_min: int = 0
    modality: str = "video"
    prompt_id: str | None = None
    prompt_text: str | None = None
    energy_1_10: int | None = None
    mood_1_5: int | None = None


class CompleteIn(BaseModel):
    """Declare the manifest complete; sent after every segment ACKs."""

    duration_sec: float = 0.0
    segment_count: int
    manifest_sha256: str | None = None


class BubbleIn(BaseModel):
    category: str = ""
    text: str = ""
    engaged: bool = False
    pinned: bool = False
    shown_at: str | None = None


class LiveBubblesIn(BaseModel):
    bubbles: list[BubbleIn] = Field(default_factory=list)


class SettingsIn(BaseModel):
    reminder_time: str | None = None
    timezone: str | None = None


class PriorBubbleIn(BaseModel):
    category: str = ""
    text: str = ""
    engaged: bool = False


class LiveBubbleIn(BaseModel):
    """Live-helper bubble request (spec §7.1); ``user_id`` is never trusted."""

    session_id: str = ""
    user_id: str | None = None
    transcript_tail: str = ""
    bubbles: list[PriorBubbleIn] = Field(default_factory=list)
    muted_categories: list[str] = Field(default_factory=list)


@router.post("/sessions")
def create_session(
    payload: SessionCreateIn,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> JSONResponse:
    """Create the server entry idempotently on (device, session)."""
    repo = JournalRepo(db)
    data: dict[str, Any] = {
        key: value for key, value in payload.model_dump().items() if value is not None
    }
    # A replay is the same (device_id, session_id) the repo made unique.
    for row in repo.list_entries(ctx.user_id, limit=500):
        if (
            row["device_id"] == payload.device_id
            and row["session_id"] == payload.session_id
        ):
            return JSONResponse(
                status_code=http_status.HTTP_200_OK,
                content=_entry_repr(row, duplicate=True),
            )
    if payload.entry_id:
        by_id = repo.get_entry(ctx.user_id, payload.entry_id)
        if by_id is not None:
            if (
                by_id["device_id"] == payload.device_id
                and by_id["session_id"] == payload.session_id
            ):
                return JSONResponse(
                    status_code=http_status.HTTP_200_OK,
                    content=_entry_repr(by_id, duplicate=True),
                )
            raise HTTPException(
                status_code=http_status.HTTP_409_CONFLICT,
                detail="entry_id already in use",
            )
    try:
        entry = repo.create_entry(ctx.user_id, data)
    except LookupError as exc:
        raise _not_found() from exc
    except ValueError as exc:
        raise _bad_request(exc) from exc
    except sqlite3.IntegrityError as exc:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc
    return JSONResponse(
        status_code=http_status.HTTP_201_CREATED,
        content=_entry_repr(entry, duplicate=False),
    )


@router.get("/sessions")
def list_sessions(
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    limit: int = Query(default=50, ge=1, le=500),
    before_id: str | None = Query(default=None),
) -> dict[str, Any]:
    """List entries newest first; ``backup_verified_at`` is the clear signal."""
    repo = JournalRepo(db)
    if before_id is not None and repo.get_entry(ctx.user_id, before_id) is None:
        raise _not_found()
    rows = repo.list_entries(ctx.user_id, before_id=before_id, limit=limit)
    return {
        "sessions": [_entry_repr(row) for row in rows],
        "count": len(rows),
    }


@router.get("/sessions/{entry_id}")
def get_session(
    entry_id: str,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> dict[str, Any]:
    """Fetch one entry; a foreign or deleted id reads as missing."""
    repo = JournalRepo(db)
    entry = _require_entry(repo, ctx.user_id, entry_id)
    segments = repo.list_segments(entry_id, user_id=ctx.user_id)
    return _entry_repr(entry, detail=True, segments=segments)


@router.head("/sessions/{entry_id}/segments/{seq}")
def head_segment(
    entry_id: str,
    seq: Annotated[int, Path(ge=0)],
    request: Request,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> Response:
    """Probe one segment: headers only, never a body (Ruling 4).

    200 carries ``x-stored-bytes``/``x-sha256`` for a sealed segment;
    absent (or foreign/deleted) is 404 with ``x-stored-bytes: 0``. An
    unsealed ``.part`` (e.g. left by a crash before rename/record) is
    also 404/0: only sealed+recorded segments count as stored, so a
    client can never treat unverified bytes as ACKed.
    """
    repo = JournalRepo(db)
    entry = repo.get_entry(ctx.user_id, entry_id)
    if entry is None or entry.get("deleted_at") or entry.get("state") == "deleted":
        return Response(status_code=404, headers={"x-stored-bytes": "0"})
    try:
        segment = repo.get_segment(entry_id, seq, user_id=ctx.user_id)
    except LookupError:
        segment = None
    if segment is not None:
        return Response(
            status_code=200,
            headers={
                "x-stored-bytes": str(int(segment["nbytes"])),
                "x-sha256": str(segment["sha256"]),
            },
        )
    return Response(status_code=404, headers={"x-stored-bytes": "0"})


@router.put("/sessions/{entry_id}/segments/{seq}")
async def put_segment(
    entry_id: str,
    seq: Annotated[int, Path(ge=0)],
    request: Request,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    x_segment_id: Annotated[str | None, Header(alias="X-Segment-Id")] = None,
    x_sha256: Annotated[str | None, Header(alias="X-Sha256")] = None,
    content_range: Annotated[str | None, Header(alias="Content-Range")] = None,
) -> dict[str, Any]:
    """Stream, verify, rename, then record and ACK one sealed segment.

    ``stored_bytes`` in the ACK is this segment's size (the uploader
    treats a 2xx that does not advance by exactly the blob size as a
    protocol error). A re-uploaded identical hash ACKs ``duplicate``.
    """
    repo = JournalRepo(db)
    entry = _require_entry(repo, ctx.user_id, entry_id)
    paths = _journal_paths(request)
    if paths.free_bytes() < JournalSettings.DISK_RESERVE_BYTES:
        raise HTTPException(
            status_code=http_status.HTTP_507_INSUFFICIENT_STORAGE,
            detail="insufficient storage: journal disk reserve reached",
        )
    sha_header = (x_sha256 or "").strip().lower()
    if not sha_header:
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail="X-Sha256 header is required",
        )
    if _SHA256_RE.match(sha_header) is None:
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail="X-Sha256 must be a 64-character hex digest",
        )
    segment_id = (x_segment_id or "").strip() or (
        f"{entry['device_id']}:{entry['session_id']}:{seq}"
    )
    ext = _ext_for_content_type(request.headers.get("content-type"))
    try:
        sealed_path = paths.segment_path(entry_id, entry["captured_at"], seq, ext)
        part_path = paths.part_path(entry_id, entry["captured_at"], seq, ext)
    except ValueError as exc:
        raise _bad_request(exc) from exc

    range_start = range_end = None
    range_total: int | None = None
    is_partial = False
    if content_range:
        range_start, range_end, range_total = _parse_content_range(content_range)
        expected_len = range_end - range_start + 1
        declared = request.headers.get("content-length")
        if declared is not None:
            try:
                if int(declared) != expected_len:
                    raise HTTPException(
                        status_code=http_status.HTTP_400_BAD_REQUEST,
                        detail="Content-Range length does not match content-length",
                    )
            except ValueError:
                pass
        is_partial = range_start > 0 or (
            range_total is not None and range_end < range_total - 1
        )

    part_path.parent.mkdir(parents=True, exist_ok=True)
    hasher = hashlib.sha256()
    received = 0
    if (
        is_partial
        and range_start
        and (not part_path.exists() or part_path.stat().st_size != range_start)
    ):
        have = part_path.stat().st_size if part_path.exists() else 0
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail=f"resume offset mismatch: server holds {have} bytes",
        )
    mode = "ab" if is_partial and range_start else "wb"
    try:
        with part_path.open(mode) as out:
            async for chunk in request.stream():
                if not chunk:
                    continue
                received += len(chunk)
                if not is_partial:
                    hasher.update(chunk)
                out.write(chunk)
            out.flush()
            os.fsync(out.fileno())
    except OSError:
        part_path.unlink(missing_ok=True)
        raise HTTPException(
            status_code=http_status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="could not store segment upload",
        ) from None

    if range_start is not None and range_end is not None:
        expected_len = range_end - range_start + 1
        if received != expected_len:
            if is_partial and range_start:
                with part_path.open("r+b") as fh:
                    fh.truncate(range_start)
            else:
                part_path.unlink(missing_ok=True)
            raise HTTPException(
                status_code=http_status.HTTP_400_BAD_REQUEST,
                detail="Content-Range length does not match received bytes",
            )

    if (
        is_partial
        and range_total is not None
        and range_end is not None
        and range_end < range_total - 1
    ):
        return {
            "segment_id": segment_id,
            "seq": seq,
            "sha256": sha_header,
            "stored_bytes": int(part_path.stat().st_size),
            "duplicate": False,
            "complete": False,
        }

    body_len = int(part_path.stat().st_size)
    computed = _hash_file(part_path) if is_partial else hasher.hexdigest()
    if computed != sha_header:
        part_path.unlink(missing_ok=True)
        raise HTTPException(status_code=422, detail="sha256 mismatch: segment rejected")

    segments = repo.list_segments(entry_id, user_id=ctx.user_id)
    if any(str(s["sha256"]).lower() == sha_header for s in segments):
        part_path.unlink(missing_ok=True)
        return {
            "segment_id": segment_id,
            "seq": seq,
            "sha256": sha_header,
            "stored_bytes": body_len,
            "duplicate": True,
        }
    if any(int(s["seq"]) == seq for s in segments):
        part_path.unlink(missing_ok=True)
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail=f"segment seq {seq} already recorded with a different hash",
        )

    os.replace(part_path, sealed_path)
    try:
        rel_path = paths.relative(sealed_path)
    except ValueError:
        rel_path = sealed_path.name
    try:
        result = repo.record_segment(
            ctx.user_id,
            entry_id,
            seq,
            segment_id,
            sha_header,
            body_len,
            ext,
            path=rel_path,
        )
    except LookupError as exc:
        sealed_path.unlink(missing_ok=True)
        raise _not_found() from exc
    except ValueError as exc:
        sealed_path.unlink(missing_ok=True)
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc
    duplicate = bool(result.get("duplicate"))
    if duplicate:
        sealed_path.unlink(missing_ok=True)
    return {
        "segment_id": segment_id,
        "seq": seq,
        "sha256": sha_header,
        "stored_bytes": body_len,
        "duplicate": duplicate,
    }


@router.post("/sessions/{entry_id}/complete")
def complete_session(
    entry_id: str,
    payload: CompleteIn,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> JSONResponse:
    """Mark ``server_verified`` only once every expected segment exists."""
    repo = JournalRepo(db)
    entry = _require_entry(repo, ctx.user_id, entry_id)
    try:
        expected = int(payload.segment_count)
    except (TypeError, ValueError) as exc:
        raise _bad_request(ValueError("segment_count must be an integer")) from exc
    if expected <= 0:
        raise _bad_request(ValueError("segment_count must be positive"))
    present = {
        int(row["seq"]) for row in repo.list_segments(entry_id, user_id=ctx.user_id)
    }
    missing = [s for s in range(expected) if s not in present]
    if missing:
        message = f"missing segment seqs: {missing}"
        return JSONResponse(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            content={
                "error": {"code": "bad_request", "message": message},
                "detail": message,
                "missing_seqs": missing,
                "state": entry["state"],
            },
        )
    try:
        updated = repo.complete_entry(
            ctx.user_id,
            entry_id,
            payload.duration_sec,
            payload.segment_count,
            manifest_sha256=payload.manifest_sha256,
        )
    except LookupError as exc:
        raise _not_found() from exc
    except ValueError as exc:
        raise _bad_request(exc) from exc
    return JSONResponse(
        status_code=http_status.HTTP_200_OK,
        content={
            "state": updated["state"],
            "missing_seqs": [],
            "entry_id": entry_id,
            "id": entry_id,
            "duration_sec": updated.get("duration_sec"),
            "segment_count": updated.get("segment_count"),
            "manifest_sha256": updated.get("manifest_sha256"),
        },
    )


def _mint_journal_media_ticket(
    entry_id: str,
    seq: int | None,
    ctx: AuthContext,
    db: sqlite3.Connection,
) -> dict[str, Any]:
    """Mint an entry-bound signed ticket (library ticket mechanism).

    Mirrors `POST /v1/library/assets/{id}/ticket`: device-authenticated
    mint, shared `MediaTicketSigner` (secret env
    ``POTAETO_MEDIA_TICKET_SECRET`` via `ticket_signer()`), token bound
    to the entry (`a=entry_id`, `u`/`d` = minter) under the `journal`
    kind so library tickets cannot cross over. One ticket covers every
    segment of the entry, like one library asset ticket covers a book.
    """
    repo = JournalRepo(db)
    _require_entry(repo, ctx.user_id, entry_id)
    if seq is not None:
        try:
            segment = repo.get_segment(entry_id, seq, user_id=ctx.user_id)
        except LookupError as exc:
            raise _not_found() from exc
        if segment is None:
            raise _not_found()
    signer = ticket_signer()
    if signer is None:
        raise HTTPException(status_code=503, detail="media_ticket_disabled")
    token = signer.issue(entry_id, ctx.user_id, ctx.device_id, kind="journal")
    url_seq = 0 if seq is None else seq
    return {
        "entry_id": entry_id,
        "token": token,
        "url": f"/v1/journal/sessions/{entry_id}/media/{url_seq}?t={token}",
        "expires_at": signer.verify(token)["e"],
    }


@router.post("/sessions/{entry_id}/media/ticket")
def create_media_ticket(
    entry_id: str,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> dict[str, Any]:
    """Mint an entry-scoped media ticket for cross-origin playback."""
    return _mint_journal_media_ticket(entry_id, None, ctx, db)


@router.post("/sessions/{entry_id}/media/{seq}/ticket")
def create_segment_media_ticket(
    entry_id: str,
    seq: Annotated[int, Path(ge=0)],
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> dict[str, Any]:
    """Mint an entry-scoped media ticket via one segment's URL."""
    return _mint_journal_media_ticket(entry_id, seq, ctx, db)


def _user_id_for_media_ticket(t: str, entry_id: str) -> str:
    """Verify a signed ``?t=`` journal ticket; return its bound user id.

    Shared by the media and thumbnail routes: one entry-bound ticket
    minted at ``POST .../media/ticket`` verifies for both. Disabled
    ticket service is the library's 503; invalid/expired/wrong-kind/
    wrong-entry tickets are journal-vocabulary 401s.
    """
    signer = ticket_signer()
    if signer is None:
        raise HTTPException(status_code=503, detail="media_ticket_disabled")
    try:
        payload = signer.verify(t)
    except MediaTicketError as exc:
        raise HTTPException(status_code=401, detail="invalid_ticket") from exc
    if payload.get("k") != "journal":
        raise HTTPException(status_code=401, detail="ticket_kind_mismatch")
    if payload.get("a") != entry_id:
        raise HTTPException(status_code=401, detail="ticket_entry_mismatch")
    user_id = str(payload.get("u") or "")
    if not user_id:
        raise HTTPException(status_code=401, detail="invalid_ticket")
    return user_id


@router.get("/sessions/{entry_id}/media/{seq}")
def get_media(
    entry_id: str,
    seq: Annotated[int, Path(ge=0)],
    request: Request,
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    t: str | None = None,
) -> Response:
    """Serve one sealed segment file with HTTP Range (FileResponse).

    Auth mirrors the library media route: a signed ``?t=`` ticket
    (entry-bound, verified with the shared signer helper) OR the usual
    device bearer/cookie. The ticket tuple scopes the entry lookup to
    the ticket's user, exactly like `_require_entry` scoping for the
    authenticated path. Invalid/expired/mismatched tickets are 401
    (journal's unauthenticated vocabulary); a disabled ticket service
    (no secret configured) is the library's 503.
    """
    if t is not None:
        user_id = _user_id_for_media_ticket(t, entry_id)
    else:
        user_id = require_device(request).user_id
    repo = JournalRepo(db)
    entry = _require_entry(repo, user_id, entry_id)
    try:
        segment = repo.get_segment(entry_id, seq, user_id=user_id)
    except LookupError as exc:
        raise _not_found() from exc
    if segment is None:
        raise _not_found()
    paths = _journal_paths(request)
    ext = str(segment.get("ext") or "webm").lstrip(".")
    rel = segment.get("path")
    file_path: FilePath | None = None
    if rel:
        try:
            file_path = paths.managed_path(str(rel))
        except ValueError:
            file_path = None
    if file_path is None:
        try:
            file_path = paths.segment_path(entry_id, entry["captured_at"], seq, ext)
        except ValueError as exc:
            raise _bad_request(exc) from exc
    if not file_path.is_file():
        raise _not_found()
    media_type = _MEDIA_TYPE_BY_EXT.get(ext.lower(), "application/octet-stream")
    return local_media_response(
        file_path, media_type, etag=str(segment.get("sha256") or "")
    )


@router.get("/sessions/{entry_id}/thumbnail")
def get_thumbnail(
    entry_id: str,
    request: Request,
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    t: str | None = None,
) -> Response:
    """Serve the entry's pipeline thumbnail (JPEG), scoped like media.

    Auth mirrors the media route: a signed ``?t=`` entry ticket (the
    same ticket minted for segment playback, verified via
    `_user_id_for_media_ticket`) OR the usual device bearer/cookie, so
    cross-origin `<img>` loads in the phone WebView work like the
    laptop same-origin cookie flow.

    The pipeline stores ``thumb_path`` on the entry row (absolute under
    the journal root in production, relative in some fixtures); resolve
    it strictly inside the journal root and fall back to the canonical
    ``thumbs/<entry_id>.jpg`` location. A path escaping the root is
    never served. Missing entry/thumbnail reads as 404.
    """
    if t is not None:
        user_id = _user_id_for_media_ticket(t, entry_id)
    else:
        user_id = require_device(request).user_id
    repo = JournalRepo(db)
    entry = _require_entry(repo, user_id, entry_id)
    paths = _journal_paths(request)
    file_path: FilePath | None = None
    stored = str(entry.get("thumb_path") or "").strip()
    if stored:
        try:
            rel = paths.relative(stored) if FilePath(stored).is_absolute() else stored
            file_path = paths.managed_path(rel)
        except ValueError:
            file_path = None
    if file_path is None:
        try:
            file_path = paths.thumb_path(entry_id)
        except ValueError:
            raise _not_found() from None
    if not file_path.is_file():
        raise _not_found()
    return local_media_response(file_path, "image/jpeg")


@router.post("/sessions/{entry_id}/live-bubbles")
def post_live_bubbles(
    entry_id: str,
    payload: LiveBubblesIn,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> dict[str, Any]:
    """Persist engaged/pinned live-helper bubbles with the entry."""
    repo = JournalRepo(db)
    _require_entry(repo, ctx.user_id, entry_id)
    bubbles = [bubble.model_dump() for bubble in payload.bubbles]
    try:
        saved = repo.append_bubbles(ctx.user_id, entry_id, bubbles)
    except LookupError as exc:
        raise _not_found() from exc
    except ValueError as exc:
        raise _bad_request(exc) from exc
    return {"bubbles": saved, "count": len(saved)}


@router.post("/live-bubble")
async def post_live_bubble(
    payload: LiveBubbleIn,
    request: Request,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> dict[str, Any]:
    """Generate at most one short live-helper bubble (spec §7).

    Device-auth like every journal route. The provider/model pair is
    resolved for the dedicated journal model through the app-state
    provider registry (``resolve_journal_provider``), never from the
    stored chat selection; the chat-built provider is only the fallback
    when registry resolution yields nothing. With no provider at all
    this is a clear 503 and the client degrades to record-only.
    ``user_id`` always comes from the authenticated device, never the
    request body.
    """
    from app.agent.factory import choices_from_state
    from app.modules.journal.live import make_bubble
    from app.modules.journal.llm import resolve_journal_provider
    from app.modules.memory import MemoryTools
    from app.providers.registry import build_provider

    state = request.app.state
    settings = getattr(state, "settings", None)
    fallback_provider = None
    choices = choices_from_state(state)
    if choices:
        try:
            fallback_provider = build_provider(choices)
        except Exception:  # noqa: BLE001 - registry resolution below decides
            fallback_provider = None
    provider, journal_model = await resolve_journal_provider(
        getattr(state, "providers", None),
        settings,
        fallback_provider,
        getattr(state, "model", None),
    )
    if provider is None:
        raise HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="no provider configured",
        )
    memory_tools = MemoryTools(
        db, default_scope=str(getattr(settings, "memory_scope", "") or "global")
    )
    body: dict[str, Any] = {
        "session_id": payload.session_id,
        "user_id": ctx.user_id,
        "transcript_tail": payload.transcript_tail,
        "bubbles": [b.model_dump() for b in payload.bubbles],
        "muted_categories": list(payload.muted_categories),
    }
    return await make_bubble(
        repo=JournalRepo(db),
        provider=provider,
        memory_tools=memory_tools,
        payload=body,
        model=journal_model,
    )


@router.delete("/sessions/{entry_id}")
def delete_session(
    entry_id: str,
    request: Request,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> JSONResponse:
    """Purge files, rows, and FTS; enqueue offsite tombstones.

    The repo delete is idempotent: a repeat delete of an owned (now
    soft-deleted) entry is a 200 no-op, while a foreign or unknown id
    is 404. Files are removed after the DB transaction commits.
    """
    repo = JournalRepo(db)
    entry = repo.get_entry(ctx.user_id, entry_id)
    if entry is None:
        raise _not_found()
    try:
        segments = repo.list_segments(entry_id, user_id=ctx.user_id)
    except LookupError:
        segments = []
    deleted = repo.delete_entry(ctx.user_id, entry_id)
    if deleted is None:
        raise _not_found()
    _purge_entry_files(_journal_paths(request), entry, segments)
    return JSONResponse(
        status_code=http_status.HTTP_200_OK,
        content={
            "id": entry_id,
            "entry_id": entry_id,
            "state": "deleted",
            "deleted": True,
        },
    )


@router.get("/search")
def search_sessions(
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    q: str = Query(default=""),
    limit: int = Query(default=50, ge=1, le=500),
) -> dict[str, Any]:
    """Full-text search over transcript + summary for this user."""
    rows = JournalRepo(db).search(ctx.user_id, q, limit=limit)
    return {"sessions": [_entry_repr(row) for row in rows], "count": len(rows)}


@router.get("/on-this-day")
def on_this_day(
    request: Request,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    today_md: str | None = Query(default=None),
    today: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=500),
) -> dict[str, Any]:
    """Entries from this calendar day in past years.

    ``today`` is the device's full local date (``YYYY-MM-DD`` in its own
    timezone) and pins the reference year near midnight; the legacy
    ``today_md`` (``MM-DD``) alone falls back to the server year. With
    neither, the configured timezone's today is used.
    """
    repo = JournalRepo(db)
    if today is not None:
        today_md = today_md if today_md is not None else today[5:]
    elif today_md is None:
        tz_name = _settings_view(repo, ctx.user_id, request)["timezone"]
        try:
            zone = ZoneInfo(tz_name)
        except (ZoneInfoNotFoundError, ValueError):
            zone = ZoneInfo("UTC")
        today = datetime.now(zone).strftime("%Y-%m-%d")
        today_md = today[5:]
    try:
        rows = repo.on_this_day(ctx.user_id, today_md, limit=limit, today=today)
    except ValueError as exc:
        raise _bad_request(exc) from exc
    return {"sessions": [_entry_repr(row) for row in rows], "count": len(rows)}


@router.get("/settings")
def get_settings_route(
    request: Request,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> dict[str, str]:
    """Reminder settings (never the token hash)."""
    return _settings_view(JournalRepo(db), ctx.user_id, request)


@router.put("/settings")
def update_settings_route(
    payload: SettingsIn,
    request: Request,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> dict[str, str]:
    """Update reminder time and/or timezone; omitted fields are unchanged."""
    updates: dict[str, str] = {}
    if payload.reminder_time is not None:
        if _REMINDER_TIME_RE.match(payload.reminder_time.strip()) is None:
            raise _bad_request(ValueError("reminder_time must be HH:MM (24-hour)"))
        updates["reminder_time"] = payload.reminder_time.strip()
    if payload.timezone is not None:
        tz_name = payload.timezone.strip()
        try:
            ZoneInfo(tz_name)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise _bad_request(ValueError(f"unknown timezone: {tz_name!r}")) from exc
        updates["timezone"] = tz_name
    repo = JournalRepo(db)
    if updates:
        repo.set_settings(ctx.user_id, updates)
    view = _settings_view(repo, ctx.user_id, request)
    if updates:
        # Saving reminder settings is the opt-in that enables the daily
        # Telegram job (seeded disabled at boot). A seeding failure is
        # logged, never allowed to fail the settings save itself.
        app_settings = getattr(request.app.state, "settings", None)
        public_url = str(getattr(app_settings, "journal_public_url", "") or "")
        try:
            sync_journal_reminder_job(db, view, public_url)
            sync_journal_missed_day_job(db, view, public_url)
        except Exception:
            logger.exception("journal reminders: could not sync reminder job")
    return view


@router.post("/settings/reminder-token/rotate")
def rotate_reminder_token(
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> dict[str, str]:
    """Rotate the calendar token; the raw token is returned exactly once."""
    token = secrets.token_urlsafe(32)
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    JournalRepo(db).set_settings(ctx.user_id, ICS_TOKEN_KEY, digest)
    return {"token": token}


@router.get("/reminder.ics")
def reminder_ics(
    request: Request,
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    token: str | None = Query(default=None),
) -> Response:
    """Daily reminder calendar feed (capability-token authenticated)."""
    if not token:
        raise HTTPException(
            status_code=http_status.HTTP_401_UNAUTHORIZED,
            detail="invalid reminder token",
        )
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    rows = db.execute(
        "SELECT user_id, value FROM journal_settings WHERE key = ?",
        (ICS_TOKEN_KEY,),
    ).fetchall()
    matched_user: str | None = None
    for row in rows:
        stored = str(row[1] or "")
        if stored and hmac.compare_digest(stored, digest):
            matched_user = str(row[0])
            break
    if matched_user is None:
        raise HTTPException(
            status_code=http_status.HTTP_401_UNAUTHORIZED,
            detail="invalid reminder token",
        )
    repo = JournalRepo(db)
    view = _settings_view(repo, matched_user, request)
    tz_name = view["timezone"]
    try:
        zone = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        zone = ZoneInfo("UTC")
        tz_name = "UTC"
    reminder = view["reminder_time"]
    if _REMINDER_TIME_RE.match(reminder) is None:
        reminder = DEFAULT_REMINDER_TIME
    hour = int(reminder[0:2])
    minute = int(reminder[3:5])
    now = datetime.now(zone)
    start = datetime(now.year, now.month, now.day, hour, minute, 0, tzinfo=zone)
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Potaeto Journal//Reminder//EN",
        "CALSCALE:GREGORIAN",
        "BEGIN:VEVENT",
        "UID:journal-reminder@potaeto",
        f"DTSTART;TZID={tz_name}:{start.strftime('%Y%m%dT%H%M%S')}",
        "RRULE:FREQ=DAILY",
        "SUMMARY:Journal reminder",
        "BEGIN:VALARM",
        "ACTION:DISPLAY",
        "DESCRIPTION:Journal reminder",
        "TRIGGER:-PT0S",
        "END:VALARM",
        "END:VEVENT",
        "END:VCALENDAR",
    ]
    content = "\r\n".join(lines) + "\r\n"
    return Response(
        content=content,
        media_type="text/calendar; charset=utf-8",
        headers={"Cache-Control": "private, no-store"},
    )


__all__ = ["router"]
