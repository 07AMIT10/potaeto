"""Agent reading tools: registration, resolution, play, and prompt gating."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from app.agent.factory import build_tool_registry
from app.agent.profiles import READ_ONLY_TOOL_NAMES
from app.agent.prompts import READING_INSTRUCTION, build_system_prompt
from app.db.repositories.library import AssetRepo, RecordingRepo, WorkRepo
from app.db.repositories.reading import TextSourceRepo
from app.db.repositories.users import UserRepo
from app.library.playback import PlaybackService
from app.reading.kindle import make_sample_sidecar
from app.reading.service import ReadingService
from app.reading.settings import reading_settings
from app.reading.text import Paragraph, TextChapter, TextMap, write_text_map
from app.tools.reading import ReadingTools


def _ensure_user(db, user_id: str = "u1") -> None:
    repo = UserRepo(db)
    if repo.get(user_id) is None:
        repo.create(user_id, user_id=user_id)


def _seed_work(
    db, *, user_id="u1", title="Example Book", duration=300.0
):
    _ensure_user(db, user_id)
    work_id = WorkRepo(db).create(title=title, author="Example Author", user_id=user_id)
    recording_id = RecordingRepo(db).create(work_id, source="personal", title="Audio")
    asset_id = AssetRepo(db).upsert(
        recording_id,
        source_kind="local",
        source_ref=f"works/{work_id}/book.m4b",
        duration_seconds=duration,
    )
    return work_id, recording_id, asset_id


def _text_map(work_id: str, *, narrated=(True, True, True)) -> TextMap:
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
        total_chars=300,
        total_bytes=300,
        chapters=chapters,
    )


@pytest.fixture()
def reading_env(tmp_path: Path, monkeypatch):
    root = tmp_path / "reading"
    books = tmp_path / "books"
    books.mkdir()
    monkeypatch.setenv("POTAETO_READING_ENABLED", "1")
    monkeypatch.setenv("POTAETO_READING_ROOT", str(root))
    monkeypatch.setenv("POTAETO_READING_SCAN_ROOTS", str(books))
    monkeypatch.setenv("POTAETO_KINDLE_TEMPLATE", "")
    monkeypatch.setenv("POTAETO_KINDLE_ANNOTATION_TEMPLATE", "")
    reading_settings.cache_clear()
    yield root
    reading_settings.cache_clear()


def _seed_text(db, root: Path, work_id: str, *, narrated=(True, True, True)) -> None:
    text_map = _text_map(work_id, narrated=narrated)
    relative = f"{work_id}/azw3/map.json"
    write_text_map(root / relative, text_map)
    TextSourceRepo(db).upsert(
        "u1",
        work_id,
        format="azw3",
        source_path="book.azw3",
        cache_path=relative,
        title=text_map.title,
        total_chars=text_map.total_chars,
        total_bytes=text_map.total_bytes,
        chapter_count=3,
    )


def _heartbeat(db, work_id: str, asset_id: str) -> None:
    PlaybackService(db).put_state(
        "u1",
        work_id=work_id,
        asset_id=asset_id,
        position_seconds=0,
        status="playing",
        device_id="d1",
    )


def _commands(db):
    return db.execute("SELECT * FROM playback_commands ORDER BY rowid").fetchall()


def test_tool_registration_and_prompt_gating(reading_env, db) -> None:
    tools = ReadingTools(db).as_tool_map()
    assert set(tools) == {"reading_status", "reading_play", "reading_sync"}
    registry = build_tool_registry(db)
    assert registry.get("reading_status") is not None
    assert registry.get("reading_play") is not None
    assert registry.get("reading_sync") is not None
    assert registry.get("reading_play").needs_approval is False
    assert "reading_play" not in READ_ONLY_TOOL_NAMES

    entity = SimpleNamespace(name="Po", persona_json={})
    with_tools = build_system_prompt(
        entity, [], tool_names={"reading_play", "reading_status"}
    )
    assert READING_INSTRUCTION in with_tools
    without_tools = build_system_prompt(entity, [], tool_names={"system_health"})
    assert READING_INSTRUCTION not in without_tools


def test_status_by_title_and_ambiguity(db, reading_env) -> None:
    work_id, _, _ = _seed_work(db, title="A Unique Reading Book")
    _seed_text(db, reading_env, work_id)
    ReadingService(db).ingest_kindle("u1", work_id, lpr=150)

    result = ReadingTools(db).reading_status(
        "u1", title_query="Unique Reading"
    )
    assert result["ok"] is True
    assert result["work"]["id"] == work_id
    assert result["kindle"]["lpr"] == 150
    assert result["mapped"]["chapter_title"] == "Chapter 2"

    _seed_work(db, title="Another Unique Reading Book")
    ambiguous = ReadingTools(db).reading_status(
        "u1", title_query="Unique Reading"
    )
    assert ambiguous["ok"] is False
    assert ambiguous["status"] == "ambiguous"
    assert ambiguous["matches"]


def test_play_queues_one_command_at_one_paragraph_earlier(
    db, reading_env
) -> None:
    work_id, _, asset_id = _seed_work(db)
    _seed_text(db, reading_env, work_id)
    ReadingService(db).ingest_kindle("u1", work_id, lpr=150)
    _heartbeat(db, work_id, asset_id)

    result = ReadingTools(db).reading_play("u1", work_id=work_id)

    assert result["ok"] is True
    assert result["status"] == "queued"
    assert result["audio_seconds"] == 100
    assert result["mapped_audio_seconds"] == 150
    assert result["recall_seconds"] == 50
    rows = _commands(db)
    assert len(rows) == 1
    assert rows[0]["action"] == "play"
    assert rows[0]["position_seconds"] == 100


def test_play_reports_no_active_player(db, reading_env) -> None:
    work_id, _, _ = _seed_work(db)
    _seed_text(db, reading_env, work_id)
    ReadingService(db).ingest_kindle("u1", work_id, lpr=150)

    result = ReadingTools(db).reading_play("u1", work_id=work_id)
    assert result["ok"] is False
    assert result["status"] == "no_active_player"
    assert _commands(db) == []


def test_play_reports_no_audio_and_not_narrated(db, reading_env) -> None:
    work_id, _, asset_id = _seed_work(db, duration=0)
    _seed_text(db, reading_env, work_id)
    ReadingService(db).ingest_kindle("u1", work_id, lpr=150)
    _heartbeat(db, work_id, asset_id)

    no_audio = ReadingTools(db).reading_play("u1", work_id=work_id)
    assert no_audio["status"] == "no_audio"

    work_2, _, asset_2 = _seed_work(db, title="Narrated Gap", duration=300)
    _seed_text(db, reading_env, work_2, narrated=(True, False, True))
    ReadingService(db).ingest_kindle("u1", work_2, lpr=150)
    _heartbeat(db, work_2, asset_2)

    not_narrated = ReadingTools(db).reading_play("u1", work_id=work_2)
    assert not_narrated["status"] == "not_narrated"
    assert "does not narrate" in not_narrated["message"]
    assert _commands(db) == []


def test_sync_does_not_claim_a_sidecar_without_one(
    db, reading_env, monkeypatch, tmp_path
) -> None:
    work_id, _, _ = _seed_work(db)
    _seed_text(db, reading_env, work_id)
    ReadingService(db).ingest_audio("u1", work_id, 200)

    result = ReadingTools(db).reading_sync(
        "u1", work_id=work_id, direction="to_kindle"
    )
    assert result["ok"] is True
    assert result["action"] == "write_kindle"
    assert result["lpr"] == 200
    assert "payload" not in result
    assert "no sidecar was written" in result["message"]

    template = tmp_path / "template.azw3f"
    template.write_bytes(make_sample_sidecar(0))
    annotation = tmp_path / "annotation"
    annotation.write_text('1={"position":{"pos":0,"begin":0}}')
    monkeypatch.setenv("POTAETO_KINDLE_TEMPLATE", str(template))
    monkeypatch.setenv("POTAETO_KINDLE_ANNOTATION_TEMPLATE", str(annotation))
    reading_settings.cache_clear()

    payload_result = ReadingTools(db).reading_sync(
        "u1", work_id=work_id, direction="to_kindle", include_payload=True
    )
    assert payload_result["payload"]["lpr"] == 200
    assert payload_result["payload"]["sidecar_b64"]
    assert payload_result["payload"]["applied"] is False


def test_sync_to_audio_returns_a_plan(db, reading_env) -> None:
    work_id, _, _ = _seed_work(db)
    _seed_text(db, reading_env, work_id)
    ReadingService(db).ingest_kindle("u1", work_id, lpr=150)

    result = ReadingTools(db).reading_sync(
        "u1", work_id=work_id, direction="to_audio"
    )
    assert result["action"] == "play_audio"
    assert result["audio_seconds"] == 100
    assert result["lpr"] == 150
