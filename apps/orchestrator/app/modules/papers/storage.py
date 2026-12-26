"""Filesystem layout and escape-safe path resolution for papers.

Mirrors :mod:`app.modules.journal.storage` and :mod:`app.modules.library.storage`: the papers
root is the only writable tree, every path is resolved before use, and ``..``
components or symlinks escaping the root are rejected.

Layout relative to the root (default ``<db_dir>/papers``):

    papers.db                               sidecar SQLite database
    <paper_id>/source/source.pdf            original PDF
    <paper_id>/source/source.html           arXiv HTML / LaTeXML source
    <paper_id>/source/source.xml            JATS XML source
    <paper_id>/pages/page-NNN.png           rendered page images (scans)
    <paper_id>/crops/<name>.png             composited figure/table/eq crops
    <paper_id>/cache/<sha256>.json          content-addressed LLM cache
    <paper_id>/explainers/<id>.html         compiled single-file artifact
    <paper_id>/explainers/<id>.public.html  strip-personal download variant
    <paper_id>/ir.json                      canonical 4-layer Paper IR
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any

_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,96}$")
_CROP_EXT_RE = re.compile(r"^[A-Za-z0-9]{1,8}$")


def clean_id(value: str, kind: str = "paper") -> str:
    """Validate a path-segment id (paper, explainer, chunk, figure...)."""
    cleaned = str(value or "").strip()
    if not _ID_RE.match(cleaned):
        raise ValueError(f"invalid {kind} id: {value!r}")
    return cleaned


def clean_crop_name(name: str) -> str:
    """Validate a relative crop filename (no separators or traversal)."""
    cleaned = str(name or "").strip()
    if (
        not cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or "\x00" in cleaned
        or cleaned in (".", "..")
        or not _CROP_EXT_RE.match(cleaned.rsplit(".", 1)[-1] if "." in cleaned else "")
    ):
        raise ValueError(f"invalid crop name: {name!r}")
    return cleaned


class PaperPaths:
    """Resolve managed paper paths without allowing escapes."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).expanduser().resolve()

    def ensure(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)

    @property
    def db_path(self) -> Path:
        return self.root / "papers.db"

    def managed_path(self, rel: str | Path) -> Path:
        if not str(rel).strip():
            raise ValueError("paper path must not be empty")
        candidate_rel = Path(rel)
        if candidate_rel.is_absolute():
            raise ValueError("paper path must be relative")
        candidate = (self.root / candidate_rel).resolve()
        try:
            candidate.relative_to(self.root)
        except ValueError as exc:
            raise ValueError(f"path escapes the papers root: {rel!r}") from exc
        return candidate

    def relative(self, path: str | Path) -> str:
        resolved = Path(path).expanduser().resolve()
        try:
            return resolved.relative_to(self.root).as_posix()
        except ValueError as exc:
            raise ValueError(f"path is outside the papers root: {path!r}") from exc

    def free_bytes(self) -> int:
        target = self.root if self.root.exists() else self.root.parent
        return shutil.disk_usage(target).free

    def paper_dir(self, paper_id: str) -> Path:
        path = self.managed_path(clean_id(paper_id, "paper"))
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _subdir(self, paper_id: str, name: str) -> Path:
        path = self.managed_path(f"{clean_id(paper_id, 'paper')}/{name}")
        path.mkdir(parents=True, exist_ok=True)
        return path

    def source_dir(self, paper_id: str) -> Path:
        return self._subdir(paper_id, "source")

    def pages_dir(self, paper_id: str) -> Path:
        return self._subdir(paper_id, "pages")

    def crops_dir(self, paper_id: str) -> Path:
        return self._subdir(paper_id, "crops")

    def cache_dir(self, paper_id: str) -> Path:
        return self._subdir(paper_id, "cache")

    def explainers_dir(self, paper_id: str) -> Path:
        return self._subdir(paper_id, "explainers")

    def source_pdf_path(self, paper_id: str) -> Path:
        return self.source_dir(paper_id) / "source.pdf"

    def source_html_path(self, paper_id: str) -> Path:
        return self.source_dir(paper_id) / "source.html"

    def source_xml_path(self, paper_id: str) -> Path:
        return self.source_dir(paper_id) / "source.xml"

    def ir_path(self, paper_id: str) -> Path:
        return self.paper_dir(paper_id) / "ir.json"

    def crop_path(self, paper_id: str, name: str) -> Path:
        cleaned = clean_crop_name(name)
        directory = self.crops_dir(paper_id)
        return directory / cleaned

    def page_image_path(self, paper_id: str, page: int) -> Path:
        return self.pages_dir(paper_id) / f"page-{int(page):03d}.png"

    def explainer_path(
        self, paper_id: str, explainer_id: str, *, public: bool = False
    ) -> Path:
        cleaned = clean_id(explainer_id, "explainer")
        suffix = ".public.html" if public else ".html"
        directory = self.explainers_dir(paper_id)
        return directory / f"{cleaned}{suffix}"

    def cache_path(self, paper_id: str, key: str) -> Path:
        cleaned = str(key or "").strip().lower()
        if not re.match(r"^[0-9a-f]{16,128}$", cleaned):
            raise ValueError(f"invalid cache key: {key!r}")
        directory = self.cache_dir(paper_id)
        return directory / f"{cleaned}.json"

    def read_cache(self, paper_id: str, key: str) -> Any | None:
        try:
            path = self.cache_path(paper_id, key)
        except ValueError:
            return None
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def write_cache(self, paper_id: str, key: str, value: Any) -> None:
        path = self.cache_path(paper_id, key)
        atomic_write_text(path, json.dumps(value, ensure_ascii=False))

    def atomic_write_bytes(self, path: Path, data: bytes) -> Path:
        resolved = self.managed_path(self.relative(path)) if path.is_absolute() else path
        resolved.parent.mkdir(parents=True, exist_ok=True)
        tmp = resolved.with_name(f".{resolved.name}.{os.getpid()}.{time.time_ns()}.tmp")
        try:
            tmp.write_bytes(data)
            os.replace(tmp, resolved)
        finally:
            if tmp.exists():
                tmp.unlink(missing_ok=True)
        return resolved

    def atomic_write_text(self, path: Path, text: str) -> Path:
        return self.atomic_write_bytes(path, text.encode("utf-8"))


