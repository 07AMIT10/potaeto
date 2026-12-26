"""Tests for the audiobook library API."""

from __future__ import annotations

import io

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.errors import install_error_handlers
from app.modules.library.api import router as library_router
from app.modules.library.api_imports import router as imports_router
from app.auth.pairing import PairingService
from app.db.repositories.users import UserRepo
from app.modules.library.settings import library_settings


def test_app_mounts_library_import_routes(tmp_path, monkeypatch):
    """Scan, upload, and LibriVox endpoints must be reachable through the app."""
    monkeypatch.setenv("POTAETO_LIBRARY_ENABLED", "1")
    monkeypatch.setenv("POTAETO_LIBRARY_DIR", str(tmp_path / "library"))
    library_settings.cache_clear()

    from app.config import Settings
    from app.main import create_app

    app = create_app(Settings(db_path=str(tmp_path / "app.db"), cookie_secure=False))
    try:
        paths = set(app.openapi()["paths"])
        assert "/v1/library/imports" in paths
        assert "/v1/library/imports/scan" in paths
        assert "/v1/library/imports/upload" in paths
        assert "/v1/library/sources/librivox/search" in paths
    finally:
        app.state.db.close()
        library_settings.cache_clear()


def _client(db):
    app = FastAPI()
    app.state.db = db
    install_error_handlers(app)
    app.include_router(library_router)
    app.include_router(imports_router)
    return TestClient(app)


def _auth(db, user_id="u1"):
    UserRepo(db).create(user_id, user_id=user_id)
    service = PairingService(db)
    token = service.exchange(service.create_code(user_id), "test-device").token
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture()
def library_env(tmp_path, monkeypatch):
    monkeypatch.setenv("POTAETO_LIBRARY_DIR", str(tmp_path / "library"))
    monkeypatch.setenv("POTAETO_MEDIA_TICKET_SECRET", "test-secret")
    library_settings.cache_clear()
    yield tmp_path / "library"
    library_settings.cache_clear()


def _seed(db, root, user_id="u1"):
    from app.modules.library.repo import (
        AssetRepo,
        ChapterRepo,
        RecordingRepo,
        WorkRepo,
    )

    path = root / "works" / "w_1" / "01.mp3"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(range(256)) * 8)
    work_id = WorkRepo(db).create(
        title="The Example Book", author="Example Author", user_id=user_id
    )
    recording_id = RecordingRepo(db).create(
        work_id, source="personal", title="Read at home"
    )
    chapters = ChapterRepo(db).replace_for_recording(
        recording_id,
        [{"title": "Chapter 1", "start_seconds": 0, "end_seconds": 20}],
    )
    asset_id = AssetRepo(db).upsert(
        recording_id,
        chapter_id=chapters[0],
        source_kind="local",
        source_ref="works/w_1/01.mp3",
        mime_type="audio/mpeg",
        bytes=2048,
        duration_seconds=20,
        sha256="abc123",
    )
    return work_id, recording_id, chapters[0], asset_id


def test_requires_device_auth(db):
    response = _client(db).get("/v1/library/works")
    assert response.status_code == 401


def test_list_detail_and_chapters(db, library_env):
    work_id, recording_id, _, _ = _seed(db, library_env)
    client = _client(db)
    headers = _auth(db)

    listing = client.get("/v1/library/works", headers=headers)
    assert listing.status_code == 200
    assert [w["id"] for w in listing.json()["works"]] == [work_id]

    detail = client.get(f"/v1/library/works/{work_id}", headers=headers)
    assert detail.status_code == 200
    body = detail.json()
    assert body["work"]["title"] == "The Example Book"
    assert body["recordings"][0]["id"] == recording_id
    assert body["chapters"][0]["title"] == "Chapter 1"

    chapters = client.get(f"/v1/library/works/{work_id}/chapters", headers=headers)
    assert chapters.status_code == 200
    assert len(chapters.json()["chapters"]) == 1


