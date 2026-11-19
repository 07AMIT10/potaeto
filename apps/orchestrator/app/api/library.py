"""Audiobook library browse, media, progress, and bookmark endpoints."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from app.auth.dependencies import AuthContext, get_db, require_device
from app.db.repositories.base import fetch_one
from app.db.repositories.library import (
    AssetRepo,
    ChapterRepo,
    RecordingRepo,
    WorkRepo,
)
from app.db.repositories.library_ingest import ImportRepo
from app.db.repositories.listening import BookmarkRepo, ProgressRepo
from app.library.capabilities import detect_capabilities
from app.library.media_token import MediaTicketError, MediaTicketSigner
from app.library.settings import library_settings
from app.library.storage import LibraryPaths
from app.library.streaming import (
    local_media_response,
    media_type_for,
    remote_media_response,
)
from app.security.ssrf import SSRFError, validate_url

router = APIRouter(prefix="/v1/library", tags=["library"])


class WorkPatch(BaseModel):
    title: str | None = None
    author: str | None = None
    narrator: str | None = None
    description: str | None = None


class ProgressPut(BaseModel):
    position_seconds: float = Field(ge=0)
    duration_seconds: float = Field(default=0, ge=0)
    chapter_id: str | None = None
    finished: bool | None = None
    client_updated_at: str | None = None


class BookmarkCreate(BaseModel):
    position_seconds: float = Field(ge=0)
    asset_id: str | None = None
    chapter_id: str | None = None
    label: str | None = None
    note: str | None = None


def _work(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "title": row["title"],
        "author": row["author"],
        "narrator": row["narrator"],
        "language": row["language"],
        "description": row["description"],
        "source": row["source"],
        "total_seconds": row["total_seconds"],
        "chapter_count": row["chapter_count"],
        "status": row["status"],
        "updated_at": row["updated_at"],
    }


def _recording(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "work_id": row["work_id"],
        "source": row["source"],
        "title": row["title"],
        "narrator": row["narrator"],
        "language": row["language"],
        "total_seconds": row["total_seconds"],
        "chapter_count": row["chapter_count"],
        "status": row["status"],
    }


def _chapter(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "chapter_no": row["chapter_no"],
        "title": row["title"],
        "start_seconds": row["start_seconds"],
        "end_seconds": row["end_seconds"],
        "duration_seconds": row["duration_seconds"],
    }


def _asset(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "chapter_id": row["chapter_id"],
        "variant": row["variant"],
        "source_kind": row["source_kind"],
        "mime_type": row["mime_type"],
        "bytes": row["bytes"],
        "duration_seconds": row["duration_seconds"],
        "status": row["status"],
    }


def _progress(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "work_id": row["work_id"],
        "chapter_id": row["chapter_id"],
        "asset_id": row["asset_id"],
        "position_seconds": row["position_seconds"],
        "duration_seconds": row["duration_seconds"],
        "finished": bool(row["finished"]),
        "updated_at": row["updated_at"],
    }


def _bookmark(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "work_id": row["work_id"],
        "chapter_id": row["chapter_id"],
        "asset_id": row["asset_id"],
        "position_seconds": row["position_seconds"],
        "label": row["label"],
        "note": row["note"],
        "created_at": row["created_at"],
    }


def _signer() -> MediaTicketSigner | None:
    settings = library_settings()
    if not settings.media_ticket_secret:
        return None
    return MediaTicketSigner(
        settings.media_ticket_secret, ttl_seconds=settings.media_ticket_ttl_sec
    )


def _resolve_local(source_ref: str, settings) -> Path:
    path = Path(source_ref)
    if path.is_absolute():
        resolved = path.expanduser().resolve()
        if not any(resolved.is_relative_to(root) for root in settings.scan_roots):
            raise HTTPException(status_code=403, detail="media path not allowed")
        return resolved
    return LibraryPaths(settings.root).managed_path(source_ref)


def _work_for_asset(db, asset_id: str) -> str | None:
    row = fetch_one(
        db,
        "SELECT r.work_id FROM assets a JOIN recordings r ON r.id = a.recording_id "
        "WHERE a.id = ?",
        (asset_id,),
    )
    return str(row["work_id"]) if row else None


@router.get("/works")
def list_works(
    q: str | None = None,
    source: str | None = None,
    limit: int = 50,
    offset: int = 0,
    auth: AuthContext = Depends(require_device),
    db=Depends(get_db),
) -> dict[str, Any]:
    rows = WorkRepo(db).list(
        user_id=auth.user_id,
        q=q,
        source=source,
        limit=max(1, min(limit, 100)),
        offset=max(0, offset),
    )
    return {"works": [_work(row) for row in rows]}


@router.get("/works/{work_id}")
def get_work(
    work_id: str,
    recording_id: str | None = None,
    auth: AuthContext = Depends(require_device),
    db=Depends(get_db),
) -> dict[str, Any]:
    work = WorkRepo(db).get(work_id, user_id=auth.user_id)
    if work is None:
        raise HTTPException(status_code=404, detail="work_not_found")
    recordings = RecordingRepo(db).list_for_work(work_id)
    selected = recording_id or (recordings[0]["id"] if recordings else None)
    chapters = ChapterRepo(db).list_for_recording(selected) if selected else []
    progress = ProgressRepo(db).latest_for_work(auth.user_id, work_id)
    return {
        "work": _work(work),
        "recordings": [_recording(row) for row in recordings],
        "chapters": [_chapter(row) for row in chapters],
        "progress": _progress(progress) if progress else None,
    }


@router.patch("/works/{work_id}")
def patch_work(
    work_id: str,
    body: WorkPatch,
    auth: AuthContext = Depends(require_device),
    db=Depends(get_db),
) -> dict[str, Any]:
    repo = WorkRepo(db)
    if repo.get(work_id, user_id=auth.user_id) is None:
        raise HTTPException(status_code=404, detail="work_not_found")
    repo.update(work_id, body.model_dump(exclude_none=True))
    return {"work": _work(repo.get(work_id, user_id=auth.user_id))}


@router.delete("/works/{work_id}", status_code=204)
def delete_work(
    work_id: str,
    auth: AuthContext = Depends(require_device),
    db=Depends(get_db),
) -> Response:
    repo = WorkRepo(db)
    if repo.get(work_id, user_id=auth.user_id) is None:
        raise HTTPException(status_code=404, detail="work_not_found")
    repo.soft_delete(work_id)
    return Response(status_code=204)


@router.get("/works/{work_id}/chapters")
def list_chapters(
    work_id: str,
    recording_id: str | None = None,
    auth: AuthContext = Depends(require_device),
    db=Depends(get_db),
) -> dict[str, Any]:
    if WorkRepo(db).get(work_id, user_id=auth.user_id) is None:
        raise HTTPException(status_code=404, detail="work_not_found")
    recordings = RecordingRepo(db).list_for_work(work_id)
    selected = recording_id or (recordings[0]["id"] if recordings else None)
    rows = ChapterRepo(db).list_for_recording(selected) if selected else []
    return {"chapters": [_chapter(row) for row in rows]}


@router.get("/works/{work_id}/progress")
def get_work_progress(
    work_id: str,
    auth: AuthContext = Depends(require_device),
    db=Depends(get_db),
) -> dict[str, Any]:
    if WorkRepo(db).get(work_id, user_id=auth.user_id) is None:
        raise HTTPException(status_code=404, detail="work_not_found")
    row = ProgressRepo(db).latest_for_work(auth.user_id, work_id)
    if row is None:
        raise HTTPException(status_code=404, detail="progress_not_found")
    return _progress(row)


@router.get("/progress")
def list_progress(
    limit: int = 20,
    auth: AuthContext = Depends(require_device),
    db=Depends(get_db),
) -> dict[str, Any]:
    rows = ProgressRepo(db).recent(auth.user_id, limit=max(1, min(limit, 100)))
    return {"progress": [_progress(row) for row in rows]}


@router.put("/progress/{asset_id}")
def put_progress(
    asset_id: str,
    body: ProgressPut,
    auth: AuthContext = Depends(require_device),
    db=Depends(get_db),
) -> dict[str, Any]:
    if AssetRepo(db).get(asset_id) is None:
        raise HTTPException(status_code=404, detail="asset_not_found")
    work_id = _work_for_asset(db, asset_id)
    if work_id is None:
        raise HTTPException(status_code=404, detail="asset_not_found")
    row = ProgressRepo(db).upsert(
        auth.user_id,
        work_id,
        asset_id,
        body.position_seconds,
        duration_seconds=body.duration_seconds,
        chapter_id=body.chapter_id,
        finished=body.finished,
        client_updated_at=body.client_updated_at,
    )
    return _progress(row)


@router.delete("/progress/{asset_id}", status_code=204)
def delete_progress(
    asset_id: str,
    auth: AuthContext = Depends(require_device),
    db=Depends(get_db),
) -> Response:
    ProgressRepo(db).delete(auth.user_id, asset_id)
    return Response(status_code=204)


@router.get("/works/{work_id}/bookmarks")
def list_bookmarks(
    work_id: str,
    auth: AuthContext = Depends(require_device),
    db=Depends(get_db),
) -> dict[str, Any]:
    rows = BookmarkRepo(db).list_for_work(auth.user_id, work_id)
    return {"bookmarks": [_bookmark(row) for row in rows]}


@router.post("/works/{work_id}/bookmarks", status_code=201)
def create_bookmark(
    work_id: str,
    body: BookmarkCreate,
    auth: AuthContext = Depends(require_device),
    db=Depends(get_db),
) -> dict[str, Any]:
    if WorkRepo(db).get(work_id, user_id=auth.user_id) is None:
        raise HTTPException(status_code=404, detail="work_not_found")
    bookmark_id = BookmarkRepo(db).create(
        auth.user_id,
        work_id,
        body.position_seconds,
        label=body.label,
        note=body.note,
        chapter_id=body.chapter_id,
        asset_id=body.asset_id,
    )
    row = next(
        (
            item
            for item in BookmarkRepo(db).list_for_work(auth.user_id, work_id)
            if item["id"] == bookmark_id
        ),
        None,
    )
    return _bookmark(row) if row else {"id": bookmark_id}


@router.delete("/bookmarks/{bookmark_id}", status_code=204)
def delete_bookmark(
    bookmark_id: str,
    auth: AuthContext = Depends(require_device),
    db=Depends(get_db),
) -> Response:
    BookmarkRepo(db).delete(bookmark_id, auth.user_id)
    return Response(status_code=204)


@router.get("/status")
def library_status(
    auth: AuthContext = Depends(require_device),
    db=Depends(get_db),
) -> dict[str, Any]:
    settings = library_settings()
    caps = detect_capabilities()
    return {
        "enabled": settings.enabled,
        "capabilities": {
            "ffprobe": bool(caps.ffprobe_path),
            "ffmpeg": bool(caps.ffmpeg_path),
            "mutagen": bool(caps.mutagen_version),
            "can_probe": caps.can_probe,
            "can_transcode": caps.can_transcode,
        },
        "storage": {"free_bytes": LibraryPaths(settings.root).free_bytes()},
        "counts": {
            "works": WorkRepo(db).counts(user_id=auth.user_id)["works"],
        },
        "imports": ImportRepo(db).counts(),
    }


@router.post("/assets/{asset_id}/ticket")
def create_media_ticket(
    asset_id: str,
    auth: AuthContext = Depends(require_device),
    db=Depends(get_db),
) -> dict[str, Any]:
    asset = AssetRepo(db).get(asset_id)
    if asset is None:
        raise HTTPException(status_code=404, detail="asset_not_found")
    signer = _signer()
    if signer is None:
        raise HTTPException(status_code=503, detail="media_ticket_disabled")
    token = signer.issue(asset_id, auth.user_id, auth.device_id)
    payload = signer.verify(token)
    return {
        "asset_id": asset_id,
        "token": token,
        "url": f"/v1/library/media/{asset_id}?t={token}",
        "expires_at": payload["e"],
        "mime_type": asset["mime_type"],
        "bytes": asset["bytes"],
        "duration_seconds": asset["duration_seconds"],
    }


@router.api_route("/media/{asset_id}", methods=["GET", "HEAD"])
async def media(
    asset_id: str,
    request: Request,
    t: str | None = None,
    db=Depends(get_db),
):
    if t:
        signer = _signer()
        if signer is None:
            raise HTTPException(status_code=503, detail="media_ticket_disabled")
        try:
            payload = signer.verify(t)
        except MediaTicketError as exc:
            raise HTTPException(status_code=403, detail="invalid_ticket") from exc
        if payload.get("a") != asset_id:
            raise HTTPException(status_code=403, detail="ticket_asset_mismatch")
    else:
        require_device(request)

    asset = AssetRepo(db).get(asset_id)
    if asset is None:
        raise HTTPException(status_code=404, detail="asset_not_found")

    if asset["source_kind"] == "local":
        path = _resolve_local(asset["source_ref"], library_settings())
        if not path.is_file():
            raise HTTPException(status_code=404, detail="media_missing")
        return local_media_response(
            path, asset["mime_type"] or media_type_for(path), etag=asset["sha256"]
        )

    try:
        validate_url(asset["source_ref"])
    except SSRFError as exc:
        raise HTTPException(status_code=403, detail="blocked_media_url") from exc
    return await remote_media_response(asset["source_ref"], request)
