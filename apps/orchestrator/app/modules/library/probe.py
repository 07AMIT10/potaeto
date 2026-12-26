"""Audio probing with graceful degradation.

ffprobe is authoritative when available, mutagen is the pure-Python fallback,
and extension-only metadata keeps imports working when neither exists.
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.modules.library.capabilities import MediaCapabilities

AUDIO_EXTENSIONS = frozenset(
    {".mp3", ".m4a", ".m4b", ".aac", ".flac", ".ogg", ".oga", ".opus", ".wav", ".aiff", ".aif"}
)

MIME_BY_EXT = {
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".m4b": "audio/mp4",
    ".aac": "audio/aac",
    ".flac": "audio/flac",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".opus": "audio/ogg",
    ".wav": "audio/wav",
    ".aiff": "audio/aiff",
    ".aif": "audio/aiff",
}


@dataclass(frozen=True)
class ProbeResult:
    duration_seconds: float = 0.0
    codec: str | None = None
    container: str | None = None
    sample_rate: int | None = None
    channels: int | None = None
    bitrate_kbps: int | None = None
    title: str | None = None
    artist: str | None = None
    album: str | None = None
    track: str | None = None
    chapters: tuple[dict[str, Any], ...] = field(default_factory=tuple)


def natural_key(value: str) -> tuple[Any, ...]:
    """Sort names so ``2`` comes before ``10``."""
    return tuple(
        int(part) if part.isdigit() else part.lower()
        for part in re.split(r"(\d+)", value)
    )


def probe_file(
    path: str | Path, caps: MediaCapabilities, *, timeout: float = 20.0
) -> ProbeResult:
    if caps.ffprobe_path:
        try:
            return _probe_ffprobe(Path(path), caps.ffprobe_path, timeout=timeout)
        except Exception:
            pass
    if caps.mutagen_version:
        try:
            return _probe_mutagen(Path(path))
        except Exception:
            pass
    return _probe_extension(Path(path))


def _int_or_none(value: Any) -> int | None:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _float_or_zero(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _probe_ffprobe(path: Path, ffprobe: str, *, timeout: float) -> ProbeResult:
    completed = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            "-show_chapters",
            str(path),
        ],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=True,
    )
    data = json.loads(completed.stdout or "{}")
    fmt = data.get("format") or {}
    tags = fmt.get("tags") or {}
    stream = next(
        (s for s in data.get("streams", []) if s.get("codec_type") == "audio"), {}
    )
    chapters = tuple(
        {
            "title": (chapter.get("tags") or {}).get("title"),
            "start": _float_or_zero(chapter.get("start_time")),
            "end": _float_or_zero(chapter.get("end_time")),
        }
        for chapter in data.get("chapters", [])
    )
    return ProbeResult(
        duration_seconds=_float_or_zero(fmt.get("duration")),
        codec=stream.get("codec_name"),
        container=fmt.get("format_name"),
        sample_rate=_int_or_none(stream.get("sample_rate")),
        channels=_int_or_none(stream.get("channels")),
        bitrate_kbps=(
            _int_or_none(int(fmt.get("bit_rate") or 0) / 1000)
            if fmt.get("bit_rate")
            else None
        ),
        title=tags.get("title"),
        artist=tags.get("artist"),
        album=tags.get("album"),
        track=tags.get("track"),
        chapters=chapters,
    )


def _tag(tags: Any, key: str) -> str | None:
    if not tags:
        return None
    value = tags.get(key)
    if isinstance(value, list):
        value = value[0] if value else None
    return str(value) if value is not None else None


def _probe_mutagen(path: Path) -> ProbeResult:
    import mutagen  # type: ignore[import-not-found]

    audio = mutagen.File(str(path), easy=True)
    if audio is None:
        raise ValueError("mutagen could not open the file")
    info = audio.info
    tags = audio.tags or {}
    bitrate = getattr(info, "bitrate", None)
    return ProbeResult(
        duration_seconds=float(getattr(info, "length", 0.0) or 0.0),
        codec=type(audio).__name__,
        container=path.suffix.lower(),
        sample_rate=_int_or_none(getattr(info, "sample_rate", None)),
        channels=_int_or_none(getattr(info, "channels", None)),
        bitrate_kbps=_int_or_none(bitrate / 1000) if bitrate else None,
        title=_tag(tags, "title"),
        artist=_tag(tags, "artist"),
        album=_tag(tags, "album"),
        track=_tag(tags, "track"),
    )


def _probe_extension(path: Path) -> ProbeResult:
    return ProbeResult(
        container=path.suffix.lower() or None,
        title=path.stem,
    )


def mime_for(path: str | Path) -> str:
    return MIME_BY_EXT.get(Path(path).suffix.lower(), "application/octet-stream")
