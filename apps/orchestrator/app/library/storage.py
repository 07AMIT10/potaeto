"""Filesystem layout and safe path resolution for the audiobook library."""

from __future__ import annotations

import shutil
from pathlib import Path


class LibraryPaths:
    """Resolve managed library paths without allowing escapes.

    The library root is the only writable tree. Every path is resolved before
    use, so ``..`` components and symlinks that point outside the root are
    rejected rather than silently followed.
    """

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).expanduser().resolve()

    def ensure(self) -> None:
        for name in ("incoming", "works", "tmp"):
            (self.root / name).mkdir(parents=True, exist_ok=True)

    def managed_path(self, rel: str | Path) -> Path:
        if not str(rel).strip():
            raise ValueError("library path must not be empty")
        candidate_rel = Path(rel)
        if candidate_rel.is_absolute():
            raise ValueError("library path must be relative")
        candidate = (self.root / candidate_rel).resolve()
        try:
            candidate.relative_to(self.root)
        except ValueError as exc:
            raise ValueError(f"path escapes the library root: {rel!r}") from exc
        return candidate

    def relative(self, path: str | Path) -> str:
        resolved = Path(path).expanduser().resolve()
        try:
            return resolved.relative_to(self.root).as_posix()
        except ValueError as exc:
            raise ValueError(f"path is outside the library root: {path!r}") from exc

    def free_bytes(self) -> int:
        target = self.root if self.root.exists() else self.root.parent
        return shutil.disk_usage(target).free
