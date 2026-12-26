"""Tests for the durable library ingest worker."""

from __future__ import annotations

import io

from app.modules.library.repo import AssetRepo, ChapterRepo, WorkRepo
from app.modules.library.repo_ingest import ImportEventRepo, ImportRepo
from app.modules.library.capabilities import MediaCapabilities
from app.modules.library.ingest.worker import LibraryIngestWorker
from app.modules.library.probe import ProbeResult
from app.modules.library.settings import LibrarySettings
from app.modules.library.storage import LibraryPaths
from app.modules.library.upload import stage_upload


def _fake_probe(path, caps):
    return ProbeResult(duration_seconds=12.5, title=path.stem)


def _worker(db, tmp_path, roots):
    settings = LibrarySettings(root=tmp_path / "library", scan_roots=tuple(roots))
    return LibraryIngestWorker(
        db, settings, MediaCapabilities(), probe_fn=_fake_probe
    )


def test_scan_import_creates_work_recording_and_chapters(db, tmp_path):
    root = tmp_path / "recordings"
    book = root / "The Example Book"
    book.mkdir(parents=True)
    for name in ("02.mp3", "01.mp3"):
        (book / name).write_bytes(b"x" * 2048)

    imports = ImportRepo(db)
    import_id = imports.create("scan", params={"roots": [str(root)]})
    worker = _worker(db, tmp_path, [root])
    assert worker.run_once() == 1

    row = imports.get(import_id)
    assert row["status"] == "succeeded"
    works = WorkRepo(db).list()
    assert len(works) == 1
    assert works[0]["title"] == "The Example Book"
    assert works[0]["chapter_count"] == 2
    chapters = ChapterRepo(db).list_for_recording(
        db.execute("SELECT id FROM recordings").fetchone()["id"]
    )
    assert [c["title"] for c in chapters] == ["Chapter 1", "Chapter 2"]
    assert ImportEventRepo(db).after(import_id)


def test_scan_uses_filename_numbers_when_files_share_an_album_title(db, tmp_path):
    root = tmp_path / "recordings"
    book = root / "Tagged Book"
    book.mkdir(parents=True)
    for name in ("002.mp3", "004.mp3"):
        (book / name).write_bytes(b"x" * 2048)

    def album_probe(path, caps):
        return ProbeResult(duration_seconds=12.5, title="Same Album Title")

    settings = LibrarySettings(root=tmp_path / "library", scan_roots=(root,))
    worker = LibraryIngestWorker(
        db, settings, MediaCapabilities(), probe_fn=album_probe
    )
    imports = ImportRepo(db)
    imports.create("scan", params={"roots": [str(root)]})
    worker.run_once()

    recording = db.execute("SELECT id FROM recordings").fetchone()
    chapters = ChapterRepo(db).list_for_recording(recording["id"])
    assert [chapter["title"] for chapter in chapters] == [
        "Chapter 2",
        "Chapter 4",
    ]


def test_rescan_reuses_the_existing_work_and_recording(db, tmp_path):
    root = tmp_path / "recordings"
    book = root / "The Example Book"
    book.mkdir(parents=True)
    for name in ("01.mp3", "02.mp3"):
        (book / name).write_bytes(b"x" * 2048)

    imports = ImportRepo(db)
    worker = _worker(db, tmp_path, [root])
    imports.create("scan", params={"roots": [str(root)]})
    worker.run_once()

    works = WorkRepo(db).list()
    assert len(works) == 1
    work_id = works[0]["id"]
    recording = db.execute(
        "SELECT id FROM recordings WHERE work_id = ?", (work_id,)
    ).fetchone()
    assert recording is not None
    recording_id = recording["id"]
    asset_ids = {
        row["id"] for row in AssetRepo(db).list_for_recording(recording_id)
    }

    imports.create("scan", params={"roots": [str(root)]})
    worker.run_once()

    works = WorkRepo(db).list()
    assert len(works) == 1
    assert works[0]["id"] == work_id
    recordings = db.execute(
        "SELECT id FROM recordings WHERE work_id = ?", (work_id,)
    ).fetchall()
    assert [row["id"] for row in recordings] == [recording_id]
    assert {
        row["id"] for row in AssetRepo(db).list_for_recording(recording_id)
    } == asset_ids


def test_upload_import_moves_file_and_creates_asset(db, tmp_path):
    paths = LibraryPaths(tmp_path / "library")
    paths.ensure()
    settings = LibrarySettings(root=tmp_path / "library")
    staged = stage_upload(
        io.BytesIO(b"x" * 4096), "chapter-01.mp3", settings=settings, paths=paths
    )
    imports = ImportRepo(db)
    import_id = imports.create(
        "upload",
        params={
            "staged_path": str(staged.path),
            "sha256": staged.sha256,
            "bytes": staged.bytes,
            "filename": staged.original_filename,
            "title": "Uploaded Book",
            "author": "Owner",
        },
    )
    worker = LibraryIngestWorker(db, settings, MediaCapabilities(), probe_fn=_fake_probe)
    assert worker.run_once() == 1

    assert imports.get(import_id)["status"] == "succeeded"
    work = WorkRepo(db).list()[0]
    assert work["title"] == "Uploaded Book"
    asset = AssetRepo(db).list_for_recording(
        db.execute("SELECT id FROM recordings").fetchone()["id"]
    )[0]
    assert asset["source_kind"] == "local"
    assert asset["source_ref"].startswith("works/")
    assert paths.managed_path(asset["source_ref"]).is_file()
    assert not staged.path.exists()


def test_no_queued_import_returns_zero(db, tmp_path):
    worker = _worker(db, tmp_path, [])
    assert worker.run_once() == 0


def test_import_respects_requesting_user(db, tmp_path):
    root = tmp_path / "recordings"
    book = root / "Scoped Book"
    book.mkdir(parents=True)
    (book / "01.mp3").write_bytes(b"x" * 2048)
    imports = ImportRepo(db)
    import_id = imports.create(
        "scan", params={"roots": [str(root)]}, user_id="u1"
    )
    _worker(db, tmp_path, [root]).run_once()
    work = WorkRepo(db).list(user_id="u1")[0]
    assert work["user_id"] == "u1"
    assert imports.get(import_id)["status"] == "succeeded"
