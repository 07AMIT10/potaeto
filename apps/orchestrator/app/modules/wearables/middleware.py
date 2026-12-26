"""ASGI middleware enforcing the wearable JSON request-body cap.

Chunk and audio uploads carry their own (larger, streaming) caps in the
wearables router and are exempt; every other mutating ``/v1/wearables`` route
speaks small JSON only.
"""

from __future__ import annotations

import re

from fastapi.responses import JSONResponse

#: Hard cap for wearable JSON request bodies.
WEARABLES_JSON_MAX_BODY_BYTES = 1024 * 1024

_CHUNK_UPLOAD_RE = re.compile(r"^/v1/wearables/sessions/[^/]+/chunks/[^/]+$")


class WearablesJsonBodyCapMiddleware:
    """Reject oversized wearable JSON bodies with 413 before handlers run.

    Pure-ASGI so it can stream the body piece-by-piece and restore it for
    downstream handlers via a replaying ``receive``. Scoped strictly to
    mutating ``/v1/wearables/*`` routes; chunk PUTs and audio POSTs (raw,
    separately capped uploads) and all non-wearable routes pass through
    untouched.
    """

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        path = str(scope.get("path") or "")
        if (
            scope.get("method") in (None, "GET", "HEAD", "OPTIONS")
            or not path.startswith("/v1/wearables")
            or path == "/v1/wearables/audio"
            or _CHUNK_UPLOAD_RE.match(path)
        ):
            await self.app(scope, receive, send)
            return

        body = bytearray()
        while True:
            message = await receive()
            if message.get("type") != "http.request":
                break
            body.extend(message.get("body") or b"")
            if len(body) > WEARABLES_JSON_MAX_BODY_BYTES:
                detail = "wearables JSON body exceeds maximum size of 1 MiB"
                response = JSONResponse(
                    status_code=413,
                    content={
                        "error": {"code": "payload_too_large", "message": detail},
                        "detail": detail,
                    },
                )
                await response(scope, receive, send)
                return
            if not message.get("more_body"):
                break

        delivered = False

        async def _receive():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {
                    "type": "http.request",
                    "body": bytes(body),
                    "more_body": False,
                }
            return await receive()

        await self.app(scope, _receive, send)
