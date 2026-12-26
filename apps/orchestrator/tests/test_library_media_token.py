"""Tests for HMAC media tickets."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json

import pytest

from app.modules.library import media_token
from app.modules.library.media_token import MediaTicketError, MediaTicketSigner


def test_round_trip():
    signer = MediaTicketSigner("test-secret", ttl_seconds=900)
    token = signer.issue("a_1", "u1", "d1")
    payload = signer.verify(token)
    assert payload["a"] == "a_1"
    assert payload["u"] == "u1"
    assert payload["d"] == "d1"
    assert payload["e"] > 0
    assert payload["k"] == "m4b"


def test_tampered_token_is_rejected():
    signer = MediaTicketSigner("test-secret")
    token = signer.issue("a_1", "u1", "d1")
    with pytest.raises(MediaTicketError):
        signer.verify(token + "x")
    with pytest.raises(MediaTicketError):
        signer.verify("garbage")
    with pytest.raises(MediaTicketError):
        signer.verify("v1.bad.sig")


def test_expired_token_is_rejected(monkeypatch):
    now = 1_000.0
    monkeypatch.setattr(media_token.time, "time", lambda: now)
    signer = MediaTicketSigner("test-secret", ttl_seconds=10)
    token = signer.issue("a_1", "u1", "d1")
    monkeypatch.setattr(media_token.time, "time", lambda: now + 11)
    with pytest.raises(MediaTicketError):
        signer.verify(token)


def test_empty_secret_is_refused():
    with pytest.raises(ValueError):
        MediaTicketSigner("")


def test_default_ttl_is_24h(monkeypatch):
    now = 1_000_000.0
    monkeypatch.setattr(media_token.time, "time", lambda: now)
    signer = MediaTicketSigner("test-secret")
    payload = signer.verify(signer.issue("a_1", "u1", "d1"))
    assert payload["e"] == int(now) + 86_400
    assert payload["k"] == "m4b"


def test_hls_kind_and_variant_round_trip():
    signer = MediaTicketSigner("test-secret")
    payload = signer.verify(
        signer.issue("a_1", "u1", "d1", kind="hls", variant="hls")
    )
    assert payload["a"] == "a_1"
    assert payload["k"] == "hls"
    assert payload["v"] == "hls"


def test_hls_kind_without_variant_omits_v():
    signer = MediaTicketSigner("test-secret")
    payload = signer.verify(signer.issue("a_1", "u1", "d1", kind="hls"))
    assert payload["k"] == "hls"
    assert "v" not in payload


def test_per_call_ttl_override(monkeypatch):
    now = 5_000.0
    monkeypatch.setattr(media_token.time, "time", lambda: now)
    signer = MediaTicketSigner("test-secret", ttl_seconds=900)
    payload = signer.verify(
        signer.issue("a_1", "u1", "d1", kind="hls", ttl_seconds=86_400)
    )
    assert payload["e"] == int(now) + 86_400


def test_unknown_kind_is_refused():
    signer = MediaTicketSigner("test-secret")
    with pytest.raises(ValueError):
        signer.issue("a_1", "u1", "d1", kind="dash")


def _legacy_token(secret: str, payload: dict) -> str:
    """Build a pre-``k`` (v1, m4b-only) ticket exactly as the old signer did."""
    body = (
        base64.urlsafe_b64encode(
            json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        )
        .rstrip(b"=")
        .decode("ascii")
    )
    signature = hmac.new(
        secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256
    ).hexdigest()
    return f"v1.{body}.{signature}"


def test_legacy_token_without_kind_verifies_as_m4b():
    token = _legacy_token(
        "test-secret",
        {"a": "a_1", "u": "u1", "d": "d1", "e": int(media_token.time.time()) + 60},
    )
    payload = MediaTicketSigner("test-secret").verify(token)
    assert payload["a"] == "a_1"
    assert payload["k"] == "m4b"
