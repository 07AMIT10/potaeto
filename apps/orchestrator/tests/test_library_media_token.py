"""Tests for HMAC media tickets."""

from __future__ import annotations

import pytest

from app.library import media_token
from app.library.media_token import MediaTicketError, MediaTicketSigner


def test_round_trip():
    signer = MediaTicketSigner("test-secret", ttl_seconds=900)
    token = signer.issue("a_1", "u1", "d1")
    payload = signer.verify(token)
    assert payload["a"] == "a_1"
    assert payload["u"] == "u1"
    assert payload["d"] == "d1"
    assert payload["e"] > 0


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
