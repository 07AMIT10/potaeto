"""Tests for audiobook library settings (env-driven, additive to app.config)."""

from __future__ import annotations

import os

from app.modules.library.settings import library_settings


def _clear():
    library_settings.cache_clear()


def test_defaults_are_safe(monkeypatch, tmp_path):
    monkeypatch.setenv("POTAETO_LIBRARY_DIR", str(tmp_path / "lib"))
    monkeypatch.delenv("POTAETO_LIBRARY_ENABLED", raising=False)
    monkeypatch.delenv("POTAETO_LIBRARY_SCAN_ROOTS", raising=False)
    monkeypatch.delenv("POTAETO_LIBRARY_MAX_UPLOAD_BYTES", raising=False)
    monkeypatch.delenv("POTAETO_MEDIA_TICKET_SECRET", raising=False)
    _clear()
    settings = library_settings()
    assert settings.root == (tmp_path / "lib").resolve()
    assert settings.enabled is True
    assert settings.scan_roots == ()
    assert settings.max_upload_bytes == 2 * 1024**3
    assert settings.min_free_bytes == 512 * 1024**2
    assert settings.media_ticket_secret == ""
    assert settings.media_ticket_ttl_sec == 86_400


def test_scan_roots_split_on_pathsep(monkeypatch, tmp_path):
    monkeypatch.setenv(
        "POTAETO_LIBRARY_SCAN_ROOTS",
        f"{tmp_path / 'a'}{os.pathsep}{tmp_path / 'b'}",
    )
    _clear()
    assert library_settings().scan_roots == (
        (tmp_path / "a").resolve(),
        (tmp_path / "b").resolve(),
    )


def test_enabled_false_values(monkeypatch, tmp_path):
    monkeypatch.setenv("POTAETO_LIBRARY_DIR", str(tmp_path))
    for value in ("0", "false", "no", "off", "FALSE"):
        monkeypatch.setenv("POTAETO_LIBRARY_ENABLED", value)
        _clear()
        assert library_settings().enabled is False


def test_invalid_int_falls_back_to_default(monkeypatch, tmp_path):
    monkeypatch.setenv("POTAETO_LIBRARY_DIR", str(tmp_path))
    monkeypatch.setenv("POTAETO_LIBRARY_MAX_UPLOAD_BYTES", "not-a-number")
    _clear()
    assert library_settings().max_upload_bytes == 2 * 1024**3
