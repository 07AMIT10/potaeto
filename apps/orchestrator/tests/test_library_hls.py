"""Tests for HLS path tickets and playlist/segment serving."""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.modules.library import api_hls as library_hls
from app.api.errors import install_error_handlers
from app.modules.library.api import router as library_router
from app.modules.library.api_hls import router as hls_router
from app.auth.pairing import PairingService
from app.db.repositories.users import UserRepo
from app.modules.library import media_token
from app.modules.library.media_token import MediaTicketSigner
from app.modules.library.settings import library_settings

PLAYLIST = (
    "#EXTM3U\n"
    "#EXT-X-VERSION:7\n"
    "#EXT-X-TARGETDURATION:10\n"
    '#EXT-X-MAP:URI="init.mp4"\n'
    "#EXTINF:10.000,\n"
    "seg_0000.m4s\n"
    "#EXT-X-ENDLIST\n"
)


def _client(db):
    app = FastAPI()
    app.state.db = db
    install_error_handlers(app)
    app.include_router(library_router)
    app.include_router(hls_router)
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


def _seed(db, root):
    from app.modules.library.repo import (
        AssetRepo,
        ChapterRepo,
        RecordingRepo,
        WorkRepo,
    )

    path = root / "works" / "w_1" / "01.mp3"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(range(256)) * 8)
    work_id = WorkRepo(db).create(title="The Example Book", user_id="u1")
    recording_id = RecordingRepo(db).create(
        work_id, source="personal", title="Read at home"
    )
    chapter_id = ChapterRepo(db).replace_for_recording(
        recording_id,
        [{"title": "Chapter 1", "start_seconds": 0, "end_seconds": 20}],
    )[0]
    asset_id = AssetRepo(db).upsert(
        recording_id,
        chapter_id=chapter_id,
        source_kind="local",
        source_ref="works/w_1/01.mp3",
        mime_type="audio/mpeg",
        bytes=2048,
        duration_seconds=20,
        sha256="abc123",
    )
    return asset_id


def _hls_tree(root: Path) -> Path:
    hls_dir = root / "variants" / "a_1" / "hls"
    hls_dir.mkdir(parents=True, exist_ok=True)
    (hls_dir / "index.m3u8").write_text(PLAYLIST, encoding="utf-8")
    (hls_dir / "init.mp4").write_bytes(b"init" * 16)
    (hls_dir / "seg_0000.m4s").write_bytes(b"seg0" * 32)
    return hls_dir


def _variant(asset_id: str, hls_dir: Path) -> dict:
    return {
        "id": "mv_1",
        "asset_id": asset_id,
        "kind": "hls",
        "path": str(hls_dir),
        "status": "ready",
        "bytes": 12_345,
        "duration_ms": 20_000,
    }


@pytest.fixture()
def hls_setup(db, library_env, monkeypatch):
    """Seed an asset plus a fake ``media_variants`` row for it."""
    asset_id = _seed(db, library_env)
    hls_dir = _hls_tree(library_env)
    rows = {asset_id: {"hls": _variant(asset_id, hls_dir)}}

    def fake_variant_rows(conn, lookup_asset_id):
        return rows.get(lookup_asset_id, {})

    monkeypatch.setattr(library_hls, "variant_rows", fake_variant_rows)
    client = _client(db)
    headers = _auth(db)
    return client, headers, asset_id, hls_dir, rows


