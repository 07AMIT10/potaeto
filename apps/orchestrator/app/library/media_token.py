"""Short-lived, asset-scoped HMAC tickets for media element playback.

``<audio src>`` cannot send an Authorization header, and Tauri's cross-site
origin drops the SameSite cookie. A ticket is scoped to one asset/user/device
and expires quickly, so no long-lived credential appears in a URL.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from typing import Any


class MediaTicketError(ValueError):
    """Raised when a media ticket is missing, malformed, tampered, or expired."""


class MediaTicketSigner:
    def __init__(self, secret: str, *, ttl_seconds: int = 900) -> None:
        if not secret:
            raise ValueError("media ticket secret is not configured")
        self._secret = secret.encode("utf-8")
        self.ttl_seconds = max(1, int(ttl_seconds))

    @staticmethod
    def _b64(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    def issue(self, asset_id: str, user_id: str, device_id: str) -> str:
        payload = {
            "a": asset_id,
            "u": user_id,
            "d": device_id,
            "e": int(time.time()) + self.ttl_seconds,
        }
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
        return payload
