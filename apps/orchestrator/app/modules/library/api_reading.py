"""Kindle <-> audiobook reading endpoints at `/v1/reading`."""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit, urlunsplit

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
    status,
)
from pydantic import BaseModel, Field

from app.auth.dependencies import AuthContext, get_db, require_device
from app.modules.library.repo import WorkRepo
from app.modules.library.repo_reading import ReadingTextSource, TextSourceRepo
from app.modules.library.playback import NoActivePlayerError, PlaybackService
from app.modules.library.reading.kindle import (
    patch_annotation,
    patch_azw3f,
    read_annotation_bytes,
    read_azw3f_bytes,
)
from app.modules.library.reading.service import ReadingService
from app.modules.library.reading.settings import ReadingSettings, reading_settings
from app.modules.library.reading.text import normalize_title
from app.modules.library.reading.tokens import (
    TokenError,
    consume_token,
    mint_file_token,
    verify_file_token,
)

router = APIRouter(prefix="/v1/reading", tags=["reading"])

_FALLBACK_SECRET = secrets.token_urlsafe(32)
_SYNC_FILE_TTL_SECONDS = 3600


class TextImportRequest(BaseModel):
    path: str = Field(min_length=1)


class KindleIngestRequest(BaseModel):
    lpr: int | None = Field(default=None, ge=0)
    percent: float | None = Field(default=None, ge=0, le=100)
    annotation_json: dict[str, Any] | str | None = None
    sidecar_b64: str | None = None
    captured_at: str | None = None


class AudioIngestRequest(BaseModel):
    audio_seconds: float = Field(ge=0)


class PlanRequest(BaseModel):
    direction: Literal["auto", "to_audio", "to_kindle"] = "auto"


class PlayRequest(BaseModel):
    recall: bool = True


class ToKindleRequest(BaseModel):
    audio_seconds: float | None = Field(default=None, ge=0)


class AnchorsRequest(BaseModel):
    anchors: list[dict[str, Any]] = Field(default_factory=list)
    audio_end_seconds: float | None = Field(default=None, ge=0)


def _service(db: sqlite3.Connection) -> ReadingService:
    return ReadingService(db)


def _text_response(
    service: ReadingService, source: ReadingTextSource
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": source.id,
        "work_id": source.work_id,
        "format": source.format,
        "title": source.title,
        "author": source.author,
        "asin": source.asin,
        "total_chars": source.total_chars,
        "total_bytes": source.total_bytes,
        "chapter_count": source.chapter_count,
        "source_path": source.source_path,
        "created_at": source.created_at,
        "updated_at": source.updated_at,
        "warnings": [],
        "chapters": [],
    }
    try:
        text_map = service.load_map(source)
    except LookupError:
        payload["warnings"] = ["cached text map is missing; import again"]
        return payload
    payload["warnings"] = list(text_map.warnings)
    payload["chapters"] = [
        {
            "chapter_no": chapter.chapter_no,
            "book_chapter_no": chapter.book_chapter_no,
            "title": chapter.title,
            "level": chapter.level,
            "narrated": chapter.narrated,
            "start_char": chapter.start_char,
            "end_char": chapter.end_char,
            "start_byte": chapter.start_byte,
            "end_byte": chapter.end_byte,
            "paragraph_count": len(chapter.paragraphs),
        }
        for chapter in text_map.chapters
    ]
    return payload


def _handle(fn, *, not_found: str = "not_found"):  # type: ignore[no-untyped-def]
    try:
        return fn()
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc) or not_found) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc) or "invalid_request") from exc


@router.get("/status")
def reading_capabilities(
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> dict[str, Any]:
    return {"ok": True, "capabilities": _service(db).capabilities()}


@router.get("/works")
def reading_works(
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    q: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=50),
) -> dict[str, Any]:
    works = _service(db).works(ctx.user_id, q=q, limit=limit)
    return {"ok": True, "works": works, "count": len(works)}


