"""Asset-scoped HMAC tickets for media element playback.

``<audio src>`` cannot send an Authorization header, and Tauri's cross-site
origin drops the SameSite cookie. A ticket is scoped to one asset/user/device
and expires after 24 h by default, so no long-lived credential appears in a URL.

HLS segments cannot carry a query string reliably, so an HLS ticket is placed in
the URL path instead; the ``k`` claim namespaces the delivery kinds (library
``m4b``/``hls`` and journal segments, ``journal``).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from typing import Any

# Audiobooks are long-form: a 12 h book with a 15 min ticket would refresh the
# source URL dozens of times. The ticket is still asset/user/device scoped and
# the client falls back to re-issuing on 403.
DEFAULT_TTL_SECONDS = 86_400

KINDS = frozenset({"m4b", "hls", "journal"})


class MediaTicketError(ValueError):
    """Raised when a media ticket is missing, malformed, tampered, or expired."""


class MediaTicketSigner:
    def __init__(self, secret: str, *, ttl_seconds: int = DEFAULT_TTL_SECONDS) -> None:
        if not secret:
            raise ValueError("media ticket secret is not configured")
        self._secret = secret.encode("utf-8")
        self.ttl_seconds = max(1, int(ttl_seconds))

    @staticmethod
    def _b64(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    def issue(
        self,
        asset_id: str,
        user_id: str,
        device_id: str,
        *,
        kind: str = "m4b",
        variant: str | None = None,
        ttl_seconds: int | None = None,
    ) -> str:
        if kind not in KINDS:
            raise ValueError(f"unsupported media ticket kind: {kind!r}")
        ttl = self.ttl_seconds if ttl_seconds is None else max(1, int(ttl_seconds))
        payload: dict[str, Any] = {
            "a": asset_id,
            "k": kind,
            "u": user_id,
            "d": device_id,
            "e": int(time.time()) + ttl,
        }
        if variant:
            payload["v"] = str(variant)
        body = self._b64(
            json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        )
        signature = hmac.new(
            self._secret, body.encode("ascii"), hashlib.sha256
        ).hexdigest()
        return f"v1.{body}.{signature}"

    def verify(self, token: str) -> dict[str, Any]:
        try:
            version, body, signature = token.split(".")
        except (AttributeError, ValueError) as exc:
            raise MediaTicketError("malformed media ticket") from exc
        if version != "v1":
            raise MediaTicketError("unsupported media ticket version")
        expected = hmac.new(
            self._secret, body.encode("ascii"), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(signature, expected):
            raise MediaTicketError("media ticket signature mismatch")
        try:
            padded = body + "=" * (-len(body) % 4)
            payload = json.loads(base64.urlsafe_b64decode(padded))
        except (ValueError, TypeError) as exc:
            raise MediaTicketError("malformed media ticket payload") from exc
        try:
            expires_at = int(payload.get("e", 0))
        except (TypeError, ValueError) as exc:
            raise MediaTicketError("malformed media ticket expiry") from exc
        if expires_at < int(time.time()):
            raise MediaTicketError("media ticket expired")
        # Tickets issued before `k` existed are single-asset M4B tickets.
        kind = payload.get("k") or "m4b"
        if kind not in KINDS:
            raise MediaTicketError("unsupported media ticket kind")
        payload["k"] = kind
        return payload


def ticket_signer() -> MediaTicketSigner | None:
    """Build a signer from library settings, or ``None`` when disabled."""
    from app.modules.library.settings import library_settings

    settings = library_settings()
    if not settings.media_ticket_secret:
        return None
    return MediaTicketSigner(
        settings.media_ticket_secret, ttl_seconds=settings.media_ticket_ttl_sec
    )
