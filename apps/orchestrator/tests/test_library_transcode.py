"""Tests for the ffmpeg transcode service, plan verification, and worker.

Every test here injects a fake ``runner``; no test may shell out to ffmpeg.
"""

from __future__ import annotations

import io
import json
import struct
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.modules.library.repo import (
    AssetRepo,
    ChapterRepo,
    RecordingRepo,
    WorkRepo,
)
from app.modules.library.repo_ingest import ImportEventRepo, ImportRepo
from app.modules.library.repo_media_variants import MediaVariantRepo
from app.modules.library.capabilities import MediaCapabilities
from app.modules.library.ingest.worker import LibraryIngestWorker
from app.modules.library.probe import ProbeResult
from app.modules.library.settings import LibrarySettings
from app.modules.library.storage import LibraryPaths
from app.modules.library.transcode import (
    TranscodePlan,
    TranscodeService,
    TranscodeVerificationError,
    TranscodeWorker,
)
from app.modules.library.upload import stage_upload

MEASURED = {
    "input_i": "-21.4",
    "input_lra": "6.8",
    "input_tp": "-3.1",
    "input_thresh": "-31.9",
    "target_offset": "0.1",
}


def _pairs(argv: list[str]) -> set[tuple[str, str]]:
    return {(argv[index], argv[index + 1]) for index in range(len(argv) - 1)}


def _flag(argv: list[str], name: str) -> str | None:
    try:
        return argv[argv.index(name) + 1]
    except (ValueError, IndexError):
        return None