def _hls_ticket(client, headers, asset_id):
    response = client.post(
        f"/v1/library/assets/{asset_id}/ticket", json={"variant": "hls"}, headers=headers
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_hls_ticket_returns_path_token_url(hls_setup):
    client, headers, asset_id, _, _ = hls_setup
    body = _hls_ticket(client, headers, asset_id)
    assert body["asset_id"] == asset_id
    assert body["token"].startswith("v1.")
    assert body["url"] == f"/v1/library/hls/{body['token']}/index.m3u8"
    assert "?t=" not in body["url"]
    assert body["mime_type"] == "application/vnd.apple.mpegurl"
    assert body["bytes"] == 12_345
    assert body["duration_seconds"] == 20.0
    assert body["expires_at"] >= int(time.time()) + 86_000


def test_hls_ticket_requires_variant(hls_setup, monkeypatch):
    client, headers, asset_id, _, rows = hls_setup
    rows.clear()
    response = client.post(
        f"/v1/library/assets/{asset_id}/ticket", json={"variant": "hls"}, headers=headers
    )
    assert response.status_code == 409
    assert response.json()["detail"] == "variant_unavailable"


def test_m4b_ticket_is_unchanged(hls_setup):
    client, headers, asset_id, _, _ = hls_setup
    response = client.post(f"/v1/library/assets/{asset_id}/ticket", headers=headers)
    assert response.status_code == 200
    body = response.json()
    assert body["url"] == f"/v1/library/media/{asset_id}?t={body['token']}"
    assert body["mime_type"] == "audio/mpeg"


def test_m4b_token_cannot_be_used_for_hls(hls_setup):
    client, _headers, asset_id, _, _ = hls_setup
    m4b_token = MediaTicketSigner("test-secret").issue(asset_id, "u1", "d1")
    response = client.get(f"/v1/library/hls/{m4b_token}/index.m3u8")
    assert response.status_code == 403


def test_hls_playlist_is_served_with_relative_uris(hls_setup):
    client, headers, asset_id, _, _ = hls_setup
    body = _hls_ticket(client, headers, asset_id)
    response = client.get(body["url"])
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/vnd.apple.mpegurl")
    assert response.headers["cache-control"] == "no-cache"
    playlist = response.text
    assert "#EXTM3U" in playlist
    assert '#EXT-X-MAP:URI="init.mp4"' in playlist
    assert "\nseg_0000.m4s" in playlist
    assert "?t=" not in playlist


def test_hls_playlist_head(hls_setup):
    client, headers, asset_id, _, _ = hls_setup
    body = _hls_ticket(client, headers, asset_id)
    response = client.head(body["url"])
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-cache"
    assert response.content == b""


def test_hls_init_and_segments_content_types(hls_setup):
    client, headers, asset_id, _, _ = hls_setup
    token = _hls_ticket(client, headers, asset_id)["token"]
    init = client.get(f"/v1/library/hls/{token}/init.mp4")
    assert init.status_code == 200
    assert init.headers["content-type"].startswith("audio/mp4")
    assert "immutable" in init.headers["cache-control"]
    segment = client.get(f"/v1/library/hls/{token}/seg_0000.m4s")
    assert segment.status_code == 200
    assert segment.headers["content-type"].startswith("video/iso.segment")
    assert "immutable" in segment.headers["cache-control"]
    assert segment.content == b"seg0" * 32


def test_hls_segment_supports_range(hls_setup):
    client, headers, asset_id, _, _ = hls_setup
    token = _hls_ticket(client, headers, asset_id)["token"]
    response = client.get(
        f"/v1/library/hls/{token}/seg_0000.m4s", headers={"Range": "bytes=0-3"}
    )
    assert response.status_code == 206
    assert response.content == b"seg0"


def test_hls_missing_segment_is_json_404(hls_setup):
    client, headers, asset_id, _, _ = hls_setup
    token = _hls_ticket(client, headers, asset_id)["token"]
    response = client.get(f"/v1/library/hls/{token}/seg_9999.m4s")
    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/json")
    assert response.json()["error"]["code"] == "not_found"


def test_hls_unknown_filename_is_json_404(hls_setup):
    client, headers, asset_id, _, _ = hls_setup
    token = _hls_ticket(client, headers, asset_id)["token"]
    response = client.get(f"/v1/library/hls/{token}/secrets.txt")
    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/json")


def test_hls_traversal_is_forbidden(hls_setup):
    client, headers, asset_id, _, _ = hls_setup
    token = _hls_ticket(client, headers, asset_id)["token"]
    response = client.get(f"/v1/library/hls/{token}/..%2F..%2Fetc%2Fpasswd")
    assert response.status_code == 403


def test_hls_symlink_escape_is_forbidden(hls_setup, tmp_path):
    client, headers, asset_id, hls_dir, _ = hls_setup
    outside = tmp_path / "outside.m4s"
    outside.write_bytes(b"secret")
    (hls_dir / "seg_0009.m4s").symlink_to(outside)
    token = _hls_ticket(client, headers, asset_id)["token"]
    response = client.get(f"/v1/library/hls/{token}/seg_0009.m4s")
    assert response.status_code == 403


def test_hls_expired_token_is_forbidden(hls_setup, monkeypatch):
    client, headers, asset_id, _, _ = hls_setup
    token = _hls_ticket(client, headers, asset_id)["token"]
    later = time.time() + 86_500
    monkeypatch.setattr(media_token.time, "time", lambda: later)
    response = client.get(f"/v1/library/hls/{token}/index.m3u8")
    assert response.status_code == 403


def test_hls_token_for_other_asset_is_forbidden(hls_setup, monkeypatch):
    client, headers, asset_id, hls_dir, _ = hls_setup
    token = _hls_ticket(client, headers, asset_id)["token"]
    monkeypatch.setattr(
        library_hls,
        "variant_rows",
        lambda conn, lookup_asset_id: {"hls": _variant("a_other", hls_dir)},
    )
    response = client.get(f"/v1/library/hls/{token}/index.m3u8")
    assert response.status_code == 403


def test_hls_missing_variant_is_json_404(hls_setup, monkeypatch):
    client, headers, asset_id, _, _ = hls_setup
    token = _hls_ticket(client, headers, asset_id)["token"]
    monkeypatch.setattr(library_hls, "variant_rows", lambda conn, lookup: {})
    response = client.get(f"/v1/library/hls/{token}/index.m3u8")
    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/json")


def test_hls_ticket_reads_real_media_variants_repo(db, library_env):
    from app.modules.library.repo_media_variants import MediaVariantRepo

    asset_id = _seed(db, library_env)
    hls_dir = _hls_tree(library_env)
    playlist_rel = (hls_dir / "index.m3u8").relative_to(library_env).as_posix()
    MediaVariantRepo(db).upsert(
        asset_id,
        "hls",
        playlist_rel,
        status="ready",
        bytes=4321,
        duration_ms=20_000,
    )
    client = _client(db)
    headers = _auth(db)
    body = _hls_ticket(client, headers, asset_id)
    assert body["bytes"] == 4321
    assert body["duration_seconds"] == 20.0
    assert client.get(body["url"]).status_code == 200


def test_hls_requires_ticket(db, library_env):
    client = _client(db)
    response = client.get("/v1/library/hls/garbage/index.m3u8")
    assert response.status_code == 403