def test_patch_and_delete(db, library_env):
    work_id, _, _, _ = _seed(db, library_env)
    client = _client(db)
    headers = _auth(db)
    patched = client.patch(
        f"/v1/library/works/{work_id}",
        json={"title": "Renamed", "author": "Someone"},
        headers=headers,
    )
    assert patched.status_code == 200
    assert patched.json()["work"]["title"] == "Renamed"
    assert client.delete(f"/v1/library/works/{work_id}", headers=headers).status_code == 204
    assert client.get(f"/v1/library/works/{work_id}", headers=headers).status_code == 404


def test_status_reports_capabilities(db, library_env):
    client = _client(db)
    response = client.get("/v1/library/status", headers=_auth(db))
    assert response.status_code == 200
    body = response.json()
    assert "capabilities" in body
    assert "storage" in body
    assert "free_bytes" in body["storage"]
    assert str(library_env) not in response.text


def test_media_ticket_and_range(db, library_env):
    _, _, _, asset_id = _seed(db, library_env)
    client = _client(db)
    headers = _auth(db)
    ticket = client.post(f"/v1/library/assets/{asset_id}/ticket", headers=headers)
    assert ticket.status_code == 200
    url = ticket.json()["url"]
    response = client.get(url, headers={"Range": "bytes=0-1023"})
    assert response.status_code == 206
    assert response.headers["content-range"] == "bytes 0-1023/2048"
    assert len(response.content) == 1024

    other = client.post(
        "/v1/library/assets/a_missing/ticket", headers=headers
    )
    assert other.status_code == 404


def test_ticket_is_scoped_to_asset(db, library_env):
    _, _, _, asset_id = _seed(db, library_env)
    client = _client(db)
    headers = _auth(db)
    token = client.post(
        f"/v1/library/assets/{asset_id}/ticket", headers=headers
    ).json()["token"]
    response = client.get(
        f"/v1/library/media/a_other?t={token}", headers={"Range": "bytes=0-1"}
    )
    assert response.status_code == 403


def test_media_rejects_hls_ticket(db, library_env):
    from app.modules.library.media_token import MediaTicketSigner

    _, _, _, asset_id = _seed(db, library_env)
    client = _client(db)
    token = MediaTicketSigner("test-secret").issue(asset_id, "u1", "d1", kind="hls")
    response = client.get(f"/v1/library/media/{asset_id}?t={token}")
    assert response.status_code == 403


def _seed_multifile(db, root, user_id="u1"):
    """A chapter-per-MP3 book: one chapter and one asset per file."""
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
    chapter_ids = ChapterRepo(db).replace_for_recording(
        recording_id,
        [
            {"title": "Chapter 1", "start_seconds": 0, "end_seconds": 20},
            {"title": "Chapter 2", "start_seconds": 0, "end_seconds": 30},
        ],
    )
    asset_ids = []
    for index, chapter_id in enumerate(chapter_ids):
        path = root / "works" / "w_2" / f"{index + 1:02d}.mp3"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(bytes(range(256)) * 8)
        asset_ids.append(
            AssetRepo(db).upsert(
                recording_id,
                chapter_id=chapter_id,
                source_kind="local",
                source_ref=f"works/w_2/{index + 1:02d}.mp3",
                mime_type="audio/mpeg",
                bytes=2048,
                duration_seconds=20 + index * 10,
                seq=index,
            )
        )
    return work_id, recording_id, chapter_ids, asset_ids


def test_work_detail_exposes_recording_asset_and_variants(db, library_env):
    from app.modules.library.repo import AssetRepo

    work_id, recording_id, _, _ = _seed(db, library_env)
    recording_asset = AssetRepo(db).upsert(
        recording_id,
        chapter_id=None,
        source_kind="local",
        source_ref="works/w_1/book.m4b",
        variant="m4b",
        mime_type="audio/mp4",
        bytes=4096,
        duration_seconds=60,
    )
    client = _client(db)
    body = client.get(f"/v1/library/works/{work_id}", headers=_auth(db)).json()
    assert body["asset_id"] == recording_asset
    assert body["variants"] == {"m4b": True, "hls": False}
    assert body["chapters"][0]["start_seconds"] == 0
    assert body["chapters"][0]["end_seconds"] == 20
    # Single-file books keep chapter asset ids null and use the work asset.
    assert body["chapters"][0]["asset_id"] is None


