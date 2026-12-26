"""Audiobook library browse, media, progress, and bookmark endpoints."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from app.modules.library import api_hls as library_hls
from app.auth.dependencies import AuthContext, get_db, require_device
from app.db.repositories.base import fetch_one, load_json
from app.modules.library.repo import (
    AssetRepo,
    ChapterRepo,
    RecordingRepo,
    WorkRepo,
)
from app.modules.library.repo_ingest import ImportRepo
from app.modules.library.repo_listening import BookmarkRepo, ProgressRepo
from app.modules.library.repo_progress_trace import ProgressTraceRepo
from app.modules.library.capabilities import detect_capabilities
from app.modules.library.media_token import MediaTicketError, MediaTicketSigner
from app.modules.library.settings import library_settings
from app.modules.library.storage import LibraryPaths
from app.modules.library.streaming import (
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


class TicketRequest(BaseModel):
    variant: Literal["m4b", "hls"] | None = None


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


def _chapter(row: sqlite3.Row, asset_id: str | None = None) -> dict[str, Any]:
    return {
        "id": row["id"],
        "chapter_no": row["chapter_no"],
        "title": row["title"],
        "start_seconds": row["start_seconds"],
        "end_seconds": row["end_seconds"],
        "duration_seconds": row["duration_seconds"],
        # Chapter-per-file books store one asset per chapter; single-file books
        # keep this ``null`` and rely on the work-level ``asset_id``.
        "asset_id": asset_id,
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


def _chapter_start_seconds(db, asset_id: str | None) -> float:
    """Offset of the asset's chapter inside a chapter-per-file recording.

    Per-chapter progress is stored relative to its own asset. The library UI
    needs the position inside the whole book, so sum the durations of the
    chapters before this one. Single-file assets (``chapter_id IS NULL``) have
    no offset.
    """
    if db is None or not asset_id:
        return 0.0
    row = fetch_one(
        db,
        """
        SELECT COALESCE(SUM(prev.duration_seconds), 0) AS start_seconds
          FROM assets a
          JOIN chapters cur ON cur.id = a.chapter_id
          LEFT JOIN chapters prev
            ON prev.recording_id = cur.recording_id
           AND prev.chapter_no < cur.chapter_no
         WHERE a.id = ?
        """,
        (asset_id,),
    )
    return float(row["start_seconds"] or 0.0) if row else 0.0


def _progress(row: sqlite3.Row, db=None) -> dict[str, Any]:
    return {
        "work_id": row["work_id"],
        "chapter_id": row["chapter_id"],
        "asset_id": row["asset_id"],
        "position_seconds": row["position_seconds"],
        "chapter_start_seconds": _chapter_start_seconds(db, row["asset_id"]),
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
    return library_hls.ticket_signer()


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


def _asset_for_user(db, asset_id: str, user_id: str) -> bool:
    """True only when the asset belongs to a live work owned by ``user_id``."""
    return fetch_one(
        db,
        "SELECT a.id FROM assets a "
        "JOIN recordings r ON r.id = a.recording_id "
        "JOIN works w ON w.id = r.work_id "
        "WHERE a.id = ? AND w.user_id = ? AND w.deleted = 0 AND r.deleted = 0",
        (asset_id, user_id),
    ) is not None


def _recording_asset(db, recording_id: str | None) -> sqlite3.Row | None:
    """Recording-level asset (``chapter_id IS NULL``), else the first asset."""
    if not recording_id:
        return None
    return fetch_one(
        db,
        "SELECT * FROM assets WHERE recording_id = ? "
        "ORDER BY (chapter_id IS NOT NULL), seq, id LIMIT 1",
        (recording_id,),
    )


def _chapter_asset_map(db, recording_id: str | None) -> dict[str, str]:
    """Ready chapter-backed assets for a recording, keyed by chapter id.

    A chapter-per-file book has one asset per chapter; a single-file book has a
    recording-level asset (``chapter_id IS NULL``) instead, which is deliberately
    excluded so its chapters keep ``asset_id: null``.
    """
    if not recording_id:
        return {}
    assets = AssetRepo(db).list_for_recording(recording_id)
    # A recording-level asset means the work is a single file; the player uses
    # the work-level `asset_id` and every chapter keeps its asset null.
    if any(asset["chapter_id"] is None for asset in assets):
        return {}
    mapping: dict[str, str] = {}
    for asset in assets:
        chapter_id = asset["chapter_id"]
        if chapter_id is None or str(asset["status"]) != "ready":
            continue
        mapping.setdefault(str(chapter_id), str(asset["id"]))
    return mapping


def _variant_availability(db, asset: sqlite3.Row | None) -> dict[str, bool]:
    if asset is None:
        return {"m4b": False, "hls": False}
    rows = library_hls.variant_rows(db, str(asset["id"]))

    def ready(kind: str) -> bool:
        row = rows.get(kind)
        return row is not None and str(
            library_hls.row_value(row, "status", "ready")
        ) == "ready"

    return {
        "m4b": str(asset["status"]) == "ready" or ready("m4b"),
        "hls": ready("hls"),
    }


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
    asset = _recording_asset(db, selected)
    chapter_assets = _chapter_asset_map(db, selected)
    return {
        "work": _work(work),
        "recordings": [_recording(row) for row in recordings],
        "chapters": [
            _chapter(row, chapter_assets.get(str(row["id"]))) for row in chapters
        ],
        "asset_id": str(asset["id"]) if asset is not None else None,
        "variants": _variant_availability(db, asset),
        "progress": _progress(progress, db) if progress else None,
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
    chapter_assets = _chapter_asset_map(db, selected)
    return {
        "chapters": [_chapter(row, chapter_assets.get(str(row["id"]))) for row in rows]
    }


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
    return _progress(row, db)


@router.get("/progress")
def list_progress(
    limit: int = 20,
    auth: AuthContext = Depends(require_device),
    db=Depends(get_db),
) -> dict[str, Any]:
    rows = ProgressRepo(db).recent(auth.user_id, limit=max(1, min(limit, 100)))
    return {"progress": [_progress(row, db) for row in rows]}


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
        # The native background reporter has no body field for this; attribute
        # the write to the device that authenticated the request.
        device_id=auth.device_id,
        client_updated_at=body.client_updated_at,
        source="progress_api",
        endpoint="/v1/library/progress/{asset_id}",
    )
    return _progress(row, db)


@router.get("/progress/{asset_id}/trace")
def get_progress_trace(
    asset_id: str,
    limit: int = 100,
    auth: AuthContext = Depends(require_device),
    db=Depends(get_db),
) -> dict[str, Any]:
    """Return this user's progress-write trace for an asset, newest first.

    ``limit`` is clamped to 500 by the repository. Foreign or missing assets
    get a 404 so no other user's events can be read through this route.
    """
    if not _asset_for_user(db, asset_id, auth.user_id):
        raise HTTPException(status_code=404, detail="asset_not_found")
    rows = ProgressTraceRepo(db).list_for_asset(auth.user_id, asset_id, limit=limit)
    return {
        "events": [{**dict(row), "raw_json": load_json(row["raw_json"])} for row in rows]
    }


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
    body: TicketRequest | None = None,
    auth: AuthContext = Depends(require_device),
    db=Depends(get_db),
) -> dict[str, Any]:
    asset = AssetRepo(db).get(asset_id)
    if asset is None:
        raise HTTPException(status_code=404, detail="asset_not_found")
    signer = _signer()
    if signer is None:
        raise HTTPException(status_code=503, detail="media_ticket_disabled")
    kind = (body.variant if body is not None else None) or "m4b"

    if kind == "hls":
        row = library_hls.ready_variant(db, asset_id, "hls")
        if row is None:
            raise HTTPException(status_code=409, detail="variant_unavailable")
        token = signer.issue(
            asset_id, auth.user_id, auth.device_id, kind="hls", variant="hls"
        )
        return {
            "asset_id": asset_id,
            "token": token,
            "url": f"/v1/library/hls/{token}/index.m3u8",
            "expires_at": signer.verify(token)["e"],
            "mime_type": library_hls.PLAYLIST_MIME,
            "bytes": int(library_hls.row_value(row, "bytes", 0) or 0),
            "duration_seconds": library_hls.variant_duration_seconds(
                row, asset["duration_seconds"]
            ),
        }

    token = signer.issue(asset_id, auth.user_id, auth.device_id, kind="m4b")
    payload = signer.verify(token)
    variant = library_hls.ready_variant(db, asset_id, "m4b")
    derived = library_hls.variant_file(variant) if variant is not None else None
    if derived is not None:
        mime_type = (
            library_hls.row_value(variant, "mime_type", "audio/mp4") or "audio/mp4"
        )
        bytes_ = int(library_hls.row_value(variant, "bytes", 0) or 0)
        duration_seconds = library_hls.variant_duration_seconds(
            variant, asset["duration_seconds"]
        )
    else:
        mime_type = asset["mime_type"]
        bytes_ = asset["bytes"]
        duration_seconds = asset["duration_seconds"]
    return {
        "asset_id": asset_id,
        "token": token,
        "url": f"/v1/library/media/{asset_id}?t={token}",
        "expires_at": payload["e"],
        "mime_type": mime_type,
        "bytes": bytes_,
        "duration_seconds": duration_seconds,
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
        if payload.get("k", "m4b") != "m4b":
            raise HTTPException(status_code=403, detail="ticket_kind_mismatch")
    else:
        require_device(request)

    asset = AssetRepo(db).get(asset_id)
    if asset is None:
        raise HTTPException(status_code=404, detail="asset_not_found")

    variant = library_hls.ready_variant(db, asset_id, "m4b")
    if variant is not None:
        derived = library_hls.variant_file(variant)
        if derived is not None:
            return local_media_response(
                derived,
                library_hls.row_value(variant, "mime_type", "audio/mp4") or "audio/mp4",
            )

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
