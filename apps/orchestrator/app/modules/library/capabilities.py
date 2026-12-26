"""Media capability detection.

The dev host has no ffmpeg/ffprobe; the deploy host has them in
``/opt/potaeto/bin``. Nothing here may fail when a binary is missing: probing
falls back to mutagen and then to extension-only metadata.
"""

from __future__ import annotations

import importlib.metadata
import os
import shutil
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class MediaCapabilities:
    ffprobe_path: str | None = None
    ffmpeg_path: str | None = None
    mutagen_version: str | None = None

    @property
    def can_probe(self) -> bool:
        return bool(self.ffprobe_path or self.mutagen_version)

    @property
    def can_transcode(self) -> bool:
        return bool(self.ffmpeg_path)


def _resolve_binary(
    override: str, env_name: str, executable: str
) -> str | None:
    candidates = [override, os.getenv(env_name, ""), shutil.which(executable) or ""]
    for candidate in candidates:
        if not candidate:
            continue
        path = Path(candidate).expanduser()
        if path.is_file() and os.access(path, os.X_OK):
            return str(path.resolve())
    return None


def _mutagen_version() -> str | None:
    try:
        return importlib.metadata.version("mutagen")
    except importlib.metadata.PackageNotFoundError:
        return None


def detect_capabilities(
    ffprobe_override: str = "", ffmpeg_override: str = ""
) -> MediaCapabilities:
    """Resolve media binaries and the optional mutagen fallback."""
    return MediaCapabilities(
        ffprobe_path=_resolve_binary(
            ffprobe_override, "POTAETO_FFPROBE_PATH", "ffprobe"
        ),
        ffmpeg_path=_resolve_binary(
            ffmpeg_override, "POTAETO_FFMPEG_PATH", "ffmpeg"
        ),
        mutagen_version=_mutagen_version(),
    )