def test_work_detail_exposes_per_chapter_assets(db, library_env):
    work_id, _, chapter_ids, asset_ids = _seed_multifile(db, library_env)
    client = _client(db)
    headers = _auth(db)

    body = client.get(f"/v1/library/works/{work_id}", headers=headers).json()
    assert body["asset_id"] == asset_ids[0]
    assert [chapter["asset_id"] for chapter in body["chapters"]] == asset_ids

    chapters = client.get(
        f"/v1/library/works/{work_id}/chapters", headers=headers
    ).json()["chapters"]
    assert [chapter["id"] for chapter in chapters] == chapter_ids
    assert [chapter["asset_id"] for chapter in chapters] == asset_ids


def test_progress_reports_the_chapter_offset_for_multifile_books(db, library_env):
    work_id, _, _, asset_ids = _seed_multifile(db, library_env)
    client = _client(db)
    headers = _auth(db)

    response = client.put(
        f"/v1/library/progress/{asset_ids[1]}",
        headers=headers,
        json={"position_seconds": 10, "duration_seconds": 30},
    )
    assert response.status_code == 200, response.text
    assert response.json()["chapter_start_seconds"] == 20

    rows = client.get("/v1/library/progress", headers=headers).json()["progress"]
    row = next(item for item in rows if item["asset_id"] == asset_ids[1])
    assert row["position_seconds"] == 10
    assert row["chapter_start_seconds"] == 20


def test_work_detail_hides_assets_that_are_not_ready(db, library_env):
    from app.modules.library.repo import AssetRepo

    work_id, _, _, asset_ids = _seed_multifile(db, library_env)
    AssetRepo(db).mark_status(asset_ids[0], "pending")

    body = _client(db).get(f"/v1/library/works/{work_id}", headers=_auth(db)).json()
    assert [chapter["asset_id"] for chapter in body["chapters"]] == [
        None,
        asset_ids[1],
    ]


def test_work_detail_falls_back_to_first_asset(db, library_env):
    work_id, _, _, chapter_asset = _seed(db, library_env)
    client = _client(db)
    body = client.get(f"/v1/library/works/{work_id}", headers=_auth(db)).json()
    assert body["asset_id"] == chapter_asset
    assert body["variants"] == {"m4b": True, "hls": False}


def test_work_detail_reports_hls_variant_available(db, library_env, monkeypatch):
    from app.modules.library import api_hls as library_hls

    work_id, _, _, asset_id = _seed(db, library_env)
    monkeypatch.setattr(
        library_hls,
        "variant_rows",
        lambda conn, lookup_asset_id: {
            "hls": {"asset_id": lookup_asset_id, "kind": "hls", "status": "ready"}
        },
    )
    client = _client(db)
    body = client.get(f"/v1/library/works/{work_id}", headers=_auth(db)).json()
    assert body["asset_id"] == asset_id
    assert body["variants"] == {"m4b": True, "hls": True}


def test_ticket_rejects_unknown_variant(db, library_env):
    _, _, _, asset_id = _seed(db, library_env)
    client = _client(db)
    response = client.post(
        f"/v1/library/assets/{asset_id}/ticket",
        json={"variant": "dash"},
        headers=_auth(db),
    )
    assert response.status_code == 422


