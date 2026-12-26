"""Filesystem layout and safe path resolution for the self journal.

Mirrors :mod:`app.modules.library.storage`: the journal root is the only writable
tree, every path is resolved before use, and ``..`` components or symlinks
escaping the root are rejected rather than silently followed.

Layout relative to the root (which defaults to ``<db_dir>/journal``):

    videos/YYYY/MM/<entry_id>/seg-NNN.<ext>        sealed segments
    videos/YYYY/MM/<entry_id>/seg-NNN.<ext>.part   in-flight uploads
    audio/<entry_id>.opus                          extracted 16 kHz audio
    thumbs/<entry_id>.jpg                          entry thumbnail
"""

from __future__ import annotations

import re
import shutil
import tempfile
from datetime import date, datetime
from pathlib import Path

_EXT_RE = re.compile(r"^[A-Za-z0-9]+$")


def _year_month(captured_at: str | date | datetime) -> tuple[str, str]:
    """Extract a zero-padded ``(YYYY, MM)`` bucket from a capture timestamp."""
    if isinstance(captured_at, (datetime, date)):
        return f"{captured_at.year:04d}", f"{captured_at.month:02d}"
    text = str(captured_at or "").strip()
    if len(text) >= 7 and text[:4].isdigit() and text[4] == "-" and text[5:7].isdigit():
        return text[:4], text[5:7]
    raise ValueError(f"captured_at must be an ISO-8601 date/datetime: {captured_at!r}")


def _clean_ext(ext: str) -> str:
    cleaned = str(ext or "webm").strip().lstrip(".")
    if not _EXT_RE.match(cleaned):
        raise ValueError(f"invalid segment extension: {ext!r}")
    return cleaned


def _clean_entry_id(entry_id: str) -> str:
    cleaned = str(entry_id or "").strip()
    if (
        not cleaned
        or cleaned in (".", "..")
        or "/" in cleaned
        or "\\" in cleaned
        or "\x00" in cleaned
    ):
        raise ValueError(f"invalid journal entry id: {entry_id!r}")
    return cleaned


def _clean_seq(seq: int) -> int:
    value = int(seq)
    if value < 0:
        raise ValueError("seq must be non-negative")
    return value


class JournalPaths:
    """Resolve managed journal paths without allowing escapes."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).expanduser().resolve()

    def ensure(self) -> None:
        for name in ("videos", "audio", "thumbs"):
            (self.root / name).mkdir(parents=True, exist_ok=True)

    def managed_path(self, rel: str | Path) -> Path:
        if not str(rel).strip():
            raise ValueError("journal path must not be empty")
        candidate_rel = Path(rel)
        if candidate_rel.is_absolute():
            raise ValueError("journal path must be relative")
        candidate = (self.root / candidate_rel).resolve()
        try:
            candidate.relative_to(self.root)
        except ValueError as exc:
            raise ValueError(f"path escapes the journal root: {rel!r}") from exc
        return candidate

    def relative(self, path: str | Path) -> str:
        resolved = Path(path).expanduser().resolve()
        try:
            return resolved.relative_to(self.root).as_posix()
        except ValueError as exc:
            raise ValueError(f"path is outside the journal root: {path!r}") from exc

    def free_bytes(self) -> int:
        target = self.root if self.root.exists() else self.root.parent
        return shutil.disk_usage(target).free

    def entry_video_dir(
        self, entry_id: str, captured_at: str | date | datetime
    ) -> Path:
        year, month = _year_month(captured_at)
        return self.managed_path(f"videos/{year}/{month}/{_clean_entry_id(entry_id)}")

    # Short alias used by callers that already think in entry directories.
    def entry_dir(self, entry_id: str, captured_at: str | date | datetime) -> Path:
        return self.entry_video_dir(entry_id, captured_at)

    def segment_path(
        self,
        entry_id: str,
        captured_at: str | date | datetime,
        seq: int,
        ext: str = "webm",
    ) -> Path:
        directory = self.entry_video_dir(entry_id, captured_at)
        return directory / f"seg-{_clean_seq(seq):03d}.{_clean_ext(ext)}"

    def part_path(
        self,
        entry_id: str,
        captured_at: str | date | datetime,
        seq: int,
        ext: str = "webm",
    ) -> Path:
        directory = self.entry_video_dir(entry_id, captured_at)
        return directory / f"seg-{_clean_seq(seq):03d}.{_clean_ext(ext)}.part"

    def audio_path(self, entry_id: str) -> Path:
        return self.managed_path(f"audio/{_clean_entry_id(entry_id)}.opus")

    def thumb_path(self, entry_id: str) -> Path:
        return self.managed_path(f"thumbs/{_clean_entry_id(entry_id)}.jpg")


def resolve_journal_paths(settings=None, state_injected=None) -> JournalPaths:
    """Resolve the journal tree for ``settings`` (one shared resolver).

    ``state_injected`` (e.g. ``app.state.journal_paths`` set by tests or a
    previous ``:memory:`` resolution) wins verbatim. Otherwise an explicit
    ``journal_dir`` on settings wins, then ``<db_dir>/<journal_dir_name>``;
    an in-memory database gets a fresh scratch directory because there is
    no db directory to default to. Logic mirrors the former
    ``api/journal._journal_paths`` exactly.
    """
    if state_injected is not None:
        return state_injected
    configured = str(getattr(settings, "journal_dir", "") or "").strip()
    if configured:
        return JournalPaths(configured)
    dir_name = str(getattr(settings, "journal_dir_name", "journal") or "journal")
    db_path = str(getattr(settings, "db_path", "") or "")
    if db_path == ":memory:" or "mode=memory" in db_path:
        scratch = Path(tempfile.mkdtemp(prefix="potaeto-journal-"))
        return JournalPaths(scratch / dir_name)
    if db_path:
        root = Path(db_path).expanduser().parent / dir_name
    else:
        root = Path("data") / dir_name
    return JournalPaths(root)
