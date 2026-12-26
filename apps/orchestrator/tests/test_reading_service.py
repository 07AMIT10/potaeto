"""Reading service: import, ingest, staleness, plans, and payloads."""

from __future__ import annotations

import json
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.modules.library.repo import AssetRepo, ChapterRepo, RecordingRepo, WorkRepo
from app.modules.library.repo_listening import ProgressRepo as ListeningProgressRepo
from app.modules.library.repo_reading import TextSourceRepo
from app.db.repositories.users import UserRepo
from app.modules.library.reading.kindle import make_sample_sidecar, read_azw3f_bytes
from app.modules.library.reading.service import ReadingService
from app.modules.library.reading.settings import ReadingSettings
from app.modules.library.reading.text import Paragraph, TextChapter, TextMap, write_text_map

FIXTURES = Path(__file__).parent / "fixtures" / "reading"
MINI_EPUB = FIXTURES / "mini.epub"


def _settings(tmp_path: Path, **overrides) -> ReadingSettings:
    books = tmp_path / "books"
    books.mkdir(exist_ok=True)
    root = tmp_path / "reading"
    values = {
        "enabled": True,
        "root": root,
        "scan_roots": (books,),
        "kindleunpack": None,
        "kindle_template": None,
        "kindle_annotation_template": None,
        "recall_max_seconds": 120.0,
        "recall_default_seconds": 45.0,
        "stale_after_seconds": 86_400.0,
        "sync_secret": "test-secret",
        "sync_token_ttl_seconds": 300.0,
    }
    values.update(overrides)
    return ReadingSettings(**values)


def _ensure_user(db, user_id: str) -> None:
    repo = UserRepo(db)
    if repo.get(user_id) is None:
        repo.create(user_id, user_id=user_id)


def _seed_work(
    db,
    *,
    user_id: str = "u1",
    title: str = "Example Book",
    total_seconds: float = 0,
):
    _ensure_user(db, user_id)
    work_id = WorkRepo(db).create(title=title, author="Example Author", user_id=user_id)
    recording_id = RecordingRepo(db).create(work_id, source="personal", title="Audio")
    asset_id = AssetRepo(db).upsert(
        recording_id,
        source_kind="local",
        source_ref=f"works/{work_id}/book.m4b",
        duration_seconds=total_seconds,
    )
    return work_id, recording_id, asset_id


def _text_map(work_id: str, *, narrated=(True, True, True), asin=None) -> TextMap:
    chapters = []
    for no in (1, 2, 3):
        start = (no - 1) * 100
        chapters.append(
            TextChapter(
                chapter_no=no,
                title=f"Chapter {no}",
                level=2,
                narrated=narrated[no - 1],
                start_char=start,
                end_char=start + 100,
                start_byte=start,
                end_byte=start + 100,
                book_chapter_no=no,
                paragraphs=[
                    Paragraph(start_char=start, start_byte=start, text=f"P{no}.1"),
                    Paragraph(
                        start_char=start + 50,
                        start_byte=start + 50,
                        text=f"P{no}.2",
                    ),
                ],
            )
        )
    return TextMap(
        work_id=work_id,
        format="azw3",
        title="Example Book",
        author="Example Author",
        asin=asin,
        total_chars=300,
        total_bytes=300,
        chapters=chapters,
    )


def _seed_text(
    db,
    settings: ReadingSettings,
    work_id: str,
    user_id: str = "u1",
    *,
    narrated=(True, True, True),
    asin=None,
) -> TextSourceRepo:
    _ensure_user(db, user_id)
    repo = TextSourceRepo(db)
    text_map = _text_map(work_id, narrated=narrated, asin=asin)
    relative = f"{work_id}/azw3/map.json"
    write_text_map(Path(settings.root) / relative, text_map)
    repo.upsert(
        user_id,
        work_id,
        format="azw3",
        source_path="book.azw3",
        cache_path=relative,
        title=text_map.title,
        author=text_map.author,
        asin=asin or text_map.asin,
        total_chars=text_map.total_chars,
        total_bytes=text_map.total_bytes,
        chapter_count=len(text_map.chapters),
    )
    return repo


