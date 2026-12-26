"""Tests for audiobook repositories (Task 2)."""

from __future__ import annotations

from app.modules.library.repo import (
    AssetRepo,
    BookSourceRepo,
    ChapterRepo,
    RecordingRepo,
    WorkRepo,
)
from app.modules.library.repo_ingest import ImportEventRepo, ImportRepo
from app.modules.library.repo_listening import BookmarkRepo, ProgressRepo
from app.modules.library.repo_playback import PlaybackRepo


def _seed(db):
    work_id = WorkRepo(db).create(
        title="The Example Book", author="Example Author", source="personal"
    )
    recording_id = RecordingRepo(db).create(
        work_id, source="personal", title="Read at home"
    )
    return work_id, recording_id


def test_work_create_get_list_and_fts(db):
    repo = WorkRepo(db)
    work_id = repo.create(title="The Example Book", author="Example Author")
    row = repo.get(work_id)
    assert row is not None
    assert row["title"] == "The Example Book"
    assert [r["id"] for r in repo.list()] == [work_id]
    assert [r["id"] for r in repo.list(q="Example")] == [work_id]
    assert repo.list(q="Nonexistent") == []


def test_work_soft_delete_hides_rows(db):
    repo = WorkRepo(db)
    work_id = repo.create(title="Gone")
    repo.soft_delete(work_id)
    assert repo.get(work_id) is None
    assert repo.list() == []


def test_recording_seq_autoincrements(db):
    work_id = WorkRepo(db).create(title="Book")
    repo = RecordingRepo(db)
    first = repo.create(work_id, source="personal")
    second = repo.create(work_id, source="personal")
    rows = repo.list_for_work(work_id)
    assert [r["id"] for r in rows] == [first, second]
    assert [r["seq"] for r in rows] == [0, 1]


def test_chapter_replace_is_ordered_and_removes_old(db):
    _, recording_id = _seed(db)
    repo = ChapterRepo(db)
    first = repo.replace_for_recording(
        recording_id,
        [
            {"title": "One", "start_seconds": 0, "end_seconds": 10},
            {"title": "Two", "start_seconds": 10, "end_seconds": 20},
        ],
    )
    assert len(first) == 2
    second = repo.replace_for_recording(
        recording_id,
        [
            {"title": "Preface", "start_seconds": 0, "end_seconds": 5},
            {"title": "One", "start_seconds": 5, "end_seconds": 15},
            {"title": "Two", "start_seconds": 15, "end_seconds": 25},
        ],
    )
    rows = repo.list_for_recording(recording_id)
    assert [r["title"] for r in rows] == ["Preface", "One", "Two"]
    assert [r["chapter_no"] for r in rows] == [1, 2, 3]
    assert set(first).isdisjoint({r["id"] for r in rows})


def test_asset_upsert_is_idempotent(db):
    _, recording_id = _seed(db)
    repo = AssetRepo(db)
    first = repo.upsert(
        recording_id,
        source_kind="local",
        source_ref="works/w_1/01.mp3",
        mime_type="audio/mpeg",
        duration_seconds=12.5,
    )
    second = repo.upsert(
        recording_id,
        source_kind="local",
        source_ref="works/w_1/01.mp3",
        mime_type="audio/mpeg",
        duration_seconds=13.0,
    )
    assert first == second
    row = repo.get(first)
    assert row["duration_seconds"] == 13.0
    assert len(repo.list_for_recording(recording_id)) == 1


def test_book_source_upsert_is_idempotent(db):
    work_id, recording_id = _seed(db)
    repo = BookSourceRepo(db)
    first = repo.upsert(
        "librivox", "253", work_id=work_id, recording_id=recording_id,
        remote_url="https://librivox.org/x",
    )
    second = repo.upsert(
        "librivox", "253", work_id=work_id, recording_id=recording_id,
        remote_url="https://librivox.org/y",
    )
    assert first == second
    assert repo.get("librivox", "253")["remote_url"] == "https://librivox.org/y"


