"""Tests for audio probing with graceful capability fallbacks."""

from __future__ import annotations

import json
from types import SimpleNamespace

from app.modules.library import probe
from app.modules.library.capabilities import MediaCapabilities


def test_extension_fallback_when_nothing_available(tmp_path):
    path = tmp_path / "chapter.mp3"
    path.write_bytes(b"ID3")
    result = probe.probe_file(path, MediaCapabilities())
    assert result.duration_seconds == 0
    assert result.container == ".mp3"
    assert result.title == "chapter"


def test_ffprobe_json_is_parsed(monkeypatch, tmp_path):
    path = tmp_path / "chapter.mp3"
    path.write_bytes(b"ID3")
    payload = {
        "format": {
            "duration": "12.5",
            "format_name": "mp3",
            "bit_rate": "64000",
            "tags": {"title": "T", "artist": "A", "album": "B", "track": "3"},
        },
        "streams": [
            {
                "codec_type": "audio",
                "codec_name": "mp3",
                "sample_rate": "44100",
                "channels": 2,
            }
        ],
        "chapters": [],
    }
    monkeypatch.setattr(
        probe.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(stdout=json.dumps(payload), returncode=0),
    )
    result = probe.probe_file(path, MediaCapabilities(ffprobe_path="/usr/bin/ffprobe"))
    assert result.duration_seconds == 12.5
    assert result.codec == "mp3"
    assert result.sample_rate == 44100
    assert result.channels == 2
    assert result.bitrate_kbps == 64
    assert result.title == "T"
    assert result.artist == "A"
    assert result.album == "B"
    assert result.track == "3"


def test_ffprobe_failure_falls_back_to_mutagen(monkeypatch, tmp_path):
    path = tmp_path / "chapter.mp3"
    path.write_bytes(b"ID3")

    def _boom(*a, **k):
        raise RuntimeError("ffprobe failed")

    monkeypatch.setattr(probe, "_probe_ffprobe", _boom)
    monkeypatch.setattr(
        probe,
        "_probe_mutagen",
        lambda p: probe.ProbeResult(duration_seconds=5.0, title="From mutagen"),
    )
    result = probe.probe_file(
        path, MediaCapabilities(ffprobe_path="/usr/bin/ffprobe", mutagen_version="1.47.0")
    )
    assert result.duration_seconds == 5.0
    assert result.title == "From mutagen"


def test_natural_sort_key_orders_numbers():
    names = ["10.mp3", "2.mp3", "1.mp3"]
    assert sorted(names, key=probe.natural_key) == ["1.mp3", "2.mp3", "10.mp3"]
