"""HLS delivery for transcoded audiobook variants.

Query tickets do not propagate to HLS segment requests, so the ticket travels in
the URL path (``/v1/library/hls/{token}/index.m3u8``). The playlist references
siblings relatively (``seg_0000.m4s``), which inherit the path token.

Playlists must never be cached; init/segments are immutable for a given variant
so the player and intermediate caches can keep them for the session.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from starlette.responses import FileResponse

from app.auth.dependencies import get_db
from app.db.repositories.library import AssetRepo
from app.library.media_token import MediaTicketError, MediaTicketSigner
from app.library.settings import LibrarySettings, library_settings
from app.library.storage import LibraryPaths

router = APIRouter(prefix="/v1/library", tags=["library"])

PLAYLIST_MIME = "application/vnd.apple.mpegurl"
INIT_MIME = "audio/mp4"
SEGMENT_MIME = "video/iso.segment"
PLAYLIST_CACHE = "no-cache"
MEDIA_CACHE = "private, max-age=31536000, immutable"

PLAYLIST_NAME = "index.m3u8"

# Only the files ffmpeg writes for an fMP4 HLS variant may be served.
_ALLOWED_FILES = re.compile(r"^(?:init\.mp4|seg_[0-9]{1,8}\.(?:m4s|mp4))$")
_FILE_SUFFIXES = frozenset({".m3u8", ".m4b", ".m4a", ".mp4", ".mp3", ".aac"})


def ticket_signer() -> MediaTicketSigner | None:
    """Build a signer from library settings, or ``None`` when disabled."""
    settings = library_settings()
    if not settings.media_ticket_secret:
        return None
    return MediaTicketSigner(
        settings.media_ticket_secret, ttl_seconds=settings.media_ticket_ttl_sec
    )


def row_value(row: Any, key: str, default: Any = None) -> Any:
    """Read ``key`` from a mapping, sqlite3.Row, or attribute-style row."""
    if row is None:
        return default
    try:
        value = row[key]
    except (KeyError, IndexError, TypeError):
        value = getattr(row, key, default)
    return default if value is None else value


def variant_rows(db, asset_id: str) -> dict[str, Any]:
    """Return ``{kind: row}`` for an asset.

    The media-variants repository is owned by the transcode agent; until it
    lands (or if the table is absent) the lookup degrades to "no variants"
    instead of breaking tickets and work detail.
    """
    try:
        from app.db.repositories.media_variants import MediaVariantRepo
    except ImportError:
        return {}
    try:
        rows = MediaVariantRepo(db).get_for_asset(asset_id)
    except (AttributeError, TypeError, sqlite3.OperationalError):
        # The migration may not be applied yet in a partially-upgraded DB.
        return {}
    return dict(rows or {})


def ready_variant(db, asset_id: str, kind: str) -> Any | None:
    """Return the row for a ready variant, or ``None`` when unavailable."""
    row = variant_rows(db, asset_id).get(kind)
    if row is None:
        return None
    if str(row_value(row, "status", "ready")) != "ready":
        return None
    return row


def variant_path(row: Any, settings: LibrarySettings | None = None) -> Path | None:
    """Resolve a variant's stored path, refusing to leave the library root."""
    raw = row_value(row, "path")
    if not raw:
        return None
    settings = settings or library_settings()
    path = Path(str(raw)).expanduser()
    if path.is_absolute():
        resolved = path.resolve()
        root = Path(settings.root).resolve()
        if not resolved.is_relative_to(root):
            return None
        return resolved
    try:
        return LibraryPaths(settings.root).managed_path(path)
    except ValueError:
        return None


def variant_file(row: Any, settings: LibrarySettings | None = None) -> Path | None:
    """Return a playable variant file, or ``None`` when it is not on disk."""
    path = variant_path(row, settings)
    if path is None or not path.is_file():
        return None
    return path


