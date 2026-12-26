"""Tests for player state, resume resolution, and the command queue."""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.errors import install_error_handlers
from app.modules.library.api_player import router as player_router
from app.auth.pairing import PairingService
from app.db.repositories.users import UserRepo
from app.modules.library.settings import library_settings


def _client(db):
    app = FastAPI()
    app.state.db = db
    install_error_handlers(app)
    app.include_router(player_router)
    return TestClient(app)


def _auth(db, user_id="u1"):
    UserRepo(db).create(user_id, user_id=user_id)
    service = PairingService(db)
    token = service.exchange(service.create_code(user_id), "test-device").token
    return {"Authorization": f"Bearer {token}"}


def _seed_single(db, user_id="u1"):
    """One recording-level asset with two chapters (single-file book)."""
    from app.modules.library.repo import (
        AssetRepo,
        ChapterRepo,
        RecordingRepo,
        WorkRepo,
    )

    work_id = WorkRepo(db).create(
        title="The Example Book", author="Example Author", user_id=user_id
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
        source_ref="works/w_single/book.m4b",
        mime_type="audio/mp4",
        bytes=4096,
        duration_seconds=100,
    )
    return work_id, recording_id, chapters, asset_id


def _seed_multi(db, user_id="u1"):
    """One asset per chapter; chapter markers restart at zero."""
    from app.modules.library.repo import (
        AssetRepo,
        ChapterRepo,
        RecordingRepo,
        WorkRepo,
    )

    work_id = WorkRepo(db).create(
        title="Chaptered Book", author="Example Author", user_id=user_id
    )
    recording_id = RecordingRepo(db).create(
        work_id, source="personal", title="Read at home"
    )
    chapters = ChapterRepo(db).replace_for_recording(
        recording_id,
        [
            {"title": "Chapter 1", "start_seconds": 0, "end_seconds": 20},
            {"title": "Chapter 2", "start_seconds": 0, "end_seconds": 30},
        ],
    )
    asset_ids = [
        AssetRepo(db).upsert(
            recording_id,
            chapter_id=chapter_id,
            source_kind="local",
            source_ref=f"works/w_multi/{index + 1:02d}.mp3",
            mime_type="audio/mpeg",
            bytes=2048,
            duration_seconds=20 + index * 10,
            seq=index,
        )
        for index, chapter_id in enumerate(chapters)
    ]
    return work_id, recording_id, chapters, asset_ids