def test_import_text_is_idempotent_and_scoped(tmp_path: Path, db) -> None:
    settings = _settings(tmp_path)
    service = ReadingService(db, settings=settings)
    work_id, _, _ = _seed_work(db, total_seconds=300)
    shutil.copyfile(MINI_EPUB, settings.scan_roots[0] / "mini.epub")

    source = service.import_text("u1", work_id, "mini.epub")
    assert source.format == "epub"
    assert source.chapter_count == 3
    assert source.source_path == "mini.epub"
    assert (Path(settings.root) / source.cache_path).is_file()
    again = service.import_text("u1", work_id, "mini.epub")
    assert again.id == source.id

    outside = tmp_path / "outside.epub"
    shutil.copyfile(MINI_EPUB, outside)
    with pytest.raises(ValueError, match="outside"):
        service.import_text("u1", work_id, outside)
    with pytest.raises(ValueError, match="outside"):
        service.import_text("u1", work_id, "../outside.epub")
    with pytest.raises(ValueError, match="outside"):
        service.import_text("u1", work_id, "missing.epub")


def test_ingest_kindle_and_audio_status(tmp_path: Path, db) -> None:
    settings = _settings(tmp_path)
    service = ReadingService(db, settings=settings)
    work_id, _, _ = _seed_work(db, total_seconds=300)
    _seed_text(db, settings, work_id)

    kindle = service.ingest_kindle("u1", work_id, lpr=150)
    assert kindle.position_kind == "lpr"
    assert kindle.chapter_no == 2
    assert kindle.chapter_fraction == 0.5

    status = service.status("u1", work_id)
    assert status["has_text"] is True
    assert status["kindle"]["lpr"] == 150
    assert status["mapped"]["chapter_title"] == "Chapter 2"
    assert status["mapped"]["mapped_audio_seconds"] == 150
    assert status["mapped"]["recall_seconds"] == 50
    assert status["mapped"]["audio_seconds"] == 100
    assert status["stale"] is False

    audio = service.ingest_audio("u1", work_id, 200)
    assert audio.position_kind == "audio_seconds"
    status = service.status("u1", work_id)
    assert status["audio"]["position_seconds"] == 200
    assert status["audio"]["percent"] == pytest.approx(66.667, abs=0.01)


def test_stale_kindle_position_is_flagged(tmp_path: Path, db) -> None:
    settings = _settings(tmp_path)
    service = ReadingService(db, settings=settings)
    work_id, _, _ = _seed_work(db, total_seconds=300)
    _seed_text(db, settings, work_id)
    old = (datetime.now(UTC) - timedelta(hours=25)).replace(microsecond=0).isoformat()
    service.ingest_kindle("u1", work_id, lpr=150, captured_at=old)

    status = service.status("u1", work_id)
    assert status["stale"] is True
    assert "stale" in status["message"].lower()


def test_auto_plan_chooses_audio_then_kindle(tmp_path: Path, db) -> None:
    settings = _settings(tmp_path)
    service = ReadingService(db, settings=settings)
    work_id, _, _ = _seed_work(db, total_seconds=300)
    _seed_text(db, settings, work_id)
    service.ingest_kindle(
        "u1", work_id, lpr=150, captured_at="2026-11-23T10:00:00Z"
    )

    plan = service.plan("u1", work_id, direction="auto")
    assert plan["direction"] == "to_audio"
    assert plan["action"] == "play_audio"
    assert plan["audio_seconds"] == 100
    assert plan["mapped_audio_seconds"] == 150
    assert plan["recall_seconds"] == 50

    service.ingest_audio(
        "u1",
        work_id,
        200,
        captured_at="2026-11-23T11:00:00Z",
    )
    plan = service.plan("u1", work_id, direction="auto")
    assert plan["direction"] == "to_kindle"
    assert plan["action"] == "write_kindle"
    assert plan["lpr"] == 200
    assert plan["applied"] is False


def test_plan_refuses_a_non_narrated_chapter(tmp_path: Path, db) -> None:
    settings = _settings(tmp_path)
    service = ReadingService(db, settings=settings)
    work_id, _, _ = _seed_work(db, total_seconds=300)
    _seed_text(db, settings, work_id, narrated=(True, False, True))
    service.ingest_kindle("u1", work_id, lpr=150)

    plan = service.plan("u1", work_id, direction="to_audio")
    assert plan["action"] == "none"
    assert plan["reason"] == "not_narrated"
    assert "does not narrate" in plan["message"]


