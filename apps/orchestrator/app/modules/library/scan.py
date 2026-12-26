"""Scan recorded folders into one work per folder.

The scanner is deliberately permissive: it proposes groups and leaves
publishing to the operator. It never moves, renames, or deletes owner files.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from app.modules.library.capabilities import MediaCapabilities
from app.modules.library.probe import (
    AUDIO_EXTENSIONS,
    ProbeResult,
    natural_key,
    probe_file,
)

_SKIP_DIRS = frozenset({"@eaDir", "__MACOSX", ".stfolder", ".git", "node_modules"})

ProbeFn = Callable[[Path, MediaCapabilities], ProbeResult]


@dataclass(frozen=True)
class ScanFile:
    path: Path
    title: str
    duration_seconds: float
    probe: ProbeResult


@dataclass(frozen=True)
class ScanGroup:
    title: str
    author: str | None
    narrator: str | None
    files: tuple[ScanFile, ...]


@dataclass(frozen=True)
class ScanPlan:
    groups: list[ScanGroup]
    skipped: list[str]


def _is_hidden(path: Path) -> bool:
    return path.name.startswith(".")


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _audio_files(directory: Path, root: Path) -> list[Path]:
    found: list[Path] = []
    for path in directory.rglob("*"):
        if not path.is_file() or _is_hidden(path):
            continue
        if any(part in _SKIP_DIRS for part in path.relative_to(root).parts[:-1]):
            continue
        if path.suffix.lower() not in AUDIO_EXTENSIONS:
            continue
        if not _inside(path, root):
            continue
        try:
            if path.stat().st_size < 1024:
                continue
        except OSError:
            continue
        found.append(path)
    return sorted(found, key=lambda p: natural_key(str(p.relative_to(root))))


def _make_file(
    path: Path,
    caps: MediaCapabilities,
    probe_fn: ProbeFn,
    known: dict[str, tuple[int, float]] | None,
) -> ScanFile:
    try:
        size = path.stat().st_size
    except OSError:
        size = 0
    prior = (known or {}).get(str(path))
    if prior is not None and prior[0] == size:
        duration = prior[1]
        return ScanFile(
            path=path,
            title=path.stem,
            duration_seconds=duration,
            probe=ProbeResult(duration_seconds=duration),
        )
    result = probe_fn(path, caps)
    return ScanFile(
        path=path,
        title=result.title or path.stem,
        duration_seconds=result.duration_seconds,
        probe=result,
    )


def _group(
    title: str,
    files: list[Path],
    caps: MediaCapabilities,
    probe_fn: ProbeFn,
    known: dict[str, tuple[int, float]] | None,
) -> ScanGroup:
    scan_files = tuple(_make_file(path, caps, probe_fn, known) for path in files)
    first = scan_files[0].probe if scan_files else ProbeResult()
    return ScanGroup(
        title=(first.album or title).strip() or title,
        author=(first.artist or None),
        narrator=None,
        files=scan_files,
    )


def scan_roots(
    roots: tuple[Path, ...] | list[Path],
    *,
    caps: MediaCapabilities,
    probe_fn: ProbeFn = probe_file,
    known: dict[str, tuple[int, float]] | None = None,
) -> ScanPlan:
    groups: list[ScanGroup] = []
    skipped: list[str] = []
    for raw_root in roots:
        root = Path(raw_root).expanduser().resolve()
        if not root.is_dir():
            skipped.append(str(root))
            continue
        loose: list[Path] = []
        for entry in sorted(root.iterdir(), key=lambda p: natural_key(p.name)):
            if entry.name in _SKIP_DIRS or _is_hidden(entry):
                continue
            if entry.is_dir():
                files = _audio_files(entry, root)
                if files:
                    groups.append(_group(entry.name, files, caps, probe_fn, known))
                else:
                    skipped.append(str(entry))
            elif entry.is_file() and entry.suffix.lower() in AUDIO_EXTENSIONS:
                if _inside(entry, root):
                    loose.append(entry)
        if loose:
            groups.append(_group(root.name, loose, caps, probe_fn, known))
    return ScanPlan(groups=groups, skipped=skipped)