def test_put_state_upserts_and_mirrors_progress(db):
    work_id, _, chapters, asset_id = _seed_single(db)
    client = _client(db)
    headers = _auth(db)

    response = client.put(
        "/v1/library/player",
        headers=headers,
        json={
            "work_id": work_id,
            "chapter_id": chapters[0],
            "asset_id": asset_id,
            "position_seconds": 12.5,
            "status": "playing",
            "rate": 1.25,
            "volume": 0.8,
            "device_id": "d1",
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["active"] is True
    assert body["work"]["id"] == work_id
    assert body["chapter"]["id"] == chapters[0]
    assert body["asset"]["id"] == asset_id
    assert body["position_seconds"] == 12.5
    assert body["status"] == "playing"

    progress = db.execute(
        "SELECT * FROM listening_progress WHERE user_id = 'u1' AND asset_id = ?",
        (asset_id,),
    ).fetchone()
    assert progress["position_seconds"] == 12.5
    assert progress["duration_seconds"] == 100
    assert progress["chapter_id"] == chapters[0]

    # A second PUT updates the same single row.
    client.put(
        "/v1/library/player",
        headers=headers,
        json={
            "work_id": work_id,
            "asset_id": asset_id,
            "position_seconds": 30,
            "status": "paused",
        },
    )
    assert db.execute("SELECT COUNT(*) FROM playback_state").fetchone()[0] == 1


def test_idle_zero_state_does_not_erase_listening_progress(db):
    """A restored book with an idle player must not zero the real position.

    After an app restart the bridge can publish ``Sapiens / 0 s / idle`` from
    the restored metadata while the native player is gone. That heartbeat used
    to overwrite a positive listening position in ``listening_progress``.
    """
    work_id, _, chapters, asset_id = _seed_single(db)
    client = _client(db)
    headers = _auth(db)

    seeded = client.put(
        "/v1/library/player",
        headers=headers,
        json={
            "work_id": work_id,
            "chapter_id": chapters[0],
            "asset_id": asset_id,
            "position_seconds": 5090,
            "status": "playing",
            "device_id": "d1",
        },
    )
    assert seeded.status_code == 200

    idle = client.put(
        "/v1/library/player",
        headers=headers,
        json={
            "work_id": work_id,
            "asset_id": asset_id,
            "position_seconds": 0,
            "status": "idle",
            "device_id": "d1",
        },
    )
    assert idle.status_code == 200
    progress = db.execute(
        "SELECT position_seconds FROM listening_progress "
        "WHERE user_id='u1' AND asset_id=?",
        (asset_id,),
    ).fetchone()
    assert progress["position_seconds"] == 5090

    # The player UI resumes from playback_state, not listening_progress. The
    # guard must keep the last real position there too, or the book looks
    # reset even though the listening history is intact.
    state = db.execute(
        "SELECT position_seconds, status FROM playback_state WHERE user_id='u1'"
    ).fetchone()
    assert state["position_seconds"] == 5090
    assert state["status"] == "idle"
    assert idle.json()["position_seconds"] == 5090

    events = db.execute(
        "SELECT * FROM listening_progress_events WHERE user_id='u1' AND asset_id=?",
        (asset_id,),
    ).fetchall()
    applied = next(event for event in events if event["reason"] == "ok")
    assert applied["source"] == "player_state"
    assert applied["applied"] == 1
    assert applied["new_position_seconds"] == 5090
    assert applied["new_status"] == "playing"
    assert applied["endpoint"] == "/v1/library/player"

    guard = next(event for event in events if event["reason"] == "idle_zero_guard")
    assert guard["applied"] == 0
    assert guard["old_position_seconds"] == 5090
    assert guard["new_position_seconds"] == 0
    assert guard["old_status"] is None
    assert guard["new_status"] == "idle"
    assert guard["source"] == "player_state"
    assert guard["device_id"] == "d1"
    assert guard["endpoint"] == "/v1/library/player"


def test_paused_zero_state_does_not_erase_listening_progress(db):
    """A restored player can report ``paused / 0 s`` too, not just idle.

    Observed on a real phone: after reinstalling the app, the bridge published
    ``Sapiens / 0 s / paused`` and erased 3 h 18 m of listening. Only a zero
    write that would *not* lose a positive position may be mirrored.
    """
    work_id, _, chapters, asset_id = _seed_single(db)
    client = _client(db)
    headers = _auth(db)

    client.put(
        "/v1/library/player",
        headers=headers,
        json={
            "work_id": work_id,
            "chapter_id": chapters[0],
            "asset_id": asset_id,
            "position_seconds": 11921.212,
            "status": "playing",
            "device_id": "d1",
        },
    )
    paused = client.put(
        "/v1/library/player",
        headers=headers,
        json={
            "work_id": work_id,
            "asset_id": asset_id,
            "position_seconds": 0,
            "status": "paused",
            "device_id": "d1",
        },
    )
    assert paused.status_code == 200
    progress = db.execute(
        "SELECT position_seconds FROM listening_progress "
        "WHERE user_id='u1' AND asset_id=?",
        (asset_id,),
    ).fetchone()
    assert progress["position_seconds"] == 11921.212

    state = db.execute(
        "SELECT position_seconds, status FROM playback_state WHERE user_id='u1'"
    ).fetchone()
    assert state["position_seconds"] == 11921.212
    assert state["status"] == "paused"
    assert paused.json()["position_seconds"] == 11921.212

    guard = db.execute(
        "SELECT * FROM listening_progress_events "
        "WHERE user_id='u1' AND asset_id=? AND reason='zero_position_guard'",
        (asset_id,),
    ).fetchone()
    assert guard is not None
    assert guard["applied"] == 0
    assert guard["old_position_seconds"] == 11921.212
    assert guard["new_position_seconds"] == 0
    assert guard["new_status"] == "paused"


def test_put_state_derives_chapter_from_single_file_position(db):
    work_id, _, chapters, asset_id = _seed_single(db)
    client = _client(db)
    headers = _auth(db)

    body = client.put(
        "/v1/library/player",
        headers=headers,
        json={
            "work_id": work_id,
            "asset_id": asset_id,
            "position_seconds": 60,
            "status": "playing",
        },
    ).json()
    assert body["chapter"]["id"] == chapters[1]
    chapter_id = db.execute(
        "SELECT chapter_id FROM listening_progress WHERE user_id='u1'"
    ).fetchone()[0]
    assert chapter_id == chapters[1]


def test_heartbeat_only_preserves_playing_state_and_progress(db):
    work_id, _, chapters, asset_id = _seed_single(db)
    client = _client(db)
    headers = _auth(db)
    client.put(
        "/v1/library/player",
        headers=headers,
        json={
            "work_id": work_id,
            "chapter_id": chapters[0],
            "asset_id": asset_id,
            "position_seconds": 40,
            "status": "playing",
            "rate": 1.25,
            "device_id": "phone",
        },
    )

    body = client.put(
        "/v1/library/player",
        headers=headers,
        json={"device_id": "tablet-chat"},
    ).json()

    assert body["position_seconds"] == 40
    assert body["status"] == "playing"
    assert body["work"]["id"] == work_id
    assert body["device_id"] == "tablet-chat"

    progress = db.execute(
        "SELECT position_seconds FROM listening_progress WHERE user_id='u1'"
    ).fetchone()
    assert progress["position_seconds"] == 40


def test_play_resumes_from_progress_before_chapter_start(db):
    work_id, _, chapters, asset_id = _seed_single(db)
    client = _client(db)
    headers = _auth(db)

    client.put(
        "/v1/library/player",
        headers=headers,
        json={
            "work_id": work_id,
            "chapter_id": chapters[1],
            "asset_id": asset_id,
            "position_seconds": 0,
            "status": "paused",
        },
    )
    from app.modules.library.repo_listening import ProgressRepo

    ProgressRepo(db).upsert(
        "u1", work_id, asset_id, 60, duration_seconds=100, chapter_id=chapters[1]
    )

    response = client.post(
        "/v1/library/player/commands",
        headers=headers,
        json={"action": "play", "work_id": work_id},
    )
    assert response.status_code == 201
    body = response.json()
    assert body["ok"] is True
    assert body["status"] == "queued"
    assert body["chapter"]["id"] == chapters[1]
    assert body["position_seconds"] == 60
    row = db.execute(
        "SELECT * FROM playback_commands WHERE id = ?", (body["command_id"],)
    ).fetchone()
    assert row["status"] == "pending"
    assert row["action"] == "play"
    assert db.execute("SELECT COUNT(*) FROM playback_commands").fetchone()[0] == 1


def test_explicit_position_wins_over_progress(db):
    work_id, _, chapters, asset_id = _seed_single(db)
    client = _client(db)
    headers = _auth(db)
    client.put(
        "/v1/library/player",
        headers=headers,
        json={
            "work_id": work_id,
            "chapter_id": chapters[0],
            "asset_id": asset_id,
            "position_seconds": 5,
            "status": "paused",
        },
    )
    from app.modules.library.repo_listening import ProgressRepo

    ProgressRepo(db).upsert(
        "u1", work_id, asset_id, 60, duration_seconds=100, chapter_id=chapters[1]
    )
    body = client.post(
        "/v1/library/player/commands",
        headers=headers,
        json={
            "action": "play",
            "work_id": work_id,
            "chapter_id": chapters[0],
            "position_seconds": 30,
        },
    ).json()
    assert body["chapter"]["id"] == chapters[0]
    assert body["position_seconds"] == 30


def test_chapter_per_file_play_targets_its_asset(db):
    work_id, _, chapters, asset_ids = _seed_multi(db)
    client = _client(db)
    headers = _auth(db)
    client.put(
        "/v1/library/player",
        headers=headers,
        json={"work_id": work_id, "asset_id": asset_ids[0], "status": "paused"},
    )
    body = client.post(
        "/v1/library/player/commands",
        headers=headers,
        json={"action": "play", "work_id": work_id, "chapter_id": chapters[1]},
    ).json()
    assert body["asset_id"] == asset_ids[1]
    assert body["position_seconds"] == 0


def test_next_chapter_resolves_the_next_asset(db):
    work_id, _, chapters, asset_ids = _seed_multi(db)
    client = _client(db)
    headers = _auth(db)
    client.put(
        "/v1/library/player",
        headers=headers,
        json={
            "work_id": work_id,
            "chapter_id": chapters[0],
            "asset_id": asset_ids[0],
            "status": "playing",
        },
    )
    body = client.post(
        "/v1/library/player/commands",
        headers=headers,
        json={"action": "next_chapter"},
    ).json()
    assert body["chapter"]["id"] == chapters[1]
    assert body["asset_id"] == asset_ids[1]
    assert body["position_seconds"] == 0


def test_commands_expire_and_never_leave_pending(db):
    work_id, _, _, asset_id = _seed_single(db)
    from app.modules.library.repo_playback import PlaybackRepo

    PlaybackRepo(db).upsert_state(
        "u1", work_id=work_id, asset_id=asset_id, status="playing"
    )
    command_id = PlaybackRepo(db).enqueue_command(
        "u1", "play", work_id=work_id, asset_id=asset_id, ttl_seconds=-1
    )

    body = _client(db).get("/v1/library/player/commands", headers=_auth(db)).json()
    assert body["commands"] == []
    row = db.execute(
        "SELECT status FROM playback_commands WHERE id = ?", (command_id,)
    ).fetchone()
    assert row["status"] == "expired"


def test_after_id_does_not_skip_same_second_commands(db):
    work_id, _, _, asset_id = _seed_single(db)
    from app.modules.library.repo_playback import PlaybackRepo

    repo = PlaybackRepo(db)
    repo.upsert_state("u1", work_id=work_id, asset_id=asset_id, status="playing")
    first = repo.enqueue_command("u1", "pause", work_id=work_id, asset_id=asset_id)
    second = repo.enqueue_command("u1", "resume", work_id=work_id, asset_id=asset_id)

    body = _client(db).get(
        f"/v1/library/player/commands?after_id={first}", headers=_auth(db)
    ).json()
    assert [row["id"] for row in body["commands"]] == [second]


def test_foreign_after_id_does_not_hide_own_commands(db):
    work_id, _, _, asset_id = _seed_single(db, user_id="u1")
    other_work, _, _, other_asset = _seed_single(db, user_id="u2")
    from app.modules.library.repo_playback import PlaybackRepo

    repo = PlaybackRepo(db)
    repo.upsert_state("u1", work_id=work_id, asset_id=asset_id, status="playing")
    repo.upsert_state(
        "u2", work_id=other_work, asset_id=other_asset, status="playing"
    )
    foreign = repo.enqueue_command(
        "u2", "pause", work_id=other_work, asset_id=other_asset
    )
    own = repo.enqueue_command("u1", "pause", work_id=work_id, asset_id=asset_id)

    body = _client(db).get(
        f"/v1/library/player/commands?after_id={foreign}", headers=_auth(db)
    ).json()
    assert [row["id"] for row in body["commands"]] == [own]


def test_ack_is_idempotent_and_user_scoped(db):
    work_id, _, _, asset_id = _seed_single(db)
    client = _client(db)
    headers = _auth(db)
    client.put(
        "/v1/library/player",
        headers=headers,
        json={
            "work_id": work_id,
            "asset_id": asset_id,
            "status": "playing",
        },
    )
    created = client.post(
        "/v1/library/player/commands",
        headers=headers,
        json={"action": "pause"},
    ).json()
    command_id = created["command_id"]

    first = client.post(
        f"/v1/library/player/commands/{command_id}/ack",
        headers=headers,
        json={"status": "applied"},
    )
    assert first.status_code == 200
    assert first.json()["status"] == "applied"

    second = client.post(
        f"/v1/library/player/commands/{command_id}/ack",
        headers=headers,
        json={"status": "applied"},
    )
    assert second.status_code == 200
    assert second.json()["already_acked"] is True
    assert client.get("/v1/library/player/commands", headers=headers).json()["commands"] == []

    # Another user cannot ack it, and sees a 404 rather than a leak.
    other = _auth(db, "u2")
    foreign = client.post(
        f"/v1/library/player/commands/{command_id}/ack",
        headers=other,
        json={"status": "applied"},
    )
    assert foreign.status_code == 404


def test_no_active_player_when_heartbeat_is_missing_or_stale(db):
    work_id, _, _, asset_id = _seed_single(db)
    client = _client(db)
    headers = _auth(db)

    missing = client.post(
        "/v1/library/player/commands",
        headers=headers,
        json={"action": "play", "work_id": work_id},
    )
    assert missing.status_code == 409
    assert missing.json()["detail"] == "no_active_player"

    client.put(
        "/v1/library/player",
        headers=headers,
        json={"work_id": work_id, "asset_id": asset_id, "status": "playing"},
    )
    db.execute(
        "UPDATE playback_state SET heartbeat_at = datetime('now', '-2 minutes') "
        "WHERE user_id = 'u1'"
    )
    db.commit()
    stale = client.post(
        "/v1/library/player/commands",
        headers=headers,
        json={"action": "pause"},
    )
    assert stale.status_code == 409
    assert stale.json()["detail"] == "no_active_player"


def test_foreign_ids_are_404(db):
    work_id, _, _, asset_id = _seed_single(db, user_id="u1")
    client = _client(db)
    other = _auth(db, "u2")

    put = client.put(
        "/v1/library/player",
        headers=other,
        json={"work_id": work_id, "asset_id": asset_id, "status": "playing"},
    )
    assert put.status_code == 404

    # Give u2 their own heartbeat, then try to play u1's work.
    client.put(
        "/v1/library/player",
        headers=other,
        json={"status": "idle"},
    )
    command = client.post(
        "/v1/library/player/commands",
        headers=other,
        json={"action": "play", "work_id": work_id},
    )
    assert command.status_code == 404
    assert command.json()["detail"] == "work_not_found"


def test_app_mounts_player_routes(tmp_path, monkeypatch):
    monkeypatch.setenv("POTAETO_LIBRARY_ENABLED", "1")
    monkeypatch.setenv("POTAETO_LIBRARY_DIR", str(tmp_path / "library"))
    library_settings.cache_clear()

    from app.config import Settings
    from app.main import create_app

    app = create_app(Settings(db_path=str(tmp_path / "app.db"), cookie_secure=False))
    try:
        paths = set(app.openapi()["paths"])
        assert "/v1/library/player" in paths
        assert "/v1/library/player/commands" in paths
        assert "/v1/library/player/commands/{command_id}/ack" in paths
    finally:
        app.state.db.close()
        library_settings.cache_clear()