def _write_m4b(path: Path) -> None:
    """Minimal MP4 with ``moov`` before ``mdat`` (what +faststart guarantees)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(
        struct.pack(">I4s", 16, b"moov")
        + b"\x00" * 8
        + struct.pack(">I4s", 16, b"mdat")
        + b"\x00" * 8
    )


PLAYLIST = """#EXTM3U
#EXT-X-VERSION:7
#EXT-X-TARGETDURATION:10
#EXT-X-MAP:URI="init.mp4"
#EXTINF:10.0,
seg_0000.m4s
#EXT-X-ENDLIST
"""


def _write_hls(playlist: Path, text: str = PLAYLIST) -> None:
    hls = playlist.parent
    hls.mkdir(parents=True, exist_ok=True)
    (hls / "init.mp4").write_bytes(b"init")
    (hls / "seg_0000.m4s").write_bytes(b"segment")
    playlist.write_text(text, encoding="utf-8")


def _fake_runner(calls: list[list[str]], measured: dict | None = None):
    def runner(argv):
        argv = list(argv)
        calls.append(argv)
        if argv[-1] == "-":  # loudnorm measurement pass
            return subprocess.CompletedProcess(
                argv, 0, "", json.dumps(measured or MEASURED)
            )
        if _flag(argv, "-f") == "ipod":
            _write_m4b(Path(argv[-1]))
        elif _flag(argv, "-f") == "hls":
            _write_hls(Path(argv[-1]))
        return subprocess.CompletedProcess(argv, 0, "", "")

    return runner


def _settings(tmp_path) -> LibrarySettings:
    return LibrarySettings(root=tmp_path / "library")


def _service(db, tmp_path, *, runner=None, caps=None, probe_fn=None):
    return TranscodeService(
        db,
        _settings(tmp_path),
        caps or MediaCapabilities(),
        runner=runner,
        probe_fn=probe_fn or (lambda path: {"dts_time": 0.0}),
    )


def _seed_asset(db, tmp_path, *, source_ref: str | None = None):
    source = tmp_path / "source.m4b"
    source.write_bytes(b"source-bytes")
    work_id = WorkRepo(db).create(title="Seed Book", source="personal")
    recording_id = RecordingRepo(db).create(
        work_id, source="personal", title="Seed Book"
    )
    ChapterRepo(db).replace_for_recording(
        recording_id,
        [
            {"title": "One", "start_seconds": 0, "end_seconds": 30},
            {"title": "Two", "start_seconds": 30, "end_seconds": 60},
        ],
    )
    asset_id = AssetRepo(db).upsert(
        recording_id,
        source_kind="local",
        source_ref=source_ref or str(source),
        mime_type="audio/mp4",
        duration_seconds=60.0,
    )
    return asset_id, source


def test_plan_places_outputs_under_derived_asset_dir(db, tmp_path):
    service = _service(db, tmp_path)
    plan = service.plan(
        "a_example",
        tmp_path / "source.m4b",
        [{"title": "One", "start_seconds": 0, "end_seconds": 60}],
    )

    root = (tmp_path / "library" / "derived" / "a_example").resolve()
    assert isinstance(plan, TranscodePlan)
    assert plan.asset_id == "a_example"
    assert plan.m4b_path == root / "book.m4b"
    assert plan.hls_dir == root / "hls"
    assert plan.playlist_path == root / "hls" / "index.m3u8"
    assert plan.params_hash


def test_plan_hash_is_stable_for_same_inputs(db, tmp_path):
    service = _service(db, tmp_path)
    chapters = [{"title": "One", "start_seconds": 0, "end_seconds": 60}]
    first = service.plan("a_1", tmp_path / "source.m4b", chapters)
    second = service.plan("a_1", tmp_path / "source.m4b", chapters)
    assert first.params_hash == second.params_hash

    changed = service.plan(
        "a_1",
        tmp_path / "source.m4b",
        [{"title": "Renamed", "start_seconds": 0, "end_seconds": 60}],
    )
    assert changed.params_hash != first.params_hash


def test_measure_argv_uses_loudnorm_analysis(db, tmp_path):
    service = _service(db, tmp_path)
    argv = service.measure_argv(tmp_path / "source.m4b")
    pairs = _pairs(argv)

    assert ("-map", "0:a:0") in pairs
    assert ("-f", "null") in pairs
    assert argv[-1] == "-"
    filter_value = _flag(argv, "-af")
    assert filter_value is not None
    assert "loudnorm=I=-18:LRA=11:TP=-3" in filter_value
    assert "print_format=json" in filter_value
    assert "-copyts" not in argv


def test_render_argv_contains_required_encoder_flags(db, tmp_path):
    service = _service(db, tmp_path)
    out = tmp_path / "out" / "book.m4b"
    argv = service.build_m4b_argv(
        tmp_path / "source.m4b",
        out,
        [{"title": "One", "start_seconds": 0, "end_seconds": 60}],
        measured=MEASURED,
    )
    pairs = _pairs(argv)
    filter_value = _flag(argv, "-af")

    assert filter_value is not None
    assert (
        "aformat=channel_layouts=mono,"
        "loudnorm=I=-18:LRA=11:TP=-3:dual_mono=true:linear=true"
    ) in filter_value
    assert "measured_I=-21.4" in filter_value
    assert "measured_TP=-3.1" in filter_value
    assert "measured_LRA=6.8" in filter_value
    assert "measured_thresh=-31.9" in filter_value
    assert ("-ar", "44100") in pairs
    assert ("-ac", "1") in pairs
    assert ("-c:a", "aac") in pairs
    assert ("-profile:a", "aac_low") in pairs
    assert ("-b:a", "64k") in pairs
    assert ("-f", "ipod") in pairs
    assert ("-brand", "M4B") in pairs
    assert ("-movflags", "+faststart") in pairs
    assert ("-map", "0:a:0") in pairs
    assert "-copyts" not in argv
    assert argv[-1] == str(out)
    assert (out.parent / "book.chapters.txt").is_file()


def test_build_hls_argv_matches_research_flags(db, tmp_path):
    service = _service(db, tmp_path)
    hls = tmp_path / "hls"
    argv = service.build_hls_argv(tmp_path / "book.m4b", hls)
    pairs = _pairs(argv)

    assert ("-map", "0:a:0") in pairs
    assert ("-c:a", "copy") in pairs
    assert ("-f", "hls") in pairs
    assert ("-hls_time", "10") in pairs
    assert ("-hls_playlist_type", "vod") in pairs
    assert ("-hls_segment_type", "fmp4") in pairs
    assert ("-hls_fmp4_init_filename", "init.mp4") in pairs
    assert ("-hls_segment_filename", str(hls / "seg_%04d.m4s")) in pairs
    assert ("-hls_flags", "independent_segments+temp_file") in pairs
    assert ("-avoid_negative_ts", "make_zero") in pairs
    assert "-copyts" not in argv
    assert argv[-1] == str(hls / "index.m3u8")


def test_verify_accepts_a_well_formed_plan(db, tmp_path):
    hls = tmp_path / "hls"
    _write_hls(hls / "index.m3u8")
    m4b = tmp_path / "book.m4b"
    _write_m4b(m4b)
    paths = SimpleNamespace(
        playlist_path=hls / "index.m3u8", hls_dir=hls, m4b_path=m4b
    )

    _service(db, tmp_path).verify_plan(paths, lambda path: {"dts_time": 0.0})


def test_verify_rejects_missing_endlist(db, tmp_path):
    hls = tmp_path / "hls"
    _write_hls(hls / "index.m3u8", PLAYLIST.replace("#EXT-X-ENDLIST\n", ""))
    m4b = tmp_path / "book.m4b"
    _write_m4b(m4b)
    paths = SimpleNamespace(
        playlist_path=hls / "index.m3u8", hls_dir=hls, m4b_path=m4b
    )

    with pytest.raises(TranscodeVerificationError, match="ENDLIST"):
        _service(db, tmp_path).verify_plan(paths, lambda path: {"dts_time": 0.0})


def test_verify_rejects_negative_first_segment_dts(db, tmp_path):
    hls = tmp_path / "hls"
    _write_hls(hls / "index.m3u8")
    m4b = tmp_path / "book.m4b"
    _write_m4b(m4b)
    paths = SimpleNamespace(
        playlist_path=hls / "index.m3u8", hls_dir=hls, m4b_path=m4b
    )

    with pytest.raises(TranscodeVerificationError, match="dts_time"):
        _service(db, tmp_path).verify_plan(
            paths, lambda path: {"dts_time": -0.021333}
        )


def test_verify_rejects_moov_after_mdat(db, tmp_path):
    hls = tmp_path / "hls"
    _write_hls(hls / "index.m3u8")
    m4b = tmp_path / "book.m4b"
    m4b.write_bytes(
        struct.pack(">I4s", 16, b"mdat")
        + b"\x00" * 8
        + struct.pack(">I4s", 16, b"moov")
        + b"\x00" * 8
    )
    paths = SimpleNamespace(
        playlist_path=hls / "index.m3u8", hls_dir=hls, m4b_path=m4b
    )

    with pytest.raises(TranscodeVerificationError, match="moov"):
        _service(db, tmp_path).verify_plan(paths, lambda path: {"dts_time": 0.0})


def test_render_runs_measure_render_and_hls_then_records_variants(db, tmp_path):
    asset_id, source = _seed_asset(db, tmp_path)
    chapters = [
        {"title": "One", "start_seconds": 0, "end_seconds": 30},
        {"title": "Two", "start_seconds": 30, "end_seconds": 60},
    ]
    calls: list[list[str]] = []
    service = _service(db, tmp_path, runner=_fake_runner(calls))

    plan = service.render(asset_id, source, chapters)

    assert plan is not None
    assert len(calls) == 3
    assert calls[0][-1] == "-"
    assert _flag(calls[1], "-f") == "ipod"
    assert _flag(calls[2], "-f") == "hls"
    assert plan.m4b_path.is_file()
    assert plan.playlist_path.is_file()

    variants = MediaVariantRepo(db).get_for_asset(asset_id)
    assert set(variants) == {"m4b", "hls"}
    assert variants["m4b"]["status"] == "ready"
    assert variants["m4b"]["path"].endswith(f"derived/{asset_id}/book.m4b")
    assert variants["m4b"]["bytes"] > 0
    assert variants["hls"]["status"] == "ready"
    assert variants["hls"]["path"].endswith(f"derived/{asset_id}/hls/index.m3u8")
    assert variants["hls"]["bytes"] > 0


def test_render_without_ffmpeg_marks_job_blocked(db, tmp_path):
    asset_id, source = _seed_asset(db, tmp_path)
    repo = MediaVariantRepo(db)
    job_id = repo.enqueue(asset_id)
    service = _service(db, tmp_path, runner=None)

    assert service.render(asset_id, source, []) is None

    job = repo.get_job(job_id)
    assert job["status"] == "blocked"
    assert "ffmpeg" in job["error"].lower()


def test_render_with_missing_binary_marks_job_blocked(db, tmp_path):
    asset_id, source = _seed_asset(db, tmp_path)
    repo = MediaVariantRepo(db)
    job_id = repo.enqueue(asset_id)

    def missing_ffmpeg(argv):
        raise FileNotFoundError("ffmpeg")

    service = _service(db, tmp_path, runner=missing_ffmpeg)

    assert service.render(asset_id, source, []) is None

    job = repo.get_job(job_id)
    assert job["status"] == "blocked"
    assert "ffmpeg" in job["error"].lower()


def test_worker_finishes_job_and_writes_variants(db, tmp_path):
    asset_id, _source = _seed_asset(db, tmp_path)
    repo = MediaVariantRepo(db)
    job_id = repo.enqueue(asset_id)
    calls: list[list[str]] = []
    worker = TranscodeWorker(
        db,
        _settings(tmp_path),
        MediaCapabilities(),
        runner=_fake_runner(calls),
        probe_fn=lambda path: {"dts_time": 0.0},
        lease_owner="test-worker",
    )

    assert worker.run_once() == 1
    assert worker.run_once() == 0

    job = repo.get_job(job_id)
    assert job["status"] == "succeeded"
    assert job["progress"] == 100
    variants = repo.get_for_asset(asset_id)
    assert set(variants) == {"m4b", "hls"}
    assert len(calls) == 3


def test_worker_marks_job_blocked_without_ffmpeg(db, tmp_path):
    asset_id, _source = _seed_asset(db, tmp_path)
    repo = MediaVariantRepo(db)
    job_id = repo.enqueue(asset_id)
    worker = TranscodeWorker(
        db,
        _settings(tmp_path),
        MediaCapabilities(),
        runner=None,
        probe_fn=lambda path: {"dts_time": 0.0},
        lease_owner="test-worker",
    )

    assert worker.run_once() == 1
    job = repo.get_job(job_id)
    assert job["status"] == "blocked"
    assert "ffmpeg" in job["error"].lower()
    assert repo.get_for_asset(asset_id) == {}


def test_worker_records_failure_from_runner(db, tmp_path):
    asset_id, _source = _seed_asset(db, tmp_path)
    repo = MediaVariantRepo(db)
    job_id = repo.enqueue(asset_id)

    def broken_runner(argv):
        return subprocess.CompletedProcess(argv, 1, "", "encoder failed")

    worker = TranscodeWorker(
        db,
        _settings(tmp_path),
        MediaCapabilities(),
        runner=broken_runner,
        probe_fn=lambda path: {"dts_time": 0.0},
        lease_owner="test-worker",
    )

    assert worker.run_once() == 1
    job = repo.get_job(job_id)
    assert job["status"] == "failed"
    assert "encoder failed" in job["error"]


def test_worker_marks_job_failed_when_verification_fails(db, tmp_path):
    asset_id, _source = _seed_asset(db, tmp_path)
    repo = MediaVariantRepo(db)
    job_id = repo.enqueue(asset_id)

    def bad_hls_runner(argv):
        argv = list(argv)
        if argv[-1] == "-":
            return subprocess.CompletedProcess(argv, 0, "", json.dumps(MEASURED))
        if _flag(argv, "-f") == "ipod":
            _write_m4b(Path(argv[-1]))
        elif _flag(argv, "-f") == "hls":
            _write_hls(
                Path(argv[-1]),
                PLAYLIST.replace("#EXT-X-ENDLIST\n", ""),
            )
        return subprocess.CompletedProcess(argv, 0, "", "")

    worker = TranscodeWorker(
        db,
        _settings(tmp_path),
        MediaCapabilities(),
        runner=bad_hls_runner,
        probe_fn=lambda path: {"dts_time": 0.0},
        lease_owner="test-worker",
    )

    assert worker.run_once() == 1
    job = repo.get_job(job_id)
    assert job["status"] == "failed"
    assert "ENDLIST" in job["error"]
    assert repo.get_for_asset(asset_id) == {}


def _fake_probe(path, caps):
    return ProbeResult(duration_seconds=12.5, title=path.stem)


def test_upload_enqueues_transcode_job(db, tmp_path):
    paths = LibraryPaths(tmp_path / "library")
    paths.ensure()
    settings = LibrarySettings(root=tmp_path / "library")
    staged = stage_upload(
        io.BytesIO(b"x" * 4096), "book.mp3", settings=settings, paths=paths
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
        },
    )

    worker = LibraryIngestWorker(
        db, settings, MediaCapabilities(), probe_fn=_fake_probe
    )
    assert worker.run_once() == 1
    assert imports.get(import_id)["status"] == "succeeded"

    asset = AssetRepo(db).list_for_recording(
        db.execute("SELECT id FROM recordings").fetchone()["id"]
    )[0]
    jobs = MediaVariantRepo(db).list_jobs_for_asset(asset["id"])
    assert len(jobs) == 1
    assert jobs[0]["status"] == "queued"


def test_upload_enqueue_failure_does_not_block_publish(db, tmp_path, monkeypatch):
    paths = LibraryPaths(tmp_path / "library")
    paths.ensure()
    settings = LibrarySettings(root=tmp_path / "library")
    staged = stage_upload(
        io.BytesIO(b"x" * 4096), "book.mp3", settings=settings, paths=paths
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
        },
    )
    worker = LibraryIngestWorker(
        db, settings, MediaCapabilities(), probe_fn=_fake_probe
    )

    def broken_enqueue(*args, **kwargs):
        raise RuntimeError("queue unavailable")

    monkeypatch.setattr(worker.transcodes, "enqueue", broken_enqueue)
    assert worker.run_once() == 1

    assert imports.get(import_id)["status"] == "succeeded"
    events = ImportEventRepo(db).after(import_id)
    assert "transcode_error" in [event["kind"] for event in events]


def test_single_file_scan_enqueues_transcode_job(db, tmp_path):
    root = tmp_path / "recordings"
    book = root / "Single Book"
    book.mkdir(parents=True)
    (book / "01.mp3").write_bytes(b"x" * 2048)

    imports = ImportRepo(db)
    imports.create("scan", params={"roots": [str(root)]})
    worker = LibraryIngestWorker(
        db,
        LibrarySettings(root=tmp_path / "library", scan_roots=(root,)),
        MediaCapabilities(),
        probe_fn=_fake_probe,
    )
    assert worker.run_once() == 1

    asset = AssetRepo(db).list_for_recording(
        db.execute("SELECT id FROM recordings").fetchone()["id"]
    )[0]
    jobs = MediaVariantRepo(db).list_jobs_for_asset(asset["id"])
    assert len(jobs) == 1
    assert jobs[0]["status"] == "queued"


def test_multi_file_scan_does_not_enqueue_transcode_job(db, tmp_path):
    root = tmp_path / "recordings"
    book = root / "Many Files"
    book.mkdir(parents=True)
    for name in ("01.mp3", "02.mp3"):
        (book / name).write_bytes(b"x" * 2048)

    imports = ImportRepo(db)
    imports.create("scan", params={"roots": [str(root)]})
    worker = LibraryIngestWorker(
        db,
        LibrarySettings(root=tmp_path / "library", scan_roots=(root,)),
        MediaCapabilities(),
        probe_fn=_fake_probe,
    )
    assert worker.run_once() == 1

    assert db.execute("SELECT COUNT(*) FROM transcode_jobs").fetchone()[0] == 0
