"""Tests for the managed library path resolver."""

from __future__ import annotations

import pytest

from app.modules.library.storage import LibraryPaths


def test_ensure_creates_subdirectories(tmp_path):
    paths = LibraryPaths(tmp_path / "library")
    paths.ensure()
    for name in ("incoming", "works", "tmp"):
        assert (tmp_path / "library" / name).is_dir()


def test_managed_path_rejects_traversal(tmp_path):
    paths = LibraryPaths(tmp_path)
    with pytest.raises(ValueError):
        paths.managed_path("../escape.mp3")
    with pytest.raises(ValueError):
        paths.managed_path("/etc/passwd")
    with pytest.raises(ValueError):
        paths.managed_path("")


def test_managed_path_accepts_nested(tmp_path):
    paths = LibraryPaths(tmp_path)
    assert paths.managed_path("works/w_1/01.mp3") == tmp_path / "works/w_1/01.mp3"


def test_symlink_escape_is_rejected(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "link").symlink_to(outside, target_is_directory=True)
    paths = LibraryPaths(root)
    with pytest.raises(ValueError):
        paths.managed_path("link/secret.mp3")


def test_relative_round_trip(tmp_path):
    paths = LibraryPaths(tmp_path)
    nested = tmp_path / "works" / "w_1" / "01.mp3"
    nested.parent.mkdir(parents=True)
    nested.write_bytes(b"x")
    assert paths.relative(nested) == "works/w_1/01.mp3"
    assert paths.managed_path(paths.relative(nested)) == nested


def test_free_bytes_returns_positive(tmp_path):
    paths = LibraryPaths(tmp_path)
    assert paths.free_bytes() > 0
