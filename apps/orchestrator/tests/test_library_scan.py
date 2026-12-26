"""Tests for folder scanning and grouping of personal recordings."""

from __future__ import annotations

from app.modules.library.capabilities import MediaCapabilities
from app.modules.library.probe import ProbeResult
from app.modules.library.scan import scan_roots


def _fake_probe(path, caps):
    return ProbeResult(duration_seconds=10.0, title=path.stem)


def test_folder_becomes_one_group_in_natural_order(tmp_path):
    book = tmp_path / "My Book"
    book.mkdir()
    for name in ("10.mp3", "02.mp3", "01.mp3"):
        (book / name).write_bytes(b"x" * 2048)
    plan = scan_roots([tmp_path], caps=MediaCapabilities(), probe_fn=_fake_probe)
    assert len(plan.groups) == 1
    group = plan.groups[0]
    assert group.title == "My Book"
    assert [f.path.name for f in group.files] == ["01.mp3", "02.mp3", "10.mp3"]


def test_hidden_and_non_audio_files_are_skipped(tmp_path):
    book = tmp_path / "Book"
    book.mkdir()
    (book / "01.mp3").write_bytes(b"x" * 2048)
    (book / ".hidden.mp3").write_bytes(b"x" * 2048)
    (book / "cover.jpg").write_bytes(b"x" * 2048)
    (book / "notes.txt").write_text("notes")
    plan = scan_roots([tmp_path], caps=MediaCapabilities(), probe_fn=_fake_probe)
    assert [f.path.name for f in plan.groups[0].files] == ["01.mp3"]


def test_tags_override_folder_name(tmp_path):
    book = tmp_path / "folder-name"
    book.mkdir()
    (book / "01.mp3").write_bytes(b"x" * 2048)

    def _tagged(path, caps):
        return ProbeResult(
            duration_seconds=10.0, title="Tagged Chapter", artist="Tagged Author",
            album="Tagged Album",
        )

    plan = scan_roots([tmp_path], caps=MediaCapabilities(), probe_fn=_tagged)
    group = plan.groups[0]
    assert group.title == "Tagged Album"
    assert group.author == "Tagged Author"
    assert group.files[0].title == "Tagged Chapter"


def test_symlink_outside_root_is_skipped(tmp_path):
    outside = tmp_path / "outside.mp3"
    outside.write_bytes(b"x" * 2048)
    root = tmp_path / "root"
    root.mkdir()
    (root / "link.mp3").symlink_to(outside)
    plan = scan_roots([root], caps=MediaCapabilities(), probe_fn=_fake_probe)
    assert plan.groups == []


def test_loose_files_in_root_become_one_group(tmp_path):
    for name in ("b.mp3", "a.mp3"):
        (tmp_path / name).write_bytes(b"x" * 2048)
    plan = scan_roots([tmp_path], caps=MediaCapabilities(), probe_fn=_fake_probe)
    assert len(plan.groups) == 1
    assert [f.path.name for f in plan.groups[0].files] == ["a.mp3", "b.mp3"]