def hls_directory(
    row: Any, settings: LibrarySettings | None = None
) -> Path | None:
    """Resolve the directory that holds a variant's playlist and segments."""
    resolved = variant_path(row, settings)
    if resolved is None:
        return None
    if resolved.suffix.lower() in _FILE_SUFFIXES or resolved.is_file():
        return resolved.parent
    return resolved


def variant_duration_seconds(row: Any, fallback: float = 0.0) -> float:
    """Read a variant duration in seconds (rows store either ms or seconds)."""
    duration_ms = row_value(row, "duration_ms")
    if duration_ms:
        return round(float(duration_ms) / 1000, 3)
    duration_seconds = row_value(row, "duration_seconds")
    if duration_seconds:
        return float(duration_seconds)
    return float(fallback or 0.0)


def _verified_directory(token: str, db) -> Path:
    signer = ticket_signer()
    if signer is None:
        raise HTTPException(status_code=503, detail="media_ticket_disabled")
    try:
        payload = signer.verify(token)
    except MediaTicketError as exc:
        raise HTTPException(status_code=403, detail="invalid_ticket") from exc
    if payload.get("k") != "hls":
        raise HTTPException(status_code=403, detail="ticket_kind_mismatch")
    asset_id = str(payload.get("a") or "")
    if not asset_id:
        raise HTTPException(status_code=403, detail="invalid_ticket")
    if AssetRepo(db).get(asset_id) is None:
        raise HTTPException(status_code=404, detail="asset_not_found")
    row = ready_variant(db, asset_id, "hls")
    if row is None:
        raise HTTPException(status_code=404, detail="variant_unavailable")
    if str(row_value(row, "asset_id", asset_id)) != asset_id:
        raise HTTPException(status_code=403, detail="ticket_asset_mismatch")
    directory = hls_directory(row)
    if directory is None:
        raise HTTPException(status_code=404, detail="variant_unavailable")
    return directory


def _segment_path(directory: Path, file: str) -> Path:
    if (
        not file
        or "/" in file
        or "\\" in file
        or "\x00" in file
        or ".." in file
        or Path(file).is_absolute()
    ):
        raise HTTPException(status_code=403, detail="path_not_allowed")
    if not _ALLOWED_FILES.match(file):
        raise HTTPException(status_code=404, detail="hls_file_not_found")
    root = directory.resolve()
    candidate = root / file
    if candidate.is_symlink():
        raise HTTPException(status_code=403, detail="path_not_allowed")
    try:
        resolved = candidate.resolve(strict=True)
    except (FileNotFoundError, OSError):
        raise HTTPException(status_code=404, detail="hls_file_not_found") from None
    if not resolved.is_relative_to(root):
        raise HTTPException(status_code=403, detail="path_not_allowed")
    if not resolved.is_file():
        raise HTTPException(status_code=404, detail="hls_file_not_found")
    return resolved


def _file_response(path: Path, media_type: str, cache_control: str) -> FileResponse:
    return FileResponse(
        str(path),
        media_type=media_type,
        headers={
            "Cache-Control": cache_control,
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.api_route("/hls/{token}/index.m3u8", methods=["GET", "HEAD"])
def hls_playlist(token: str, db=Depends(get_db)) -> FileResponse:
    directory = _verified_directory(token, db)
    playlist = directory / PLAYLIST_NAME
    if playlist.is_symlink() or not playlist.is_file():
        raise HTTPException(status_code=404, detail="hls_playlist_missing")
    return _file_response(playlist, PLAYLIST_MIME, PLAYLIST_CACHE)


@router.api_route("/hls/{token}/{file:path}", methods=["GET", "HEAD"])
def hls_segment(token: str, file: str, db=Depends(get_db)) -> FileResponse:
    directory = _verified_directory(token, db)
    path = _segment_path(directory, file)
    media_type = INIT_MIME if file == "init.mp4" else SEGMENT_MIME
    return _file_response(path, media_type, MEDIA_CACHE)
