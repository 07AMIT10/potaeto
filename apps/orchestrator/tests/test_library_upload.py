"""Tests for the upload staging path."""

from __future__ import annotations

import hashlib
import io

import pytest

from app.modules.library.settings import LibrarySettings
from app.modules.library.storage import LibraryPaths
from app.modules.library.upload import UploadError, safe_filename, stage_upload


def test_stage_upload_hashes_and_moves_file(tmp_path):
    data = b"abc" * 1000
    settings = LibrarySettings(root=tmp_path, max_upload_bytes=10_000)
    staged = stage_upload(
        io.BytesIO(data), "../evil name.mp3", settings=settings,
        paths=LibraryPaths(tmp_path),
    )
    assert staged.bytes == len(data)
    assert staged.sha256 == hashlib.sha256(data).hexdigest()
    assert staged.path.is_file()
    assert ".." not in staged.path.name
    assert staged.path.name.endswith(".mp3")


def test_oversized_upload_is_rejected_and_cleaned(tmp_path):
    settings = LibrarySettings(root=tmp_path, max_upload_bytes=100)
    paths = LibraryPaths(tmp_path)
    with pytest.raises(UploadError) as exc:
        stage_upload(io.BytesIO(b"x" * 101), "big.mp3", settings=settings, paths=paths)
    assert exc.value.code == "too_large"
    assert list((tmp_path / "incoming").glob("*")) == []


def test_safe_filename_strips_components():
    assert safe_filename("../../etc/passwd") == "passwd"
    assert safe_filename("  ..  ") == "upload"
    assert safe_filename("chapter 01.mp3") == "chapter 01.mp3"