def test_media_serves_derived_m4b_variant(db, library_env, monkeypatch):
    from app.modules.library import api_hls as library_hls

    _, _, _, asset_id = _seed(db, library_env)
    derived = library_env / "derived" / asset_id / "book.m4b"
    derived.parent.mkdir(parents=True, exist_ok=True)
    derived.write_bytes(bytes(range(256)) * 4)
    monkeypatch.setattr(
        library_hls,
        "variant_rows",
        lambda conn, lookup_asset_id: {
            "m4b": {
                "asset_id": lookup_asset_id,
                "kind": "m4b",
                "path": f"derived/{lookup_asset_id}/book.m4b",
                "status": "ready",
                "mime_type": "audio/mp4",
                "bytes": 1024,
                "duration_ms": 60_000,
            }
        },
    )
    client = _client(db)
    headers = _auth(db)
    ticket = client.post(
        f"/v1/library/assets/{asset_id}/ticket",
        json={"variant": "m4b"},
        headers=headers,
    )
    assert ticket.status_code == 200
    body = ticket.json()
    assert body["url"] == f"/v1/library/media/{asset_id}?t={body['token']}"
    assert body["mime_type"] == "audio/mp4"
    assert body["bytes"] == 1024
    assert body["duration_seconds"] == 60.0
    response = client.get(body["url"], headers={"Range": "bytes=0-99"})
    assert response.status_code == 206
    assert response.headers["content-range"] == "bytes 0-99/1024"
    assert len(response.content) == 100


def test_media_ignores_variant_outside_library(db, library_env, monkeypatch, tmp_path):
    from app.modules.library import api_hls as library_hls

    _, _, _, asset_id = _seed(db, library_env)
    outside = tmp_path / "outside.m4b"
    outside.write_bytes(b"x" * 16)
    monkeypatch.setattr(
        library_hls,
        "variant_rows",
        lambda conn, lookup_asset_id: {
            "m4b": {
                "asset_id": lookup_asset_id,
                "kind": "m4b",
                "path": str(outside),
                "status": "ready",
            }
        },
    )
    client = _client(db)
    response = client.get(
        f"/v1/library/media/{asset_id}",
        headers={**_auth(db), "Range": "bytes=0-99"},
    )
    assert response.status_code == 206
    assert response.headers["content-range"] == "bytes 0-99/2048"


def test_media_accepts_device_auth(db, library_env):
    _, _, _, asset_id = _seed(db, library_env)
    client = _client(db)
    response = client.get(
        f"/v1/library/media/{asset_id}",
        headers={**_auth(db), "Range": "bytes=0-99"},
    )
    assert response.status_code == 206
    assert len(response.content) == 100


def test_progress_roundtrip(db, library_env):
    work_id, _, chapter_id, asset_id = _seed(db, library_env)
    client = _client(db)
    headers = _auth(db)
    put = client.put(
        f"/v1/library/progress/{asset_id}",
        json={
            "position_seconds": 12.5,
            "duration_seconds": 20,
            "chapter_id": chapter_id,
            "client_updated_at": "2026-01-01T00:00:00Z",
        },
        headers=headers,
    )
    assert put.status_code == 200
    assert put.json()["position_seconds"] == 12.5
    work_progress = client.get(
        f"/v1/library/works/{work_id}/progress", headers=headers
    )
    assert work_progress.status_code == 200
    assert work_progress.json()["position_seconds"] == 12.5


def test_progress_without_chapter_preserves_stored_chapter(db, library_env):
    """The native background reporter may not know the chapter.

    A write that omits ``chapter_id`` (the Kotlin reporter for books whose
    chapters live inside one asset) must never clear the chapter a foreground
    write already stored; it stays a position-only update.
    """
    work_id, _, chapter_id, asset_id = _seed(db, library_env)
    client = _client(db)
    headers = _auth(db)
    seeded = client.put(
        f"/v1/library/progress/{asset_id}",
        json={
            "position_seconds": 5,
            "chapter_id": chapter_id,
            "client_updated_at": "2026-01-01T00:00:00Z",
        },
        headers=headers,
    )
    assert seeded.status_code == 200
    assert seeded.json()["chapter_id"] == chapter_id

    updated = client.put(
        f"/v1/library/progress/{asset_id}",
        json={
            "position_seconds": 6,
            "client_updated_at": "2026-01-01T00:01:00Z",
        },
        headers=headers,
    )
    assert updated.status_code == 200
    assert updated.json()["chapter_id"] == chapter_id
    assert updated.json()["position_seconds"] == 6

    # The write is attributed to the authenticated device (the native
    # background reporter has no body field of its own).
    row = db.execute(
        "SELECT device_id FROM listening_progress WHERE user_id='u1' AND asset_id=?",
        (asset_id,),
    ).fetchone()
    assert row is not None and row["device_id"]


