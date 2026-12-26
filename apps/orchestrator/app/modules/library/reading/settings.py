"""Runtime settings for the Kindle <-> audiobook reading sync feature.

Kept separate from :mod:`app.config` so the feature can land without editing the
release-5 ``Settings`` dataclass. Values are environment-driven and loaded once
per process; tests clear the cache after changing the environment.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from app.config import get_settings

_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"0", "false", "no", "off"})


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
    if not raw or not raw.strip():
        return None
    return Path(raw).expanduser().resolve()


def _default_root() -> Path:
    db_path = get_settings().db_path
    if str(db_path) == ":memory:":
        return Path("reading").resolve()
    return (Path(db_path).expanduser().parent / "reading").resolve()


def _scan_roots() -> tuple[Path, ...]:
    """Return the allowed import roots.

    ``POTAETO_READING_SCAN_ROOTS`` wins when set. Otherwise fall back to the
    audiobook library roots (plus the library directory itself), which is where
    sideloaded books already live.
    """
    raw = os.getenv("POTAETO_READING_SCAN_ROOTS", "")
    if raw.strip():
        roots: list[Path] = []
        for part in raw.split(os.pathsep):
            part = part.strip()
            if part:
                roots.append(Path(part).expanduser().resolve())
        return tuple(dict.fromkeys(roots))

    from app.modules.library.settings import library_settings

    library = library_settings()
    roots = [*library.scan_roots, library.root]
    return tuple(dict.fromkeys(path.resolve() for path in roots))


@dataclass(frozen=True)
class ReadingSettings:
    """Runtime knobs for reading import, mapping, and sidecar payloads."""

    enabled: bool = True
    root: Path = Path("reading")
    scan_roots: tuple[Path, ...] = ()
    kindleunpack: Path | None = None
    kindle_template: Path | None = None
    kindle_annotation_template: Path | None = None
    recall_max_seconds: float = 120.0
    recall_default_seconds: float = 45.0
    stale_after_seconds: float = 86_400.0
    sync_secret: str = ""
    sync_token_ttl_seconds: float = 300.0

    @property
    def azw3_enabled(self) -> bool:
        return self.kindleunpack is not None

    @property
    def template_enabled(self) -> bool:
        return self.kindle_template is not None


@lru_cache(maxsize=1)
def reading_settings() -> ReadingSettings:
    """Load reading settings from the environment (cached)."""
    return ReadingSettings(
        enabled=_env_bool("POTAETO_READING_ENABLED", True),
        root=_env_path("POTAETO_READING_ROOT") or _default_root(),
        scan_roots=_scan_roots(),
        kindleunpack=_env_path("POTAETO_KINDLEUNPACK"),
        kindle_template=_env_path("POTAETO_KINDLE_TEMPLATE"),
        kindle_annotation_template=_env_path(
            "POTAETO_KINDLE_ANNOTATION_TEMPLATE"
        ),
        recall_max_seconds=max(0.0, _env_float("POTAETO_RECALL_MAX_SECONDS", 120.0)),
        recall_default_seconds=max(
            0.0, _env_float("POTAETO_RECALL_DEFAULT_SECONDS", 45.0)
        ),
        stale_after_seconds=max(0.0, _env_float("POTAETO_READING_STALE_SECONDS", 86_400.0)),
        sync_secret=(
            os.getenv("POTAETO_READING_SYNC_SECRET", "").strip()
            or os.getenv("POTAETO_MEDIA_TICKET_SECRET", "").strip()
        ),
        sync_token_ttl_seconds=max(
            1.0, _env_float("POTAETO_READING_SYNC_TOKEN_TTL", 300.0)
        ),
    )
