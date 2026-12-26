"""Audiobook import endpoints: LibriVox, scan, upload, and progress events."""

from __future__ import annotations

import sqlite3
from typing import Any, Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, Field

from app.auth.dependencies import AuthContext, get_db, require_device
from app.modules.library.repo_ingest import ImportEventRepo, ImportRepo
from app.modules.library.ingest.librivox import LibriVoxBook, LibriVoxClient
from app.modules.library.settings import library_settings
from app.modules.library.storage import LibraryPaths
from app.modules.library.upload import UploadError, stage_upload

router = APIRouter(prefix="/v1/library", tags=["library"])


class ImportCreate(BaseModel):
    source: Literal["librivox"]
    remote_id: str = Field(min_length=1, max_length=64)


class ScanCreate(BaseModel):
    roots: list[str] = Field(default_factory=list)


def _import_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "kind": row["kind"],
        "status": row["status"],
        "stage": row["stage"],
        "progress": row["progress"],
        "remote_id": row["remote_id"],
        "work_id": row["work_id"],
        "error": row["error"],
        "attempts": row["attempts"],
        "counts": row["counts_json"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _event_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "seq": row["seq"],
        "kind": row["kind"],
        "payload": row["payload_json"],
        "created_at": row["created_at"],
    }


def _book(book: LibriVoxBook) -> dict[str, Any]:
    return {
        "remote_id": book.remote_id,
        "title": book.title,
        "author": book.author,
        "narrator": book.narrator,
        "language": book.language,
        "chapter_count": len(book.chapters),
        "duration_seconds": sum(chapter.duration_seconds for chapter in book.chapters),
        "catalog_url": book.catalog_url,
        "ia_identifier": book.ia_identifier,
    }


def _search_librivox(
    *, title: str | None, author: str | None, limit: int, offset: int
) -> list[LibriVoxBook]:
    import httpx

    settings = library_settings()
    with httpx.Client() as http:
        client = LibriVoxClient(
            http,
            base_url=settings.librivox_api_base,
            timeout=settings.librivox_timeout_sec,
        )
        return client.search(
            title=title, author=author, limit=limit, offset=offset
        )


@router.post("/imports", status_code=202)
def create_import(
    body: ImportCreate,
    auth: AuthContext = Depends(require_device),
    db=Depends(get_db),
) -> dict[str, Any]:
    try:
        import_id = ImportRepo(db).create(
            "librivox",
            remote_id=body.remote_id,
            params={"source": body.source, "remote_id": body.remote_id},
            user_id=auth.user_id,
        )
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status_code=409, detail="import_in_progress") from exc
    return {"id": import_id, "kind": "librivox", "status": "queued"}


@router.post("/imports/scan", status_code=202)
def create_scan(
    body: ScanCreate,
    auth: AuthContext = Depends(require_device),
    db=Depends(get_db),
) -> dict[str, Any]:
    import_id = ImportRepo(db).create(
        "scan", params={"roots": body.roots}, user_id=auth.user_id
    )
    return {"id": import_id, "kind": "scan", "status": "queued"}


@router.post("/imports/upload", status_code=202)
def create_upload(
    file: UploadFile = File(...),
    title: str | None = Form(default=None),
    author: str | None = Form(default=None),
    auth: AuthContext = Depends(require_device),
    db=Depends(get_db),
) -> dict[str, Any]:
    settings = library_settings()
    paths = LibraryPaths(settings.root)
    try:
        staged = stage_upload(
            file.file,
            file.filename or "upload",
            settings=settings,
            paths=paths,
        )
    except UploadError as exc:
        status_code = 413 if exc.code == "too_large" else 400
        raise HTTPException(status_code=status_code, detail=exc.code) from exc
    import_id = ImportRepo(db).create(
        "upload",
        params={
            "staged_path": str(staged.path),
            "sha256": staged.sha256,
            "bytes": staged.bytes,
            "filename": staged.original_filename,
            "title": title or staged.original_filename,
            "author": author,
        },
        user_id=auth.user_id,
    )
    return {"id": import_id, "kind": "upload", "status": "queued"}


@router.get("/imports")
def list_imports(
    status: str | None = None,
    limit: int = 50,
    offset: int = 0,
    auth: AuthContext = Depends(require_device),
    db=Depends(get_db),
) -> dict[str, Any]:
    rows = ImportRepo(db).list(
        status=status, limit=max(1, min(limit, 100)), offset=max(0, offset)
    )
    return {"imports": [_import_row(row) for row in rows]}


@router.get("/imports/{import_id}")
def get_import(
    import_id: str,
    auth: AuthContext = Depends(require_device),
    db=Depends(get_db),
) -> dict[str, Any]:
    row = ImportRepo(db).get(import_id)
    if row is None:
        raise HTTPException(status_code=404, detail="import_not_found")
    return _import_row(row)


@router.get("/imports/{import_id}/events")
def list_import_events(
    import_id: str,
    after: int = 0,
    auth: AuthContext = Depends(require_device),
    db=Depends(get_db),
) -> dict[str, Any]:
    if ImportRepo(db).get(import_id) is None:
        raise HTTPException(status_code=404, detail="import_not_found")
    rows = ImportEventRepo(db).after(import_id, after)
    return {"events": [_event_row(row) for row in rows]}


@router.post("/imports/{import_id}/cancel", status_code=202)
def cancel_import(
    import_id: str,
    auth: AuthContext = Depends(require_device),
    db=Depends(get_db),
) -> dict[str, Any]:
    repo = ImportRepo(db)
    if repo.get(import_id) is None:
        raise HTTPException(status_code=404, detail="import_not_found")
    repo.cancel(import_id)
    return _import_row(repo.get(import_id))


@router.post("/imports/{import_id}/retry", status_code=202)
def retry_import(
    import_id: str,
    auth: AuthContext = Depends(require_device),
    db=Depends(get_db),
) -> dict[str, Any]:
    repo = ImportRepo(db)
    if repo.get(import_id) is None:
        raise HTTPException(status_code=404, detail="import_not_found")
    if not repo.retry(import_id):
        raise HTTPException(status_code=409, detail="import_not_retryable")
    return _import_row(repo.get(import_id))


@router.get("/sources/librivox/search")
def search_librivox(
    q: str | None = None,
    author: str | None = None,
    limit: int = 20,
    offset: int = 0,
    auth: AuthContext = Depends(require_device),
) -> dict[str, Any]:
    try:
        books = _search_librivox(
            title=q,
            author=author,
            limit=max(1, min(limit, 100)),
            offset=max(0, offset),
        )
    except Exception as exc:  # noqa: BLE001 - upstream failure is not a 500
        raise HTTPException(status_code=502, detail="librivox_unavailable") from exc
    return {"results": [_book(book) for book in books]}