def test_progress_trace_records_before_and_after(db, library_env):
    """Two progress writes leave an old -> new audit row for each one."""
    _, _, _, asset_id = _seed(db, library_env)
    client = _client(db)
    headers = _auth(db)

    for position, stamp in (
        (100, "2026-01-01T00:00:00Z"),
        (200, "2026-01-01T00:01:00Z"),
    ):
        response = client.put(
            f"/v1/library/progress/{asset_id}",
            json={"position_seconds": position, "client_updated_at": stamp},
            headers=headers,
        )
        assert response.status_code == 200, response.text

    trace = client.get(f"/v1/library/progress/{asset_id}/trace", headers=headers)
    assert trace.status_code == 200, trace.text
    events = trace.json()["events"]
    assert len(events) == 2
    newest, oldest = events
    assert (newest["old_position_seconds"], newest["new_position_seconds"]) == (
        100,
        200,
    )
    assert (oldest["old_position_seconds"], oldest["new_position_seconds"]) == (
        None,
        100,
    )
    assert newest["old_client_updated_at"] == "2026-01-01T00:00:00Z"
    assert newest["new_client_updated_at"] == "2026-01-01T00:01:00Z"
    for event in events:
        assert event["source"] == "progress_api"
        assert event["device_id"] == events[0]["device_id"]
        assert event["device_id"]
        assert event["endpoint"] == "/v1/library/progress/{asset_id}"
        assert event["applied"] == 1
        assert event["reason"] == "ok"
        assert event["asset_id"] == asset_id
        assert event["raw_json"]["source"] == "progress_api"


def test_progress_trace_records_stale_client_time(db, library_env):
    """An ignored stale write is traced and leaves the newer position intact."""
    _, _, _, asset_id = _seed(db, library_env)
    client = _client(db)
    headers = _auth(db)

    newer = client.put(
        f"/v1/library/progress/{asset_id}",
        json={
            "position_seconds": 200,
            "client_updated_at": "2026-02-01T00:00:00Z",
        },
        headers=headers,
    )
    assert newer.status_code == 200
    stale = client.put(
        f"/v1/library/progress/{asset_id}",
        json={
            "position_seconds": 500,
            "client_updated_at": "2026-01-01T00:00:00Z",
        },
        headers=headers,
    )
    assert stale.status_code == 200
    assert stale.json()["position_seconds"] == 200

    events = client.get(
        f"/v1/library/progress/{asset_id}/trace", headers=headers
    ).json()["events"]
    assert len(events) == 2
    ignored = events[0]
    assert ignored["applied"] == 0
    assert ignored["reason"] == "stale_client_time"
    assert ignored["old_position_seconds"] == 200
    assert ignored["new_position_seconds"] == 500
    assert ignored["new_client_updated_at"] == "2026-01-01T00:00:00Z"
    assert events[1]["applied"] == 1


def test_progress_trace_is_user_scoped(db, library_env):
    """A foreign device cannot read another user's audit trail."""
    _, _, _, asset_id = _seed(db, library_env)
    client = _client(db)
    owner = _auth(db, "u1")
    response = client.put(
        f"/v1/library/progress/{asset_id}",
        json={"position_seconds": 30},
        headers=owner,
    )
    assert response.status_code == 200

    own = client.get(f"/v1/library/progress/{asset_id}/trace", headers=owner)
    assert own.status_code == 200
    assert len(own.json()["events"]) == 1

    foreign = client.get(
        f"/v1/library/progress/{asset_id}/trace", headers=_auth(db, "u2")
    )
    assert foreign.status_code == 404
    assert foreign.json()["detail"] == "asset_not_found"


