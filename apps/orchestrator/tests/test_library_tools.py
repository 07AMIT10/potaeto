"""Tests for the audiobook agent tools and prompt wiring."""

from __future__ import annotations

from app.agent.factory import build_tool_registry
from app.agent.profiles import READ_ONLY_TOOL_NAMES
from app.agent.prompts import LIBRARY_INSTRUCTION, build_system_prompt
from app.modules.library.playback import PlaybackService
from app.modules.library.tools import LibraryTools


def _seed_single(db, user_id="u1", title="The Example Book"):
    from app.modules.library.repo import (
        AssetRepo,
        ChapterRepo,
        RecordingRepo,
        WorkRepo,
    )

    work_id = WorkRepo(db).create(
        title=title, author="Example Author", user_id=user_id
    )
    recording_id = RecordingRepo(db).create(
        work_id, source="personal", title="Read at home"
    )
    chapters = ChapterRepo(db).replace_for_recording(
        recording_id,
        [
            {"title": "Chapter 1", "start_seconds": 0, "end_seconds": 50},
            {"title": "Chapter 2", "start_seconds": 50, "end_seconds": 100},
        ],
    )
    asset_id = AssetRepo(db).upsert(
        recording_id,
        chapter_id=None,
        source_kind="local",
        source_ref=f"works/{work_id}/book.m4b",
        mime_type="audio/mp4",
        bytes=4096,
        duration_seconds=100,
    )
    return work_id, recording_id, chapters, asset_id


def _heartbeat(db, work_id, asset_id, *, position=0, status="playing"):
    return PlaybackService(db).put_state(
        "u1",
        work_id=work_id,
        asset_id=asset_id,
        position_seconds=position,
        status=status,
        device_id="d1",
    )


def _commands(db):
    return db.execute("SELECT * FROM playback_commands ORDER BY rowid").fetchall()


def test_tool_registration_is_unapproved_and_complete(db):
    tools = LibraryTools(db).as_tool_map()
    expected = {
        "library_search",
        "library_play",
        "library_pause",
        "library_resume",
        "library_progress",
        "library_next_chapter",
        "library_previous_chapter",
        "library_seek",
        "library_set_speed",
    }
    assert set(tools) == expected

    registry = build_tool_registry(db)
    play = registry.get("library_play")
    assert play is not None
    assert play.needs_approval is False
    assert registry.get("library_pause").needs_approval is False
    assert registry.get("library_search").needs_approval is False

    # Playback is not a side-effect-free unattended task tool.
    assert "library_play" not in READ_ONLY_TOOL_NAMES
    assert "library_search" not in READ_ONLY_TOOL_NAMES


def test_search_is_read_only_and_scoped(db):
    _seed_single(db, title="The Example Book")
    _seed_single(db, user_id="u2", title="Someone Else's Book")

    result = LibraryTools(db).library_search("u1", query="Example")
    assert result["ok"] is True
    assert result["count"] == 1
    assert result["works"][0]["title"] == "The Example Book"

    other = LibraryTools(db).library_search("u1", query="Someone")
    assert other["works"] == []


def test_play_queues_exactly_one_command(db):
    work_id, _, chapters, asset_id = _seed_single(db)
    _heartbeat(db, work_id, asset_id)

    result = LibraryTools(db).library_play("u1", work_id=work_id)

    assert result["ok"] is True
    assert result["status"] == "queued"
    assert result["command_id"]
    assert result["work"]["id"] == work_id
    assert result["chapter"]["id"] == chapters[0]
    assert result["position_seconds"] == 0
    rows = _commands(db)
    assert len(rows) == 1
    assert rows[0]["action"] == "play"


def test_play_by_title_and_chapter_number(db):
    work_id, _, chapters, asset_id = _seed_single(db, title="A Unique Book")
    _heartbeat(db, work_id, asset_id)

    result = LibraryTools(db).library_play(
        "u1", title_query="Unique", chapter_no=2
    )

    assert result["ok"] is True
    assert result["chapter"]["id"] == chapters[1]
    assert result["position_seconds"] == 50


