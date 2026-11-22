"""Audiobook library settings.

Kept separate from :mod:`app.config` so the audiobook feature can land without
editing the release-5 ``Settings`` dataclass. Values are environment-driven and
loaded once per process.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from app.config import get_settings

_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"0", "false", "no", "off"})
_DEFAULT_MAX_UPLOAD = 2 * 1024**3
_DEFAULT_MIN_FREE = 512 * 1024**2


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    value = raw.strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    return default


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_path(name: str) -> Path | None:
    raw = os.getenv(name)
    if not raw:
        return None
    return Path(raw).expanduser().resolve()


def _default_root() -> Path:
    db_path = get_settings().db_path
    if str(db_path) == ":memory:":
        return Path("library").resolve()
    return (Path(db_path).expanduser().parent / "library").resolve()


@dataclass(frozen=True)
class LibrarySettings:
    """Runtime knobs for the audiobook library."""

    enabled: bool = True
    root: Path = Path("library")
    scan_roots: tuple[Path, ...] = ()
    max_upload_bytes: int = _DEFAULT_MAX_UPLOAD
    min_free_bytes: int = _DEFAULT_MIN_FREE
    probe_timeout_sec: float = 20.0
    media_ticket_secret: str = ""
    media_ticket_ttl_sec: int = 86_400
    librivox_api_base: str = "https://librivox.org"
    librivox_timeout_sec: float = 15.0
    worker_enabled: bool = True

    @property
    def ticket_enabled(self) -> bool:
        return bool(self.media_ticket_secret)


def _scan_roots() -> tuple[Path, ...]:
    raw = os.getenv("POTAETO_LIBRARY_SCAN_ROOTS", "")
    roots: list[Path] = []
    for part in raw.split(os.pathsep):
        part = part.strip()
        if part:
            roots.append(Path(part).expanduser().resolve())
    return tuple(roots)


@lru_cache(maxsize=1)
def library_settings() -> LibrarySettings:
    """Load audiobook settings from the environment (cached)."""
    return LibrarySettings(
        enabled=_env_bool("POTAETO_LIBRARY_ENABLED", True),
        root=_env_path("POTAETO_LIBRARY_DIR") or _default_root(),
        scan_roots=_scan_roots(),
        max_upload_bytes=_env_int("POTAETO_LIBRARY_MAX_UPLOAD_BYTES", _DEFAULT_MAX_UPLOAD),
        min_free_bytes=_env_int("POTAETO_LIBRARY_MIN_FREE_BYTES", _DEFAULT_MIN_FREE),
        probe_timeout_sec=_env_float("POTAETO_PROBE_TIMEOUT_SEC", 20.0),
        media_ticket_secret=os.getenv("POTAETO_MEDIA_TICKET_SECRET", ""),
        media_ticket_ttl_sec=_env_int("POTAETO_MEDIA_TICKET_TTL_SEC", 86_400),
        librivox_api_base=os.getenv("LIBRIVOX_API_BASE", "https://librivox.org").rstrip("/"),
        librivox_timeout_sec=_env_float("POTAETO_LIBRIVOX_TIMEOUT_SEC", 15.0),
        worker_enabled=_env_bool("POTAETO_LIBRARY_WORKER", True),
    )
