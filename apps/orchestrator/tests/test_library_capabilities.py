"""Tests for media capability detection (ffprobe/ffmpeg/mutagen)."""

from __future__ import annotations

import importlib.metadata

from app.modules.library import capabilities


def test_no_binaries_still_probes_via_mutagen(monkeypatch):
    monkeypatch.setattr(capabilities.shutil, "which", lambda _: None)
    monkeypatch.setattr(importlib.metadata, "version", lambda _: "1.47.0")
    caps = capabilities.detect_capabilities()
    assert caps.ffprobe_path is None
    assert caps.ffmpeg_path is None
    assert caps.mutagen_version == "1.47.0"
    assert caps.can_probe is True
    assert caps.can_transcode is False


def test_no_binaries_no_mutagen(monkeypatch):
    monkeypatch.setattr(capabilities.shutil, "which", lambda _: None)

    def _missing(_: str) -> str:
        raise importlib.metadata.PackageNotFoundError

    monkeypatch.setattr(importlib.metadata, "version", _missing)
    caps = capabilities.detect_capabilities()
    assert caps.can_probe is False
    assert caps.can_transcode is False


def test_override_wins(tmp_path):
    fake = tmp_path / "ffprobe"
    fake.write_text("#!/bin/sh\n")
    fake.chmod(0o755)
    caps = capabilities.detect_capabilities(str(fake), "")
    assert caps.ffprobe_path == str(fake)
    assert caps.can_probe is True


def test_nonexistent_override_falls_back(monkeypatch):
    monkeypatch.setattr(capabilities.shutil, "which", lambda _: None)
    monkeypatch.setattr(importlib.metadata, "version", lambda _: None)
    caps = capabilities.detect_capabilities("/no/such/ffprobe", "/no/such/ffmpeg")
    assert caps.ffprobe_path is None
    assert caps.ffmpeg_path is None