def test_progress_trace_list_caps_at_500(db, library_env):
    _, _, _, asset_id = _seed(db, library_env)
    from app.modules.library.repo_progress_trace import ProgressTraceRepo

    repo = ProgressTraceRepo(db)
    for index in range(501):
        repo.record("u1", asset_id, source="other", new_position_seconds=index)

    response = _client(db).get(
        f"/v1/library/progress/{asset_id}/trace?limit=1000",
        headers=_auth(db),
    )
    assert response.status_code == 200
    assert len(response.json()["events"]) == 500


def test_progress_write_survives_trace_failure(db, library_env):
    """A broken audit table must never fail or alter the progress write."""
    work_id, _, _, asset_id = _seed(db, library_env)
    db.execute("DROP TABLE listening_progress_events")
    db.commit()
    client = _client(db)
    headers = _auth(db)

    response = client.put(
        f"/v1/library/progress/{asset_id}",
        json={"position_seconds": 42},
        headers=headers,
    )
    assert response.status_code == 200
    assert response.json()["position_seconds"] == 42
    work_progress = client.get(
        f"/v1/library/works/{work_id}/progress", headers=headers
    )
    assert work_progress.json()["position_seconds"] == 42


def test_bookmarks_crud(db, library_env):
    work_id, _, _, asset_id = _seed(db, library_env)
    client = _client(db)
    headers = _auth(db)
    created = client.post(
        f"/v1/library/works/{work_id}/bookmarks",
        json={"position_seconds": 9.5, "asset_id": asset_id, "label": "Note"},
        headers=headers,
    )
    assert created.status_code == 201
    bookmark_id = created.json()["id"]
    listed = client.get(f"/v1/library/works/{work_id}/bookmarks", headers=headers)
    assert [b["id"] for b in listed.json()["bookmarks"]] == [bookmark_id]
    assert client.delete(
        f"/v1/library/bookmarks/{bookmark_id}", headers=headers
    ).status_code == 204
    assert client.get(
        f"/v1/library/works/{work_id}/bookmarks", headers=headers
    ).json()["bookmarks"] == []


def test_import_create_list_cancel(db):
    client = _client(db)
    headers = _auth(db)
    created = client.post(
        "/v1/library/imports",
        json={"source": "librivox", "remote_id": "253"},
        headers=headers,
    )
    assert created.status_code == 202
    import_id = created.json()["id"]
    listing = client.get("/v1/library/imports", headers=headers)
    assert [i["id"] for i in listing.json()["imports"]] == [import_id]
    cancelled = client.post(f"/v1/library/imports/{import_id}/cancel", headers=headers)
    assert cancelled.status_code == 202
    assert client.get(
        f"/v1/library/imports/{import_id}", headers=headers
    ).json()["status"] == "cancelled"


def test_scan_import(db, tmp_path):
    root = tmp_path / "recordings"
    (root / "Book").mkdir(parents=True)
    client = _client(db)
    response = client.post(
        "/v1/library/imports/scan",
        json={"roots": [str(root)]},
        headers=_auth(db),
    )
    assert response.status_code == 202
    assert response.json()["kind"] == "scan"


def test_upload_import(db, library_env):
    client = _client(db)
    response = client.post(
        "/v1/library/imports/upload",
        files={"file": ("chapter.mp3", io.BytesIO(b"x" * 4096), "audio/mpeg")},
        data={"title": "Uploaded Book", "author": "Owner"},
        headers=_auth(db),
    )
    assert response.status_code == 202
    body = response.json()
    assert body["kind"] == "upload"
    assert list((library_env / "incoming").glob("*"))