def test_import_claim_is_single_flight(db):
    repo = ImportRepo(db)
    first = repo.create("librivox", remote_id="253")
    second = repo.create("scan")
    assert repo.claim_next("worker-a")["id"] == first
    assert repo.claim_next("worker-b")["id"] == second
    assert repo.claim_next("worker-c") is None


def test_import_events_replay_in_order(db):
    imports = ImportRepo(db)
    events = ImportEventRepo(db)
    import_id = imports.create("scan")
    events.append(import_id, "stage", {"stage": "scanning"})
    events.append(import_id, "scan", {"added": 2})
    events.append(import_id, "done", {})
    rows = events.after(import_id, 0)
    assert [r["kind"] for r in rows] == ["stage", "scan", "done"]
    assert [r["kind"] for r in events.after(import_id, rows[0]["seq"])] == ["scan", "done"]


def test_progress_upsert_rejects_older_client_timestamp(db):
    work_id, recording_id = _seed(db)
    asset_id = AssetRepo(db).upsert(
        recording_id, source_kind="local", source_ref="works/w/01.mp3"
    )
    repo = ProgressRepo(db)
    repo.upsert(
        "u1", work_id, asset_id, 100.0,
        client_updated_at="2026-01-01T00:00:00Z",
    )
    stale = repo.upsert(
        "u1", work_id, asset_id, 50.0,
        client_updated_at="2025-01-01T00:00:00Z",
    )
    assert stale["position_seconds"] == 100.0
    newer = repo.upsert(
        "u1", work_id, asset_id, 200.0,
        client_updated_at="2027-01-01T00:00:00Z",
    )
    assert newer["position_seconds"] == 200.0


def test_progress_marks_finished_near_end(db):
    work_id, recording_id = _seed(db)
    asset_id = AssetRepo(db).upsert(
        recording_id, source_kind="local", source_ref="works/w/01.mp3"
    )
    row = ProgressRepo(db).upsert(
        "u1", work_id, asset_id, 990.0, duration_seconds=1000.0
    )
    assert row["finished"] == 1


def test_bookmark_soft_delete(db):
    work_id, recording_id = _seed(db)
    asset_id = AssetRepo(db).upsert(
        recording_id, source_kind="local", source_ref="works/w/01.mp3"
    )
    repo = BookmarkRepo(db)
    bookmark_id = repo.create(
        "u1", work_id, 42.0, asset_id=asset_id, label="Interesting"
    )
    assert [r["id"] for r in repo.list_for_work("u1", work_id)] == [bookmark_id]
    repo.delete(bookmark_id, "u1")
    assert repo.list_for_work("u1", work_id) == []


def test_playback_state_and_command_ack(db):
    work_id, recording_id = _seed(db)
    asset_id = AssetRepo(db).upsert(
        recording_id, source_kind="local", source_ref="works/w/01.mp3"
    )
    repo = PlaybackRepo(db)
    repo.upsert_state(
        "u1", work_id=work_id, asset_id=asset_id, position_seconds=12.0,
        status="playing", device_id="d1",
    )
    assert repo.get_state("u1")["status"] == "playing"
    command_id = repo.enqueue_command(
        "u1", "seek", work_id=work_id, asset_id=asset_id, position_seconds=30.0
    )
    pending = repo.pending_commands("u1")
    assert [r["id"] for r in pending] == [command_id]
    repo.ack_command(command_id, "applied")
    assert repo.pending_commands("u1") == []


def test_expired_commands_are_not_pending(db):
    work_id, recording_id = _seed(db)
    asset_id = AssetRepo(db).upsert(
        recording_id, source_kind="local", source_ref="works/w/01.mp3"
    )
    repo = PlaybackRepo(db)
    repo.enqueue_command(
        "u1", "play", work_id=work_id, asset_id=asset_id, ttl_seconds=-1
    )
    assert repo.pending_commands("u1") == []
    assert repo.expire_commands() == 1