def test_missing_text_and_audio_are_reported(tmp_path: Path, db) -> None:
    settings = _settings(tmp_path)
    service = ReadingService(db, settings=settings)
    work_id, _, _ = _seed_work(db, total_seconds=0)

    plan = service.plan("u1", work_id, direction="to_audio")
    assert plan["action"] == "none"
    assert plan["reason"] == "no_text_source"

    _seed_text(db, settings, work_id)
    service.ingest_kindle("u1", work_id, lpr=150)
    plan = service.plan("u1", work_id, direction="to_audio")
    assert plan["action"] == "none"
    assert plan["reason"] == "no_audio"

    # A work with no audio still stores and reads Kindle progress.
    assert service.progress.get("u1", work_id, "kindle").position_value == 150


def test_to_kindle_payload_and_template_honesty(tmp_path: Path, db) -> None:
    template = tmp_path / "template.azw3f"
    template.write_bytes(make_sample_sidecar(0))
    annotation = tmp_path / "annotation"
    annotation.write_text(
        '1={"position":{"pos":0,"begin":0},"modificationDate":"2026-01-01T00:00:00Z"}'
    )
    settings = _settings(
        tmp_path,
        kindle_template=template,
        kindle_annotation_template=annotation,
    )
    service = ReadingService(db, settings=settings)
    work_id, _, _ = _seed_work(db, total_seconds=300)
    _seed_text(db, settings, work_id)

    service.ingest_audio("u1", work_id, 150)
    payload = service.to_kindle("u1", work_id)
    assert payload["lpr"] == 150
    assert payload["needs_template"] is False
    assert payload["applied"] is False
    import base64

    parsed = read_azw3f_bytes(base64.b64decode(payload["sidecar_b64"]))
    assert parsed["lpr"] == 150
    assert json.loads(payload["annotation"].split("=", 1)[1])["position"]["pos"] == 150

    no_template = ReadingService(
        db, settings=_settings(tmp_path, kindle_template=None)
    )
    payload = no_template.to_kindle("u1", work_id)
    assert payload["needs_template"] is True
    assert payload["sidecar_b64"] is None


def test_user_isolation_for_sources_and_progress(tmp_path: Path, db) -> None:
    settings = _settings(tmp_path)
    service = ReadingService(db, settings=settings)
    work_a, _, _ = _seed_work(db, user_id="u1", total_seconds=300)
    _seed_text(db, settings, work_a, user_id="u1")
    service.ingest_kindle("u1", work_a, lpr=150)

    with pytest.raises(LookupError):
        service.status("u2", work_a)
    with pytest.raises(LookupError):
        service.ingest_kindle("u2", work_a, lpr=10)
    with pytest.raises(LookupError):
        service.get_text_source("u2", work_a)
    with pytest.raises(LookupError):
        service.to_kindle("u2", work_a, audio_seconds=10)


def test_audio_duration_resolution_prefers_work_then_recording_then_asset(
    tmp_path: Path, db
) -> None:
    settings = _settings(tmp_path)
    service = ReadingService(db, settings=settings)
    work_id, recording_id, _ = _seed_work(db, total_seconds=0)

    AssetRepo(db).upsert(
        recording_id,
        source_kind="local",
        source_ref=f"works/{work_id}/asset.m4b",
        duration_seconds=123,
    )
    assert service.audio_duration("u1", work_id) == 123

    RecordingRepo(db).update(recording_id, {"total_seconds": 456})
    assert service.audio_duration("u1", work_id) == 456

    WorkRepo(db).update(work_id, {"total_seconds": 789})
    assert service.audio_duration("u1", work_id) == 789


def test_manual_anchors_are_persisted_and_used(tmp_path: Path, db) -> None:
    settings = _settings(tmp_path)
    service = ReadingService(db, settings=settings)
    work_id, _, _ = _seed_work(db, total_seconds=300)
    _seed_text(db, settings, work_id)

    stored = service.set_anchors(
        "u1",
        work_id,
        [{"book_chapter_no": 1, "audio_seconds": 100}],
        audio_end_seconds=300,
    )
    assert stored["anchors"][0]["audio_seconds"] == 100
    anchors, end = service.get_anchors("u1", work_id)
    assert anchors == [{"audio_seconds": 100.0, "book_chapter_no": 1}]
    assert end == 300

    mapping = service.map_for("u1", work_id)
    assert mapping.method == "manual_anchors"
    assert mapping.windows[1].audio_start == 100


