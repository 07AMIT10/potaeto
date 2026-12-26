"""Single-request upload staging into ``incoming/``."""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from app.db.repositories.base import new_id
from app.modules.library.settings import LibrarySettings
from app.modules.library.storage import LibraryPaths

_SAFE = re.compile(r"[^A-Za-z0-9._ -]+")


class UploadError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class StagedUpload:
    path: Path
    sha256: str
    bytes: int
    original_filename: str


def safe_filename(name: str) -> str:
    base = Path(str(name).replace("\\", "/")).name
    base = base.replace("\x00", "")
    base = _SAFE.sub("_", base).strip(" .")
    if not base or base in {".", ".."}:
        return "upload"
    return base[:120]


def stage_upload(
    fileobj: BinaryIO,
    filename: str,
    *,
    settings: LibrarySettings,
    paths: LibraryPaths,
    chunk_size: int = 1024 * 1024,
) -> StagedUpload:
    paths.ensure()
    incoming = paths.root / "incoming"
    original = safe_filename(filename)
    temp = incoming / f"{new_id('up')}.part"
    hasher = hashlib.sha256()
    total = 0
    try:
        with temp.open("wb") as out:
            while True:
                chunk = fileobj.read(chunk_size)
                if not chunk:
                    break
                total += len(chunk)
                if total > settings.max_upload_bytes:
                    raise UploadError(
                        "too_large",
                        f"upload exceeds {settings.max_upload_bytes} bytes",
                    )
                hasher.update(chunk)
                out.write(chunk)
        final = incoming / f"{temp.stem}-{original}"
        os.replace(temp, final)
        return StagedUpload(
            path=final,
            sha256=hasher.hexdigest(),
            bytes=total,
            original_filename=original,
        )
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
