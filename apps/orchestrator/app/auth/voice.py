"""Voice endpoint authentication and its rollout mode.

One shared resolver (``resolve_device``) backs thin credential dependencies.
HTTP accepts ``Authorization: Bearer`` then the ``potaeto_device`` cookie; a
token is never read from the query string. ``warn`` mode observes and logs,
``enforce`` rejects. Logs never contain a token, header, device id, or path.

``POTAETO_VOICE_AUTH`` is authoritative: only the exact value ``warn`` selects
warn mode; anything else, including a typo, fails closed to ``enforce``.
"""

from __future__ import annotations

import logging
import re

from fastapi import FastAPI, HTTPException, Request, WebSocket

from app.auth.dependencies import DEVICE_COOKIE_NAME
from app.auth.device_lookup import (
    DeviceIdentity,
    SharedConnectionLookup,
    VoiceAuthUnavailable,
)

logger = logging.getLogger(__name__)

WARN = "warn"
ENFORCE = "enforce"

VOICE_AUTH_DETAIL = "invalid or missing device token"
VOICE_WS_SUBPROTOCOL = "potaeto.v1"
MAX_SYNTH_TEXT_CHARS = 4000

_TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9_-]{43}$")


def auth_mode(settings: object) -> str:
    """Return ``"warn"`` or ``"enforce"`` for the configured mode."""
    value = getattr(settings, "voice_auth", "")
    normalized = str(value or "").strip().lower()
    return WARN if normalized == WARN else ENFORCE


_BEARER_SCHEME = "bearer"
_AUTH_UNAVAILABLE_HEADERS = {"Retry-After": "5"}
_UNAUTHORIZED_HEADERS = {"WWW-Authenticate": "Bearer"}


def _bearer_from_header(values: list[str]) -> tuple[bool, str | None]:
    """Parse a single ``Authorization`` header value.

    Returns ``(present, token)``. ``present`` is true whenever the client sent
    the header at all, so a malformed header never falls through to another
    credential source.
    """
    if not values:
        return False, None
    if len(values) != 1:
        return True, None
    scheme, _, token = values[0].partition(" ")
    token = token.strip()
    if scheme.lower() == _BEARER_SCHEME and token:
        return True, token
    return True, None


def extract_http_token(request: Request) -> str | None:
    """Return the bearer token or device cookie, never falling back on a bad header.

    A present ``Authorization`` header must be a single, well-formed
    ``Bearer <token>``; anything else (wrong scheme, empty value, duplicates)
    is a client error and no cookie is consulted.
    """
    present, token = _bearer_from_header(request.headers.getlist("authorization"))
    if present:
        return token
    cookie = request.cookies.get(DEVICE_COOKIE_NAME, "").strip()
    return cookie or None


def parse_ws_subprotocol_token(header: str) -> str | None:
    """Extract the token that follows ``potaeto.v1`` in ``Sec-WebSocket-Protocol``.

    Requires the marker and exactly one following entry in the URL-safe token
    alphabet at the device-token length. A missing marker, missing token, or
    malformed value returns ``None`` rather than guessing.
    """
    if not header:
        return None
    entries = [entry.strip() for entry in header.split(",")]
    try:
        marker_index = entries.index(VOICE_WS_SUBPROTOCOL)
    except ValueError:
        return None
    if marker_index + 1 >= len(entries):
        return None
    token = entries[marker_index + 1]
    if not _TOKEN_PATTERN.fullmatch(token):
        return None
    return token


def extract_ws_token(websocket: WebSocket) -> str | None:
    """Return a WebSocket credential: bearer header, cookie, then subprotocol."""
    present, token = _bearer_from_header(websocket.headers.getlist("authorization"))
    if present:
        return token
    cookie = websocket.cookies.get(DEVICE_COOKIE_NAME, "").strip()
    if cookie:
        return cookie
    return parse_ws_subprotocol_token(websocket.headers.get("sec-websocket-protocol", ""))


def get_device_lookup(app: FastAPI):
    """Return the app's device lookup, or the core's shared connection."""
    lookup = getattr(app.state, "voice_device_lookup", None)
    if lookup is not None:
        return lookup
    db = getattr(app.state, "db", None)
    if db is not None:
        return SharedConnectionLookup(db)
    raise VoiceAuthUnavailable("device database unavailable")


def _authorize(app: FastAPI, token: str | None, transport: str) -> DeviceIdentity | None:
    """Validate one credential and apply the configured mode.

    Returns the identity (or ``None`` in warn mode) and raises ``401`` in
    enforce mode. A database that cannot be read always raises ``503``: the
    worker never falls back to allowing a request it could not check.
    """
    mode = auth_mode(getattr(app.state, "settings", None))
    identity: DeviceIdentity | None = None
    if not token:
        state = "missing"
    else:
        try:
            identity = get_device_lookup(app).resolve(token)
        except VoiceAuthUnavailable:
            logger.warning("voice auth=unavailable mode=%s transport=%s", mode, transport)
            raise HTTPException(
                status_code=503,
                detail="voice authentication unavailable",
                headers=_AUTH_UNAVAILABLE_HEADERS,
            ) from None
        state = "ok" if identity is not None else "invalid"

    logger.info("voice auth=%s mode=%s transport=%s", state, mode, transport)
    if state != "ok" and mode == ENFORCE:
        raise HTTPException(
            status_code=401,
            detail=VOICE_AUTH_DETAIL,
            headers=_UNAUTHORIZED_HEADERS,
        )
    return identity


def require_voice_http_device(request: Request) -> DeviceIdentity | None:
    """Authenticate an HTTP voice request (bearer or device cookie)."""
    return _authorize(request.app, extract_http_token(request), "http")


def require_voice_ws_device(websocket: WebSocket) -> DeviceIdentity | None:
    """Authenticate a WebSocket handshake before it is accepted."""
    return _authorize(websocket.app, extract_ws_token(websocket), "ws")


async def accept_voice_websocket(websocket: WebSocket) -> None:
    """Accept the socket, selecting the auth marker subprotocol when offered."""
    offered = websocket.scope.get("subprotocols") or []
    await websocket.accept(
        subprotocol=VOICE_WS_SUBPROTOCOL if VOICE_WS_SUBPROTOCOL in offered else None
    )