def test_anchors_reject_invalid_input(tmp_path: Path, db) -> None:
    settings = _settings(tmp_path)
    service = ReadingService(db, settings=settings)
    work_id, _, _ = _seed_work(db, total_seconds=300)
    with pytest.raises(ValueError):
        service.set_anchors("u1", work_id, [{"audio_seconds": -1}])
    with pytest.raises(ValueError):
        service.set_anchors("u1", work_id, [{"chapter_no": 1}])
    with pytest.raises(ValueError):
        service.set_anchors("u1", work_id, "not-a-list")


def test_status_reads_library_listening_progress(tmp_path: Path, db) -> None:
    settings = _settings(tmp_path)
    service = ReadingService(db, settings=settings)
    work_id, _, asset_id = _seed_work(db, total_seconds=300)
    _seed_text(db, settings, work_id)
    ListeningProgressRepo(db).upsert(
        "u1",
        work_id,
        asset_id,
        210.22,
        duration_seconds=300,
        client_updated_at="2026-11-23T00:00:00Z",
    )

    status = service.status("u1", work_id)
    assert status["audio"]["position_seconds"] == 210.22
    assert status["audio"]["source"] == "library"
    assert status["audio"]["asset_id"] == asset_id
    assert status["audio"]["captured_at"].startswith("2026-11-23T00:00:00")

    plan = service.plan("u1", work_id, direction="to_kindle")
    assert plan["action"] == "write_kindle"
    assert plan["lpr"] == 200  # 210.22 audio -> chapter 3, paragraph 200
    auto = service.plan("u1", work_id, direction="auto")
    assert auto["direction"] == "to_kindle"

    payload = service.to_kindle("u1", work_id)
    assert payload["lpr"] == 200
    assert payload["audio_seconds"] == 210.22


def test_effective_audio_converts_chapter_asset_offset(tmp_path: Path, db) -> None:
    settings = _settings(tmp_path)
    service = ReadingService(db, settings=settings)
    work_id, recording_id, _ = _seed_work(db, total_seconds=0)
    _seed_text(db, settings, work_id)
    chapter_ids = ChapterRepo(db).replace_for_recording(
        recording_id,
        [
            {"chapter_no": 1, "title": "One", "start_seconds": 0, "duration_seconds": 100},
            {"chapter_no": 2, "title": "Two", "start_seconds": 0, "duration_seconds": 100},
        ],
    )
    asset_id = AssetRepo(db).upsert(
        recording_id,
        chapter_id=chapter_ids[1],
        source_kind="local",
        source_ref=f"works/{work_id}/chapter2.mp3",
        duration_seconds=100,
    )
    ListeningProgressRepo(db).upsert(
        "u1",
        work_id,
        asset_id,
        10,
        duration_seconds=100,
        client_updated_at="2026-11-23T00:00:00Z",
    )

    audio = service.effective_audio("u1", work_id)
    assert audio is not None
    assert audio["raw_position_seconds"] == 10
    assert audio["chapter_offset_seconds"] == 100
    assert audio["position_seconds"] == 110
    assert audio["source"] == "library"


def test_explicit_reading_audio_wins_over_library_progress(tmp_path: Path, db) -> None:
    settings = _settings(tmp_path)
    service = ReadingService(db, settings=settings)
    work_id, _, asset_id = _seed_work(db, total_seconds=300)
    _seed_text(db, settings, work_id)
    ListeningProgressRepo(db).upsert(
        "u1",
        work_id,
        asset_id,
        250,
        duration_seconds=300,
        client_updated_at="2026-11-23T00:00:00Z",
    )
    service.ingest_audio("u1", work_id, 210.22, captured_at="2026-11-23T01:00:00Z")

    status = service.status("u1", work_id)
    assert status["audio"]["position_seconds"] == 210.22
    assert status["audio"]["source"] == "reading_progress"

    plan = service.plan("u1", work_id, direction="to_kindle")
    assert plan["lpr"] == 200
    assert plan["audio_seconds"] == 210.22
