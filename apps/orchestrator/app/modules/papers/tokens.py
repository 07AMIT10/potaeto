"""Short-lived HMAC tokens for paper explainer artifacts and figure crops.

An ``<iframe>`` cannot send an Authorization header, and crop images are
loaded by URL from the sandboxed viewer. Each token is scoped to one kind,
user, paper and artifact/relative crop path, and expires after an hour by
default. Mirrors :mod:`app.modules.library.media_token` and
:mod:`app.modules.library.reading.tokens`, with no persistent consume state (the viewer may
re-request a crop many times while scrolling).

Token format: ``v1.<base64url payload>.<base64url hmac-sha256>``.
Payload keys: ``k`` (kind), ``u`` (user id), ``p`` (paper id), ``e``
(explainer id or paper-relative crop path), ``exp`` (unix seconds).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Any

TOKEN_KINDS = frozenset(
    {"artifact", "public_artifact", "download", "public_download", "crop"}
)
DEFAULT_TTL_SECONDS = 3600

#: Process-local fallback secret when no operator secret is configured. It
#: keeps tokens stable for the lifetime of the process without ever writing a
#: secret to disk.
_FALLBACK_SECRET = secrets.token_bytes(32)


class PaperTokenError(ValueError):
    """Token is malformed, tampered with, expired, or of a wrong kind."""


class PaperTokenSigner:
    """Issue and verify paper artifact/crop tokens."""

    def __init__(
        self,
        secret: str | bytes | None = None,
        *,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
    ) -> None:
        if isinstance(secret, bytes) and secret:
            raw = secret
        elif isinstance(secret, str) and secret:
            raw = secret.encode("utf-8")
        else:
            raw = _FALLBACK_SECRET
        self._secret = raw
        self.ttl_seconds = max(1, int(ttl_seconds))

    @staticmethod
    def _b64(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    @staticmethod
    def _unb64(value: str) -> bytes:
        padding = "=" * (-len(value) % 4)
        return base64.urlsafe_b64decode(value + padding)

    def _signature(self, body: str) -> str:
        digest = hmac.new(
            self._secret, body.encode("ascii"), hashlib.sha256
        ).digest()
        return self._b64(digest)

    def issue_with_expiry(
        self,
        kind: str,
        user_id: str,
        paper_id: str,
        *,
        explainer_id: str = "",
        relpath: str = "",
        ttl_seconds: int | None = None,
    ) -> tuple[str, int]:
        """Return ``(signed_token, expires_at_unix_seconds)`` for one artifact kind."""
        if kind not in TOKEN_KINDS:
            raise ValueError(f"unsupported paper token kind: {kind!r}")
        if not str(user_id or "").strip() or not str(paper_id or "").strip():
            raise ValueError("paper token requires user_id and paper_id")
        if kind == "crop":
            target = str(relpath or "").strip()
            if not target:
                raise ValueError("crop token requires relpath")
        else:
            target = str(explainer_id or "").strip()
            if not target:
                raise ValueError("artifact token requires explainer_id")
        ttl = self.ttl_seconds if ttl_seconds is None else max(1, int(ttl_seconds))
        expires_at = int(time.time()) + ttl
        payload = {
            "k": kind,
            "u": str(user_id),
            "p": str(paper_id),
            "e": target,
            "exp": expires_at,
        }
        body = self._b64(
            json.dumps(payload, separators=(",", ":"), sort_keys=True).encode(
                "utf-8"
            )
        )
        return f"v1.{body}.{self._signature(body)}", expires_at

    def issue(
        self,
        kind: str,
        user_id: str,
        paper_id: str,
        *,
        explainer_id: str = "",
        relpath: str = "",
        ttl_seconds: int | None = None,
    ) -> str:
        """Return a signed token for one artifact kind."""
        token, _expires_at = self.issue_with_expiry(
            kind,
            user_id,
            paper_id,
            explainer_id=explainer_id,
            relpath=relpath,
            ttl_seconds=ttl_seconds,
        )
        return token

    def verify(self, token: str) -> dict[str, Any]:
        """Verify signature + expiry and return the token payload."""
        try:
            version, body, signature = str(token or "").split(".")
        except (AttributeError, ValueError) as exc:
            raise PaperTokenError("malformed media token") from exc
        if version != "v1":
            raise PaperTokenError("unsupported media token version")
        expected = self._signature(body)
        if not hmac.compare_digest(signature, expected):
            raise PaperTokenError("media token signature mismatch")
        try:
            payload = json.loads(self._unb64(body))
        except (ValueError, TypeError) as exc:
            raise PaperTokenError("malformed media token payload") from exc
        if not isinstance(payload, dict):
            raise PaperTokenError("malformed media token payload")
        kind = payload.get("k")
        if kind not in TOKEN_KINDS:
            raise PaperTokenError("unsupported media token kind")
        for key in ("u", "p", "e"):
            if not isinstance(payload.get(key), str) or not payload[key]:
                raise PaperTokenError("malformed media token payload")
        try:
            expires = int(payload.get("exp", 0))
        except (TypeError, ValueError) as exc:
            raise PaperTokenError("malformed media token expiry") from exc
        if expires < int(time.time()):
            raise PaperTokenError("media token expired")
        return payload


def signer_from_settings(settings: Any, *, ttl_seconds: int = DEFAULT_TTL_SECONDS) -> PaperTokenSigner:
    """Build a signer from ``settings.paper_ticket_secret`` (or fallback)."""
    secret = str(getattr(settings, "paper_ticket_secret", "") or "")
    return PaperTokenSigner(secret or None, ttl_seconds=ttl_seconds)


__all__ = [
    "DEFAULT_TTL_SECONDS",
    "TOKEN_KINDS",
    "PaperTokenError",
    "PaperTokenSigner",
    "signer_from_settings",
]
