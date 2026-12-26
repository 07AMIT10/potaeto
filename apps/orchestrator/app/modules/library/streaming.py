"""Local and remote media responses with HTTP Range passthrough."""

from __future__ import annotations

from pathlib import Path

import httpx
from fastapi import HTTPException
from starlette.requests import Request
from starlette.responses import FileResponse, StreamingResponse

_MEDIA_TYPES = {
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".m4b": "audio/mp4",
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".aac": "audio/aac",
    ".flac": "audio/flac",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".opus": "audio/ogg",
    ".wav": "audio/wav",
    ".aiff": "audio/aiff",
    ".aif": "audio/aiff",
}

_PASSTHROUGH = (
    "content-type",
    "content-length",
    "content-range",
    "accept-ranges",
    "etag",
    "last-modified",
)

_CHUNK = 64 * 1024


def media_type_for(path: str | Path) -> str:
    return _MEDIA_TYPES.get(Path(path).suffix.lower(), "application/octet-stream")


def local_media_response(
    path: str | Path,
    media_type: str | None = None,
    *,
    etag: str | None = None,
) -> FileResponse:
    headers = {
        "Cache-Control": "private, max-age=600",
        "X-Content-Type-Options": "nosniff",
    }
    if etag:
        headers["ETag"] = etag
    return FileResponse(
        str(path),
        media_type=media_type or media_type_for(path),
        headers=headers,
    )


async def remote_media_response(
    url: str, request: Request, http: httpx.AsyncClient
) -> StreamingResponse:
    headers: dict[str, str] = {}
    for name in ("range", "if-range"):
        value = request.headers.get(name)
        if value:
            headers[name] = value

    upstream = await http.send(
        http.build_request("GET", url, headers=headers), stream=True
    )
    if upstream.status_code in (404, 410):
        await upstream.aclose()
        raise HTTPException(status_code=410, detail="media_unavailable")
    if upstream.status_code >= 400:
        await upstream.aclose()
        raise HTTPException(status_code=502, detail="upstream_error")

    passthrough = {
        name: value
        for name in _PASSTHROUGH
        if (value := upstream.headers.get(name)) is not None
    }

    async def body():
        try:
            async for chunk in upstream.aiter_bytes(_CHUNK):
                yield chunk
        finally:
            await upstream.aclose()

    return StreamingResponse(
        body(), status_code=upstream.status_code, headers=passthrough
    )