def test_ambiguous_title_returns_top_three_without_queueing(db):
    first_work, _, _, first_asset = _seed_single(db, title="Shared Book One")
    second_work, _, _, _ = _seed_single(db, title="Shared Book Two")
    _heartbeat(db, first_work, first_asset)

    result = LibraryTools(db).library_play("u1", title_query="Shared Book")

    assert result["ok"] is False
    assert result["error"] == "ambiguous"
    assert len(result["matches"]) == 2
    assert {first_work, second_work} <= {row["id"] for row in result["matches"]}
    assert _commands(db) == []


def test_no_active_player_is_reported_honestly(db):
    work_id, _, _, _ = _seed_single(db)
    result = LibraryTools(db).library_play("u1", work_id=work_id)
    assert result == {"ok": False, "error": "no_active_player"}
    assert _commands(db) == []

    for name in ("library_pause", "library_resume", "library_next_chapter"):
        result = getattr(LibraryTools(db), name)("u1")
        assert result == {"ok": False, "error": "no_active_player"}

    assert _commands(db) == []


def test_pause_resume_and_progress(db):
    work_id, _, chapters, asset_id = _seed_single(db)
    _heartbeat(db, work_id, asset_id, position=12.5, status="playing")
    tools = LibraryTools(db)

    paused = tools.library_pause("u1")
    assert paused["ok"] is True
    assert paused["action"] == "pause"
    row = db.execute(
        "SELECT position_seconds FROM playback_commands WHERE id = ?",
        (paused["command_id"],),
    ).fetchone()
    assert row["position_seconds"] == 12.5

    resumed = tools.library_resume("u1")
    assert resumed["ok"] is True
    assert resumed["command_id"] != paused["command_id"]

    progress = tools.library_progress("u1")
    assert progress["ok"] is True
    assert progress["active"] is True
    assert progress["state"]["work"]["id"] == work_id
    assert progress["chapter"]["id"] == chapters[0]
    assert progress["state"]["position_seconds"] == 12.5
    assert progress["remaining_seconds"] == 87.5

    # Command positions must be asset-relative; the progress mirror stays 12.5.
    stored = db.execute(
        "SELECT position_seconds FROM listening_progress WHERE user_id='u1'"
    ).fetchone()
    assert stored["position_seconds"] == 12.5


def test_recall_seconds_clamps_to_chapter_start(db):
    work_id, _, chapters, asset_id = _seed_single(db)
    _heartbeat(db, work_id, asset_id, position=60, status="paused")
    from app.modules.library.repo_listening import ProgressRepo

    ProgressRepo(db).upsert(
        "u1", work_id, asset_id, 60, duration_seconds=100, chapter_id=chapters[1]
    )

    result = LibraryTools(db).library_play(
        "u1", work_id=work_id, recall_seconds=100
    )
    assert result["ok"] is True
    assert result["chapter"]["id"] == chapters[1]
    assert result["position_seconds"] == 50

    explicit = LibraryTools(db).library_play(
        "u1",
        work_id=work_id,
        chapter_no=2,
        position_seconds=120,
        recall_seconds=30,
    )
    assert explicit["position_seconds"] == 90


def test_seek_and_speed_are_queued(db):
    work_id, _, _, asset_id = _seed_single(db)
    _heartbeat(db, work_id, asset_id, position=10)
    tools = LibraryTools(db)

    seek = tools.library_seek("u1", 42)
    assert seek["ok"] is True
    assert seek["position_seconds"] == 42

    speed = tools.library_set_speed("u1", 1.5)
    assert speed["ok"] is True
    rows = _commands(db)
    assert [row["action"] for row in rows] == ["seek", "set_speed"]
    assert rows[1]["rate"] == 1.5


def test_prompt_mentions_audiobooks_only_when_registered():
    with_library = build_system_prompt(
        None, [], tool_names={"library_play", "library_search"}
    )
    assert "Audiobook control" in with_library
    assert LIBRARY_INSTRUCTION in with_library

    without = build_system_prompt(None, [], tool_names={"memory_search"})
    assert "Audiobook control" not in without

    tools_off = build_system_prompt(
        None, [], tools_enabled=False, tool_names={"library_play"}
    )
    assert "Audiobook control" not in tools_off