@router.post("/works/{work_id}/text", status_code=status.HTTP_201_CREATED)
def import_text(
    work_id: str,
    body: TextImportRequest,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> dict[str, Any]:
    service = _service(db)
    source = _handle(lambda: service.import_text(ctx.user_id, work_id, body.path))
    return _text_response(service, source)


@router.get("/works/{work_id}/text")
def get_text_source(
    work_id: str,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> dict[str, Any]:
    service = _service(db)

    def load() -> ReadingTextSource:
        service._work(ctx.user_id, work_id)
        source = service.get_text_source(ctx.user_id, work_id)
        if source is None:
            raise LookupError("text_source_not_found")
        return source

    return _text_response(service, _handle(load))


@router.get("/works/{work_id}/status")
def reading_status(
    work_id: str,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> dict[str, Any]:
    return _handle(lambda: _service(db).status(ctx.user_id, work_id))


@router.post("/works/{work_id}/kindle")
def ingest_kindle(
    work_id: str,
    body: KindleIngestRequest,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> dict[str, Any]:
    service = _service(db)

    def run():  # type: ignore[no-untyped-def]
        progress = service.ingest_kindle(
            ctx.user_id,
            work_id,
            lpr=body.lpr,
            percent=body.percent,
            annotation_json=body.annotation_json,
            sidecar_b64=body.sidecar_b64,
            captured_at=body.captured_at,
            device_id=ctx.device_id,
        )
        return {
            "ok": True,
            "progress": {
                "id": progress.id,
                "source": progress.source,
                "position_kind": progress.position_kind,
                "position_value": progress.position_value,
                "chapter_no": progress.chapter_no,
                "chapter_fraction": progress.chapter_fraction,
                "percent": progress.percent,
                "captured_at": progress.captured_at,
            },
        }

    return _handle(run)


@router.post("/works/{work_id}/audio")
def ingest_audio(
    work_id: str,
    body: AudioIngestRequest,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> dict[str, Any]:
    service = _service(db)

    def run():  # type: ignore[no-untyped-def]
        progress = service.ingest_audio(
            ctx.user_id,
            work_id,
            body.audio_seconds,
            device_id=ctx.device_id,
        )
        return {
            "ok": True,
            "progress": {
                "id": progress.id,
                "source": progress.source,
                "position_kind": progress.position_kind,
                "position_value": progress.position_value,
                "percent": progress.percent,
                "captured_at": progress.captured_at,
            },
        }

    return _handle(run)


@router.post("/works/{work_id}/plan")
def reading_plan(
    work_id: str,
    body: PlanRequest,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> dict[str, Any]:
    return _handle(
        lambda: _service(db).plan(ctx.user_id, work_id, direction=body.direction)
    )


@router.post("/works/{work_id}/play")
def reading_play(
    work_id: str,
    body: PlayRequest,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> dict[str, Any]:
    service = _service(db)

    def run():  # type: ignore[no-untyped-def]
        plan = service.plan(ctx.user_id, work_id, direction="to_audio")
        if plan.get("action") != "play_audio":
            reason = str(plan.get("reason") or plan.get("status") or "no_audio")
            raise HTTPException(
                status_code=409,
                detail=str(plan.get("message") or reason),
            )
        playback = PlaybackService(db)
        if not playback.active(ctx.user_id):
            raise HTTPException(status_code=409, detail="no_active_player")
        target = playback.enqueue(
            "play",
            ctx.user_id,
            work_id=work_id,
            position_seconds=float(plan["audio_seconds"]),
            resume=False,
            issued_by="device",
        )
        return {
            **target,
            "ok": True,
            "status": "queued",
            "audio_seconds": plan["audio_seconds"],
            "mapped_audio_seconds": plan.get("mapped_audio_seconds"),
            "recall_seconds": plan.get("recall_seconds"),
            "mapped_from": "kindle",
        }

    try:
        return run()
    except HTTPException:
        raise
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc) or "not_found") from exc
    except NoActivePlayerError as exc:
        raise HTTPException(status_code=409, detail="no_active_player") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc) or "invalid_request") from exc


@router.post("/works/{work_id}/to-kindle")
def to_kindle(
    work_id: str,
    body: ToKindleRequest,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> dict[str, Any]:
    service = _service(db)

    def run():  # type: ignore[no-untyped-def]
        if service.get_text_source(ctx.user_id, work_id) is None:
            raise LookupError("text_source_not_found")
        payload = service.to_kindle(
            ctx.user_id, work_id, audio_seconds=body.audio_seconds
        )
        payload["ok"] = True
        payload["applied"] = False
        return payload

    try:
        return run()
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc) or "not_found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc) or "conflict") from exc


@router.put("/works/{work_id}/anchors")
def set_anchors(
    work_id: str,
    body: AnchorsRequest,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> dict[str, Any]:
    return _handle(
        lambda: _service(db).set_anchors(
            ctx.user_id,
            work_id,
            body.anchors,
            audio_end_seconds=body.audio_end_seconds,
        )
    )


# ---------------------------------------------------------------------------
# Device contract: multipart upload + short-lived download tokens
# ---------------------------------------------------------------------------


def _normalized(value: str) -> str:
    return normalize_title(value or "")


def _match_annotation_work(
    db: sqlite3.Connection,
    user_id: str,
    annotation: dict[str, Any],
    explicit_work_id: str | None,
) -> tuple[sqlite3.Row | None, ReadingTextSource | None, str | None]:
    """Return ``(work, source, error)`` for an annotation's identity."""
    works = WorkRepo(db)
    sources = TextSourceRepo(db)
    if explicit_work_id:
        work = works.get(explicit_work_id, user_id=user_id)
        if work is None:
            return None, None, "work_not_found"
        return work, sources.get(user_id, explicit_work_id), None

    content = annotation.get("contentReference") or {}
    asin = str(content.get("asin") or "").strip()
    guid = str(content.get("guid") or "").strip()

    if asin:
        source = sources.find_by_asin(user_id, asin)
        if source is not None:
            work = works.get(source.work_id, user_id=user_id)
            if work is not None:
                return work, source, None

    title_hint = guid.split(":", 1)[0].strip() if ":" in guid else guid
    if title_hint:
        wanted = _normalized(title_hint)
        matches = works.list(user_id=user_id, q=title_hint, limit=10)
        exact = [
            row
            for row in matches
            if wanted
            and (
                _normalized(str(row["title"])) == wanted
                or wanted in _normalized(str(row["title"]))
            )
        ]
        if len(exact) == 1:
            work_id = str(exact[0]["id"])
            return exact[0], sources.get(user_id, work_id), None
        if len(exact) > 1:
            return None, None, "ambiguous_work"
        if len(matches) == 1 and wanted in _normalized(str(matches[0]["title"])):
            work_id = str(matches[0]["id"])
            return matches[0], sources.get(user_id, work_id), None
    return None, None, "work_not_found"


def _sync_error(
    status_code: int, code: str, message: str, **extra: Any
) -> Response:
    return Response(
        content=json.dumps(
            {"ok": False, "error": code, "message": message, **extra},
            separators=(",", ":"),
        ),
        status_code=status_code,
        media_type="application/json",
    )


def _secret(settings: ReadingSettings) -> str:
    return settings.sync_secret or _FALLBACK_SECRET


def _sync_dir(settings: ReadingSettings, work_id: str) -> Path:
    return Path(settings.root).expanduser().resolve() / work_id / "sync"


def _write_sync_file(
    settings: ReadingSettings, work_id: str, kind: str, data: bytes
) -> str:
    directory = _sync_dir(settings, work_id)
    directory.mkdir(parents=True, exist_ok=True)
    extension = ".azw3f" if kind == "sidecar" else ".annotation"
    filename = f"{kind}-{secrets.token_hex(12)}{extension}"
    fd, temporary = tempfile.mkstemp(prefix=".sync-", dir=directory)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, directory / filename)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    cutoff = time.time() - _SYNC_FILE_TTL_SECONDS
    try:
        for old in directory.iterdir():
            if old.is_file() and old.stat().st_mtime < cutoff:
                old.unlink(missing_ok=True)
    except OSError:
        pass
    return filename


def _sync_urls(
    request: Request,
    settings: ReadingSettings,
    user_id: str,
    work_id: str,
    sidecar: bytes,
    annotation: bytes,
) -> tuple[str, str]:
    secret = _secret(settings)
    ttl = settings.sync_token_ttl_seconds
    sidecar_name = _write_sync_file(settings, work_id, "sidecar", sidecar)
    annotation_name = _write_sync_file(settings, work_id, "annotation", annotation)
    sidecar_token = mint_file_token(
        secret,
        user_id=user_id,
        work_id=work_id,
        kind="sidecar",
        filename=sidecar_name,
        ttl_seconds=ttl,
    )
    annotation_token = mint_file_token(
        secret,
        user_id=user_id,
        work_id=work_id,
        kind="annotation",
        filename=annotation_name,
        ttl_seconds=ttl,
    )
    return (
        _absolute_url(request, "reading_kindle_file", sidecar_token),
        _absolute_url(request, "reading_kindle_file", annotation_token),
    )


def _absolute_url(request: Request, name: str, token: str) -> str:
    """Build the URL the Kindle will curl, honoring a TLS-terminating proxy."""
    url = str(request.url_for(name, token=token))
    proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip()
    host = (request.headers.get("x-forwarded-host") or "").split(",")[0].strip()
    if not proto and not host:
        return url
    parsed = urlsplit(url)
    return urlunsplit(
        (
            proto or parsed.scheme,
            host or parsed.netloc,
            parsed.path,
            parsed.query,
            parsed.fragment,
        )
    )


@router.post("/kindle/sync")
async def kindle_sync(
    request: Request,
    annotation: Annotated[UploadFile, File(...)],
    sidecar: Annotated[UploadFile, File(...)],
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    work_id: Annotated[str | None, Form()] = None,
) -> Response:
    """The `PoSync.sh` contract: multipart annotation + `.azw3f` in, URLs out."""
    settings = reading_settings()
    annotation_bytes = await annotation.read()
    sidecar_bytes = await sidecar.read()
    if not annotation_bytes or not sidecar_bytes:
        return _sync_error(422, "invalid_upload", "annotation and sidecar are required")

    try:
        annotation_text = annotation_bytes.decode("utf-8-sig")
        payload = read_annotation_bytes(annotation_bytes)
    except (UnicodeDecodeError, ValueError, json.JSONDecodeError):
        return _sync_error(422, "invalid_annotation", "annotation is not valid JSONP")

    try:
        sidecar_data = read_azw3f_bytes(sidecar_bytes)
    except ValueError:
        return _sync_error(409, "invalid_sidecar", "sidecar is not a readable .azw3f")

    position = payload.get("position") or {}
    try:
        annotation_pos = int(position.get("pos", position.get("begin")))
    except (TypeError, ValueError):
        return _sync_error(422, "invalid_annotation", "annotation has no position.pos")
    if int(sidecar_data["lpr"]) != annotation_pos:
        return _sync_error(
            409,
            "position_mismatch",
            (
                f"sidecar lpr {sidecar_data['lpr']} does not match "
                f"annotation position {annotation_pos}"
            ),
            sidecar_lpr=sidecar_data["lpr"],
            annotation_pos=annotation_pos,
        )

    work, source, match_error = _match_annotation_work(db, ctx.user_id, payload, work_id)
    if match_error == "ambiguous_work":
        return _sync_error(
            409,
            "ambiguous_work",
            "More than one Potaeto work matches this book; pin the work once.",
        )
    if work is None:
        return _sync_error(
            404,
            "work_not_found",
            "No Potaeto work matches this Kindle book. Import the book's text first.",
        )

    service = ReadingService(db, settings=settings)
    resolved_work_id = str(work["id"])
    captured_at = payload.get("modificationDate")
    try:
        service.ingest_kindle(
            ctx.user_id,
            resolved_work_id,
            lpr=annotation_pos,
            annotation_json=payload,
            captured_at=captured_at,
            device_id=ctx.device_id,
        )
    except (LookupError, ValueError):
        pass

    if source is None:
        return _sync_error(
            409,
            "no_text_source",
            "Kindle position stored, but no text source is imported for this work.",
        )

    duration = service.audio_duration(ctx.user_id, resolved_work_id)
    if duration <= 0:
        sidecar_url, annotation_url = _sync_urls(
            request, settings, ctx.user_id, resolved_work_id, sidecar_bytes, annotation_bytes
        )
        return Response(
            content=json.dumps(
                {
                    "ok": True,
                    "action": "none",
                    "message": "Kindle position stored; no audio duration is known.",
                    "sidecar_url": sidecar_url,
                    "annotation_url": annotation_url,
                    "lpr": annotation_pos,
                    "percent": None,
                },
                separators=(",", ":"),
            ),
            media_type="application/json",
        )

    audio = service.effective_audio(ctx.user_id, resolved_work_id)
    if audio is None:
        sidecar_url, annotation_url = _sync_urls(
            request, settings, ctx.user_id, resolved_work_id, sidecar_bytes, annotation_bytes
        )
        return Response(
            content=json.dumps(
                {
                    "ok": True,
                    "action": "none",
                    "message": "Kindle position stored; no audio position has been synced yet.",
                    "sidecar_url": sidecar_url,
                    "annotation_url": annotation_url,
                    "lpr": annotation_pos,
                    "percent": None,
                },
                separators=(",", ":"),
            ),
            media_type="application/json",
        )

    kindle_time = _parse_time(captured_at)
    audio_time = _parse_time(str(audio["captured_at"])) if audio.get("captured_at") else None
    if kindle_time is not None and audio_time is not None and audio_time < kindle_time:
        sidecar_url, annotation_url = _sync_urls(
            request, settings, ctx.user_id, resolved_work_id, sidecar_bytes, annotation_bytes
        )
        return Response(
            content=json.dumps(
                {
                    "ok": True,
                    "action": "none",
                    "message": "Kindle is newer than the audio; nothing to write.",
                    "sidecar_url": sidecar_url,
                    "annotation_url": annotation_url,
                    "lpr": annotation_pos,
                    "percent": None,
                },
                separators=(",", ":"),
            ),
            media_type="application/json",
        )

    try:
        mapping = service.map_for(ctx.user_id, resolved_work_id, source=source)
        target = mapping.audio_to_lpr(float(audio["position_seconds"]))
    except (LookupError, ValueError):
        return _sync_error(
            409,
            "text_map_unavailable",
            "The cached text map is missing or unreadable; import the book again.",
        )

    target_lpr = target.get("lpr")
    if target_lpr is None:
        return _sync_error(
            409,
            "no_byte_space",
            "This text source is EPUB-only; the Kindle sidecar needs an AZW3 map.",
        )
    target_lpr = int(target_lpr)
    if target_lpr <= annotation_pos:
        sidecar_url, annotation_url = _sync_urls(
            request, settings, ctx.user_id, resolved_work_id, sidecar_bytes, annotation_bytes
        )
        return Response(
            content=json.dumps(
                {
                    "ok": True,
                    "action": "none",
                    "message": "Kindle is ahead of the audiobook; nothing to write.",
                    "sidecar_url": sidecar_url,
                    "annotation_url": annotation_url,
                    "lpr": annotation_pos,
                    "percent": target.get("percent"),
                },
                separators=(",", ":"),
            ),
            media_type="application/json",
        )

    try:
        patched_sidecar = patch_azw3f(sidecar_bytes, target_lpr)
        patched_annotation = patch_annotation(annotation_text, target_lpr).encode("utf-8")
    except (ValueError, json.JSONDecodeError):
        return _sync_error(409, "patch_failed", "The uploaded sidecar/annotation could not be patched")

    sidecar_url, annotation_url = _sync_urls(
        request,
        settings,
        ctx.user_id,
        resolved_work_id,
        patched_sidecar,
        patched_annotation,
    )
    return Response(
        content=json.dumps(
            {
                "ok": True,
                "action": "write",
                "message": (
                    f"Audio is at {_clock(float(audio['position_seconds']))}; move the Kindle to "
                    f"lpr {target_lpr} ({target.get('percent', 0):.1f}%)."
                ),
                "sidecar_url": sidecar_url,
                "annotation_url": annotation_url,
                "lpr": target_lpr,
                "percent": target.get("percent"),
                "mapped_audio_seconds": round(float(audio["position_seconds"]), 3),
                "audio_source": audio["source"],
                "chapter_no": target.get("chapter_no"),
                "chapter_title": target.get("chapter_title"),
                "confidence": target.get("confidence"),
                "work": {
                    "id": resolved_work_id,
                    "title": str(work["title"]),
                    "author": str(work["author"] or ""),
                },
            },
            separators=(",", ":"),
        ),
        media_type="application/json",
    )


@router.get("/kindle/files/{token}", name="reading_kindle_file")
def reading_kindle_file(
    token: str,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> Response:
    settings = reading_settings()
    try:
        payload = verify_file_token(_secret(settings), token)
    except TokenError as exc:
        return _sync_error(401, "invalid_token", str(exc))
    if payload["u"] != ctx.user_id:
        return _sync_error(404, "not_found", "file not found")
    work_id = str(payload["w"])
    filename = str(payload["f"])
    if Path(filename).name != filename or "/" in filename or "\\" in filename:
        return _sync_error(404, "not_found", "file not found")
    try:
        consume_token(token)
    except TokenError as exc:
        return _sync_error(401, "invalid_token", str(exc))
    path = _sync_dir(settings, work_id) / filename
    try:
        path.relative_to(_sync_dir(settings, work_id))
    except ValueError:
        return _sync_error(404, "not_found", "file not found")
    if not path.is_file():
        return _sync_error(404, "not_found", "file not found")
    try:
        data = path.read_bytes()
    except OSError:
        return _sync_error(404, "not_found", "file not found")
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass
    kind = str(payload["k"])
    filename_header = "annotation.txt" if kind == "annotation" else "sidecar.azw3f"
    return Response(
        content=data,
        media_type="application/octet-stream" if kind == "sidecar" else "text/plain",
        headers={
            "Content-Disposition": f'attachment; filename="{filename_header}"',
            "Cache-Control": "no-store",
        },
    )


def _parse_time(value: str | None):
    if not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _clock(seconds: float) -> str:
    total = max(0, round(float(seconds)))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"
