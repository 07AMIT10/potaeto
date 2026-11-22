"""Short-lived, user-scoped file tokens for the Kindle sync endpoint.

``PoSync.sh`` POSTs the annotation + sidecar, then downloads the two replacement
files from URLs in the response. The URLs carry an HMAC token rather than a
database id, so they cannot be guessed or reused by another paired device. A
token is valid for a few minutes and is consumed after one successful download;
the file itself lives under the reading root and is never named in the URL.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import threading
import time
from typing import Any

FILE_KINDS = frozenset({"sidecar", "annotation"})

_USED_LOCK = threading.Lock()
_USED_TOKENS: set[str] = set()


class TokenError(ValueError):
    """The token is malformed, expired, or already consumed."""


def _b64encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _b64decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)


def _sign(secret: str, payload: bytes) -> str:
    digest = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).digest()
    return _b64encode(digest)


def mint_file_token(
    secret: str,
    *,
    user_id: str,
    work_id: str,
    kind: str,
    filename: str,
    ttl_seconds: float = 300.0,
) -> str:
    """Return an opaque token scoped to one user, work, kind, and file."""
    if kind not in FILE_KINDS:
        raise ValueError("unknown file kind")
    if "/" in filename or "\\" in filename or filename in {"", ".", ".."}:
        raise ValueError("invalid sync filename")
    payload = {
        "u": user_id,
        "w": work_id,
        "k": kind,
        "f": filename,
        "e": int(time.time() + float(ttl_seconds)),
        "n": secrets.token_hex(8),
    }
    encoded = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return f"{_b64encode(encoded)}.{_sign(secret, encoded)}"


def verify_file_token(secret: str, token: str) -> dict[str, Any]:
    """Verify signature + expiry and return the token payload."""
    if not token or "." not in token:
        raise TokenError("invalid token")
    encoded, signature = token.rsplit(".", 1)
    try:
        payload_bytes = _b64decode(encoded)
    except (ValueError, TypeError) as exc:
        raise TokenError("invalid token") from exc
    expected = _sign(secret, payload_bytes)
    if not hmac.compare_digest(signature, expected):
        raise TokenError("invalid token")
    try:
        payload = json.loads(payload_bytes)
    except ValueError as exc:
        raise TokenError("invalid token") from exc
    if not isinstance(payload, dict):
        raise TokenError("invalid token")
    if payload.get("k") not in FILE_KINDS:
        raise TokenError("invalid token")
    try:
        expires = int(payload["e"])
    except (KeyError, TypeError, ValueError) as exc:
        raise TokenError("invalid token") from exc
    if expires < int(time.time()):
        raise TokenError("token expired")
    for key in ("u", "w", "f"):
        if not isinstance(payload.get(key), str) or not payload[key]:
            raise TokenError("invalid token")
    return payload


def consume_token(token: str) -> None:
    """Mark a verified token consumed; a second download is rejected."""
    with _USED_LOCK:
        if token in _USED_TOKENS:
            raise TokenError("token already used")
        _USED_TOKENS.add(token)


def reset_used_tokens() -> None:
    """Test helper: forget consumed tokens."""
    with _USED_LOCK:
        _USED_TOKENS.clear()