def atomic_write_bytes(path: Path, data: bytes) -> Path:
    """Write ``data`` atomically even when ``path`` is outside a PaperPaths root."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
    return path


def atomic_write_text(path: Path, text: str) -> Path:
    return atomic_write_bytes(path, text.encode("utf-8"))


def content_cache_key(*parts: Any) -> str:
    """Stable sha256 cache key from bytes/strings/JSON-able values."""
    digest = hashlib.sha256()
    for part in parts:
        if isinstance(part, bytes):
            digest.update(part)
        elif isinstance(part, str):
            digest.update(part.encode("utf-8"))
        else:
            digest.update(json.dumps(part, sort_keys=True, default=str).encode("utf-8"))
        digest.update(b"\x00")
    return digest.hexdigest()


def resolve_papers_paths(settings=None, state_injected=None) -> PaperPaths:
    """Resolve the papers tree for ``settings`` (one shared resolver)."""
    if state_injected is not None:
        state_injected.ensure()
        return state_injected
    configured = str(getattr(settings, "papers_dir", "") or "").strip()
    if configured:
        paths = PaperPaths(configured)
        paths.ensure()
        return paths
    dir_name = str(getattr(settings, "papers_dir_name", "papers") or "papers")
    db_path = str(getattr(settings, "db_path", "") or "")
    if db_path == ":memory:" or "mode=memory" in db_path:
        scratch = Path(tempfile.mkdtemp(prefix="potaeto-papers-"))
        paths = PaperPaths(scratch / dir_name)
    elif db_path:
        root = Path(db_path).expanduser().parent / dir_name
        paths = PaperPaths(root)
    else:
        paths = PaperPaths(Path("data") / dir_name)
    paths.ensure()
    return paths


__all__ = [
    "PaperPaths",
    "atomic_write_bytes",
    "atomic_write_text",
    "clean_crop_name",
    "clean_id",
    "content_cache_key",
    "resolve_papers_paths",
]
