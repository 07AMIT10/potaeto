"""Async wrapper around the bounded :mod:`pdf_worker` subprocess.

All rasterization/PDF parsing happens in a short-lived ``nice -n 10`` worker
so the core API process stays bounded. The wrapper validates the input cap,
enforces a timeout, kills runaway workers, and normalizes the partial Layer-0
IR returned by the worker (paths relative to the paper directory).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

from app.modules.papers.settings import PaperLimits
from app.modules.papers.storage import PaperPaths

_WORKER_PATH = Path(__file__).with_name("pdf_worker.py")


class PaperParseError(RuntimeError):
    """Raised when the PDF worker fails, times out, or returns invalid data."""


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _worker_command() -> list[str]:
    python = sys.executable or "python3"
    base = [python, str(_WORKER_PATH)]
    nice = shutil.which("nice")
    if nice:
        return [nice, "-n", "10", *base]
    return base


async def parse_pdf(
    pdf_path: Path | str,
    paths: PaperPaths,
    paper_id: str,
    *,
    limits: PaperLimits | None = None,
    render_pages: bool = True,
) -> dict[str, Any]:
    """Parse a PDF into partial Layer-0 IR via a bounded worker subprocess."""
    limits = limits or PaperLimits()
    source = Path(pdf_path)
    try:
        source = source.expanduser().resolve()
    except OSError as exc:
        raise PaperParseError(f"PDF path could not be resolved: {exc}") from exc
    if not source.exists() or not source.is_file():
        raise PaperParseError("PDF file not found")
    size = source.stat().st_size
    if size <= 0:
        raise PaperParseError("PDF file is empty")
    if size > int(limits.max_pdf_bytes):
        raise PaperParseError(
            f"PDF is too large ({size} bytes; cap is {limits.max_pdf_bytes} bytes)"
        )
    try:
        with source.open("rb") as handle:
            head = handle.read(1024)
    except OSError as exc:
        raise PaperParseError(f"PDF could not be read: {type(exc).__name__}") from exc
    if not head.lstrip(b"\xef\xbb\xbf \t\r\n").startswith(b"%PDF-"):
        raise PaperParseError("input is not a PDF (missing %PDF- header)")

    out_dir = paths.paper_dir(paper_id)
    paths.crops_dir(paper_id)
    paths.pages_dir(paper_id)

    payload = {
        "pdf_path": str(source),
        "out_dir": str(out_dir),
        "paper_id": paper_id,
        "dpi": int(limits.figure_dpi),
        "page_dpi": int(limits.page_dpi),
        "max_pages": int(limits.max_pages),
        "max_figures": max(int(limits.max_figures), 24),
        "render_pages": bool(render_pages),
    }
    env = {
        key: value
        for key, value in os.environ.items()
        if key
        in {
            "PATH",
            "HOME",
            "LANG",
            "LC_ALL",
            "PYTHONPATH",
            "TMPDIR",
            "TEMP",
            "TMP",
            "PYTHONIOENCODING",
        }
    }
    env.setdefault("PYTHONIOENCODING", "utf-8")
    if not _WORKER_PATH.exists():
        raise PaperParseError("PDF worker script is missing")

    try:
        process = await asyncio.create_subprocess_exec(
            *_worker_command(),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            cwd=str(out_dir),
        )
    except OSError as exc:
        raise PaperParseError(
            f"could not launch PDF worker: {type(exc).__name__}: {exc}"
        ) from exc

    timeout = max(1.0, float(limits.timeout_sec or 120.0))
    try:
        stdout, stderr = await asyncio.wait_for(
            process.communicate(json.dumps(payload).encode("utf-8")),
            timeout=timeout,
        )
    except asyncio.TimeoutError as exc:
        try:
            process.kill()
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(process.wait(), timeout=5.0)
        except (asyncio.TimeoutError, ProcessLookupError):
            pass
        raise PaperParseError(
            f"PDF parsing timed out after {int(timeout)}s for {size} byte PDF"
        ) from exc

    stderr_text = (stderr or b"").decode("utf-8", errors="replace").strip()
    if process.returncode == 3:
        raise PaperParseError(
            stderr_text
            or "PyMuPDF is not installed in this Python environment; install pymupdf"
        )
    if process.returncode != 0:
        detail = stderr_text[-600:] if stderr_text else "no worker diagnostics"
        raise PaperParseError(
            f"PDF worker failed (exit {process.returncode}): {detail}"
        )
    try:
        parsed = json.loads((stdout or b"").decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise PaperParseError(
            f"PDF worker returned invalid JSON: {type(exc).__name__}"
        ) from exc
    if not isinstance(parsed, dict):
        raise PaperParseError("PDF worker returned an unexpected payload")

    sha256 = await asyncio.to_thread(_sha256_file, source)
    parsed["paper_id"] = paper_id
    metadata = parsed.get("metadata") if isinstance(parsed.get("metadata"), dict) else {}
    metadata["pdf_sha256"] = sha256
    metadata["source_kind"] = "pdf"
    for key in ("title", "abstract", "year", "venue", "doi", "arxiv_id"):
        if not isinstance(metadata.get(key), str):
            metadata[key] = str(metadata.get(key) or "")
    if not isinstance(metadata.get("authors"), list):
        metadata["authors"] = []
    if not isinstance(metadata.get("categories"), list):
        metadata["categories"] = []
    parsed["metadata"] = metadata

    source_block = parsed.get("source") if isinstance(parsed.get("source"), dict) else {}
    source_block["kind"] = "pdf"
    source_block["parser"] = "pdf_worker"
    warnings = [str(w) for w in (source_block.get("warnings") or []) if str(w)]
    warnings.extend(str(w) for w in (parsed.get("warnings") or []) if str(w))
    # Preserve order, drop duplicates.
    seen_w: set[str] = set()
    source_block["warnings"] = [
        w for w in warnings if not (w in seen_w or seen_w.add(w))
    ]
    parsed["source"] = source_block

    # Ensure every Layer-0 collection exists with the expected container type.
    for key in ("pages", "sections", "blocks", "figures", "tables", "equations", "references"):
        if not isinstance(parsed.get(key), list):
            parsed[key] = []
    parsed.setdefault("provenance", {})
    if isinstance(parsed["provenance"], dict):
        parsed["provenance"].setdefault("parser_version", "papers-v1")
        parsed["provenance"].setdefault("warnings", [])
    return parsed


__all__ = ["PaperParseError", "parse_pdf"]
