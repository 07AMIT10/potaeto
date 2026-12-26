"""Reading API: auth, import, progress, plan/play, and the device sync contract."""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from app.auth.pairing import PairingService
from app.modules.library.repo import AssetRepo, RecordingRepo, WorkRepo
from app.modules.library.repo_listening import ProgressRepo as ListeningProgressRepo
from app.modules.library.repo_reading import TextSourceRepo
from app.db.repositories.users import UserRepo
from app.modules.library.playback import PlaybackService
from app.modules.library.reading.kindle import make_sample_sidecar, read_azw3f_bytes
from app.modules.library.reading.service import ReadingService
from app.modules.library.reading.settings import reading_settings
from app.modules.library.reading.text import Paragraph, TextChapter, TextMap, write_text_map
from app.modules.library.reading.tokens import mint_file_token

FIXTURES = Path(__file__).parent / "fixtures" / "reading"
MINI_EPUB = FIXTURES / "mini.epub"


@pytest.fixture()
def reading_env(tmp_path: Path, monkeypatch):
    books = tmp_path / "books"
    books.mkdir()
    root = tmp_path / "reading"
    monkeypatch.setenv("POTAETO_READING_ENABLED", "1")
    monkeypatch.setenv("POTAETO_READING_ROOT", str(root))
    monkeypatch.setenv("POTAETO_READING_SCAN_ROOTS", str(books))
    monkeypatch.setenv("POTAETO_READING_SYNC_SECRET", "test-secret")
    monkeypatch.setenv("POTAETO_KINDLEUNPACK", "")
    monkeypatch.setenv("POTAETO_KINDLE_TEMPLATE", "")
    monkeypatch.setenv("POTAETO_KINDLE_ANNOTATION_TEMPLATE", "")
    reading_settings.cache_clear()
    yield {"books": books, "root": root}
    reading_settings.cache_clear()


@pytest.fixture()
def reading_client(reading_env, client):
    return client


def _ensure_user(db, user_id: str) -> None:
    repo = UserRepo(db)
    if repo.get(user_id) is None:
        repo.create(user_id, user_id=user_id)


def _headers(db, user_id: str) -> dict[str, str]:
    _ensure_user(db, user_id)
    service = PairingService(db)
    token = service.exchange(service.create_code(user_id), f"{user_id}-device").token
    return {"Authorization": f"Bearer {token}"}


def _seed_work(db, user_id: str, *, title="Example Book", duration=300.0):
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


def _text_map(work_id: str, *, asin=None) -> TextMap:
    chapters = []
    for no in (1, 2, 3):
        start = (no - 1) * 100
        chapters.append(
            TextChapter(
                chapter_no=no,
                title=f"Chapter {no}",
                level=2,
                narrated=True,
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
    db, work_id: str, user_id: str, *, text_map: TextMap | None = None
) -> None:
    text_map = text_map or _text_map(work_id)
    settings = reading_settings()
    relative = f"{work_id}/azw3/map.json"
    write_text_map(Path(settings.root) / relative, text_map)
    TextSourceRepo(db).upsert(
        user_id,
        work_id,
        format="azw3",
        source_path="book.azw3",
        cache_path=relative,
        title=text_map.title,
        author=text_map.author,
        asin=text_map.asin,
        total_chars=text_map.total_chars,
        total_bytes=text_map.total_bytes,
        chapter_count=len(text_map.chapters),
    )


def _sapiens_map(work_id: str) -> TextMap:
    chapter1 = TextChapter(
        chapter_no=1,
        title="1. An Animal of No Significance",
        level=2,
        narrated=True,
        start_char=0,
        end_char=37634,
        start_byte=12497,
        end_byte=50131,
        book_chapter_no=1,
        paragraphs=[
            Paragraph(
                start_char=0,
                start_byte=14518,
                text="On a hike in East Africa 2 million years ago, you might well have...",
            ),
            Paragraph(
                start_char=3059,
                start_byte=15556,
                text="Biologists classify organisms into species.",
            ),
        ],
    )
    chapter2 = TextChapter(
        chapter_no=2,
        title="2. The Tree of Knowledge",
        level=2,
        narrated=True,
        start_char=37634,
        end_char=84638,
        start_byte=50131,
        end_byte=97103,
        book_chapter_no=2,
        paragraphs=[
            Paragraph(
                start_char=37634,
                start_byte=50270,
                text="The Tree of Knowledge.",
            )
        ],
    )
    return TextMap(
        work_id=work_id,
        format="azw3",
        title="Sapiens",
        author="Harari, Yuval Noah",
        asin="B00ICN066A",
        total_chars=84638,
        total_bytes=1083132,
        chapters=[chapter1, chapter2],
    )


def _annotation(pos: int, *, guid="Sapiens:A5BEF812", asin="B00ICN066A") -> str:
    return "50193190=" + json.dumps(
        {
            "annotationData": {
                "readingStartTime": "1795382480121",
                "readingStartPosition": str(pos),
            },
            "modificationDate": "2026-11-22T21:21:21Z",
            "contentReference": {
                "format": "Mobi8",
                "guid": guid,
                "asin": asin,
                "type": "EBOK",
                "version": 0,
            },
            "action": "Create",
            "position": {"pos": pos, "state": "00003cc4", "begin": pos},
            "type": "LastPositionReadAnnotation",
        },
        separators=(",", ":"),
    )


def _sidecar(pos: int) -> bytes:
    return make_sample_sidecar(
        pos,
        timestamp_ms=1_795_382_480_121,
        page_history=[
            (60400, 1_795_000_000_000),
            (61431, 1_795_100_000_000),
            (pos, 1_795_382_480_121),
        ],
    )


def _url_path(url: str) -> str:
    parsed = urlsplit(url)
    return parsed.path


def test_reading_routes_require_device(reading_client) -> None:
    assert reading_client.get("/v1/reading/status").status_code == 401
    assert (
        reading_client.get("/v1/reading/works").status_code == 401
    )
    assert (
        reading_client.get("/v1/reading/works/w1/status").status_code == 401
    )


def test_import_get_status_and_user_isolation(
    reading_client, api_db, reading_env, auth_headers
) -> None:
    work_id, _, _ = _seed_work(api_db, "auth-user")
    work_other, _, _ = _seed_work(api_db, "other")
    import shutil

    shutil.copyfile(MINI_EPUB, reading_env["books"] / "mini.epub")

    response = reading_client.post(
        f"/v1/reading/works/{work_id}/text",
        headers=auth_headers,
        json={"path": "mini.epub"},
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["format"] == "epub"
    assert body["chapter_count"] == 3
    assert body["source_path"] == "mini.epub"
    first_id = body["id"]

    again = reading_client.post(
        f"/v1/reading/works/{work_id}/text",
        headers=auth_headers,
        json={"path": "mini.epub"},
    )
    assert again.status_code == 201
    assert again.json()["id"] == first_id

    fetched = reading_client.get(
        f"/v1/reading/works/{work_id}/text", headers=auth_headers
    )
    assert fetched.status_code == 200
    assert fetched.json()["chapters"][0]["title"] == "Chapter One"

    status = reading_client.get(
        f"/v1/reading/works/{work_id}/status", headers=auth_headers
    )
    assert status.status_code == 200
    assert status.json()["has_text"] is True
    assert status.json()["kindle"] is None

    foreign = reading_client.get(
        f"/v1/reading/works/{work_other}/status", headers=auth_headers
    )
    assert foreign.status_code == 404
    missing = reading_client.get(
        "/v1/reading/works/w_missing/status", headers=auth_headers
    )
    assert missing.status_code == 404

    invalid = reading_client.post(
        f"/v1/reading/works/{work_id}/text", headers=auth_headers, json={}
    )
    assert invalid.status_code == 422


def test_kindle_audio_plan_play_and_to_kindle(
    reading_client, api_db, auth_headers
) -> None:
    work_id, _, asset_id = _seed_work(api_db, "auth-user", duration=300)
    _seed_text(api_db, work_id, "auth-user")
    PlaybackService(api_db).put_state(
        "auth-user",
        work_id=work_id,
        asset_id=asset_id,
        position_seconds=0,
        status="playing",
        device_id="d1",
    )

    kindle = reading_client.post(
        f"/v1/reading/works/{work_id}/kindle",
        headers=auth_headers,
        json={"lpr": 150, "captured_at": "2026-11-22T10:00:00Z"},
    )
    assert kindle.status_code == 200, kindle.text
    assert kindle.json()["progress"]["chapter_no"] == 2
    assert kindle.json()["progress"]["chapter_fraction"] == 0.5

    status = reading_client.get(
        f"/v1/reading/works/{work_id}/status", headers=auth_headers
    ).json()
    assert status["mapped"]["mapped_audio_seconds"] == 150
    assert status["mapped"]["recall_seconds"] == 50

    plan = reading_client.post(
        f"/v1/reading/works/{work_id}/plan",
        headers=auth_headers,
        json={"direction": "to_audio"},
    )
    assert plan.status_code == 200
    assert plan.json()["action"] == "play_audio"
    assert plan.json()["audio_seconds"] == 100

    play = reading_client.post(
        f"/v1/reading/works/{work_id}/play",
        headers=auth_headers,
        json={"recall": True},
    )
    assert play.status_code == 200, play.text
    assert play.json()["status"] == "queued"
    commands = api_db.execute("SELECT * FROM playback_commands").fetchall()
    assert len(commands) == 1
    assert commands[0]["position_seconds"] == 100

    audio = reading_client.post(
        f"/v1/reading/works/{work_id}/audio",
        headers=auth_headers,
        json={"audio_seconds": 200},
    )
    assert audio.status_code == 200

    plan = reading_client.post(
        f"/v1/reading/works/{work_id}/plan",
        headers=auth_headers,
        json={"direction": "auto"},
    )
    assert plan.json()["direction"] == "to_kindle"
    assert plan.json()["action"] == "write_kindle"

    payload = reading_client.post(
        f"/v1/reading/works/{work_id}/to-kindle",
        headers=auth_headers,
        json={},
    )
    assert payload.status_code == 200, payload.text
    body = payload.json()
    assert body["lpr"] == 200
    assert body["applied"] is False
    assert body["needs_template"] is True
    assert body["sidecar_b64"] is None


def test_play_requires_an_active_player(
    reading_client, api_db, auth_headers
) -> None:
    work_id, _, _ = _seed_work(api_db, "auth-user", duration=300)
    _seed_text(api_db, work_id, "auth-user")
    reading_client.post(
        f"/v1/reading/works/{work_id}/kindle",
        headers=auth_headers,
        json={"lpr": 150},
    )
    response = reading_client.post(
        f"/v1/reading/works/{work_id}/play",
        headers=auth_headers,
        json={},
    )
    assert response.status_code == 409
    assert "no_active_player" in response.text
    assert api_db.execute("SELECT COUNT(*) FROM playback_commands").fetchone()[0] == 0


def test_play_without_audio_is_a_clear_conflict(
    reading_client, api_db, auth_headers
) -> None:
    work_id, _, _asset_id = _seed_work(api_db, "auth-user", duration=0)
    _seed_text(api_db, work_id, "auth-user")
    reading_client.post(
        f"/v1/reading/works/{work_id}/kindle",
        headers=auth_headers,
        json={"lpr": 150},
    )
    response = reading_client.post(
        f"/v1/reading/works/{work_id}/play",
        headers=auth_headers,
        json={},
    )
    assert response.status_code == 409
    assert "audio" in response.text.lower()


def _seed_sapiens(db, user_id: str):
    work_id, _, _ = _seed_work(db, user_id, title="Sapiens", duration=55122.92)
    source = TextSourceRepo(db).upsert(
        user_id,
        work_id,
        format="azw3",
        source_path="sapiens.azw3",
        cache_path=f"{work_id}/azw3/map.json",
        title="Sapiens",
        author="Harari, Yuval Noah",
        asin="B00ICN066A",
        total_chars=84638,
        total_bytes=1083132,
        chapter_count=2,
    )
    write_text_map(Path(reading_settings().root) / source.cache_path, _sapiens_map(work_id))
    service = ReadingService(db)
    service.set_anchors(
        user_id,
        work_id,
        [
            {"book_chapter_no": 1, "audio_seconds": 26.0},
            {"book_chapter_no": 2, "audio_seconds": 2292.4},
        ],
        audio_end_seconds=55122.92,
    )
    return work_id


def test_multipart_sync_contract_writes_patched_files(
    reading_client, api_db, auth_headers, reading_env
) -> None:
    work_id = _seed_sapiens(api_db, "auth-user")
    ReadingService(api_db).ingest_audio(
        "auth-user", work_id, 210.22, captured_at="2026-11-23T00:00:00Z"
    )

    annotation = _annotation(12497)
    sidecar = _sidecar(12497)
    response = reading_client.post(
        "/v1/reading/kindle/sync",
        headers=auth_headers,
        files={
            "annotation": ("annotation_1", annotation.encode(), "text/plain"),
            "sidecar": ("book.azw3f", sidecar, "application/octet-stream"),
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is True
    assert body["action"] == "write"
    assert body["lpr"] == 15556
    assert body["sidecar_url"].startswith("http")
    assert body["annotation_url"].startswith("http")

    other_headers = _headers(api_db, "other")
    wrong_user = reading_client.get(
        _url_path(body["sidecar_url"]), headers=other_headers
    )
    assert wrong_user.status_code == 404

    sidecar_response = reading_client.get(
        _url_path(body["sidecar_url"]), headers=auth_headers
    )
    assert sidecar_response.status_code == 200
    parsed = read_azw3f_bytes(sidecar_response.content)
    assert parsed["lpr"] == 15556
    assert parsed["fpr"] == 15556
    assert parsed["page_history"][-1]["position"] == 15556

    annotation_response = reading_client.get(
        _url_path(body["annotation_url"]), headers=auth_headers
    )
    assert annotation_response.status_code == 200
    patched = json.loads(annotation_response.text.split("=", 1)[1])
    assert patched["position"]["pos"] == 15556
    assert patched["position"]["begin"] == 15556

    reused = reading_client.get(
        _url_path(body["sidecar_url"]), headers=auth_headers
    )
    assert reused.status_code == 401

    # Repeated taps are idempotent: the same position yields the same target.
    progress = api_db.execute(
        "SELECT * FROM reading_progress WHERE source = 'kindle'"
    ).fetchone()
    assert progress["position_value"] == 12497


def test_sync_repeat_is_idempotent(reading_client, api_db, auth_headers) -> None:
    work_id = _seed_sapiens(api_db, "auth-user")
    ReadingService(api_db).ingest_audio(
        "auth-user", work_id, 210.22, captured_at="2026-11-23T00:00:00Z"
    )
    files = {
        "annotation": ("annotation_1", _annotation(12497).encode(), "text/plain"),
        "sidecar": ("book.azw3f", _sidecar(12497), "application/octet-stream"),
    }
    first = reading_client.post(
        "/v1/reading/kindle/sync", headers=auth_headers, files=files
    ).json()
    second = reading_client.post(
        "/v1/reading/kindle/sync", headers=auth_headers, files=files
    ).json()
    assert first["lpr"] == second["lpr"] == 15556
    assert first["action"] == second["action"] == "write"
    count = api_db.execute(
        "SELECT COUNT(*) FROM reading_progress WHERE source = 'kindle'"
    ).fetchone()[0]
    assert count == 1


def test_sync_unknown_guid_is_404(reading_client, api_db, auth_headers) -> None:
    _seed_sapiens(api_db, "auth-user")
    response = reading_client.post(
        "/v1/reading/kindle/sync",
        headers=auth_headers,
        files={
            "annotation": (
                "annotation_1",
                _annotation(12497, guid="Unknown:000", asin="B000UNKNOWN").encode(),
                "text/plain",
            ),
            "sidecar": ("book.azw3f", _sidecar(12497), "application/octet-stream"),
        },
    )
    assert response.status_code == 404
    body = response.json()
    assert body["ok"] is False
    assert body["error"] == "work_not_found"
    assert "message" in body


def test_sync_position_mismatch_is_409(reading_client, api_db, auth_headers) -> None:
    _seed_sapiens(api_db, "auth-user")
    response = reading_client.post(
        "/v1/reading/kindle/sync",
        headers=auth_headers,
        files={
            "annotation": ("annotation_1", _annotation(12497).encode(), "text/plain"),
            "sidecar": ("book.azw3f", _sidecar(15556), "application/octet-stream"),
        },
    )
    assert response.status_code == 409
    assert response.json()["error"] == "position_mismatch"


def test_sync_without_a_text_source_is_409_but_stores_progress(
    reading_client, api_db, auth_headers
) -> None:
    work_id, _, _ = _seed_work(
        api_db, "auth-user", title="Sapiens", duration=55122.92
    )
    response = reading_client.post(
        "/v1/reading/kindle/sync",
        headers=auth_headers,
        files={
            "annotation": ("annotation_1", _annotation(12497).encode(), "text/plain"),
            "sidecar": ("book.azw3f", _sidecar(12497), "application/octet-stream"),
        },
    )
    assert response.status_code == 409
    assert response.json()["error"] == "no_text_source"
    stored = api_db.execute(
        "SELECT position_value FROM reading_progress WHERE user_id = ? AND work_id = ?",
        ("auth-user", work_id),
    ).fetchone()
    assert stored is not None and stored["position_value"] == 12497


def _asset_for_work(db, work_id: str) -> str:
    row = db.execute(
        "SELECT a.id FROM assets a JOIN recordings r ON r.id = a.recording_id "
        "WHERE r.work_id = ? ORDER BY a.seq, a.id LIMIT 1",
        (work_id,),
    ).fetchone()
    assert row is not None
    return str(row["id"])


def test_sync_uses_library_listening_progress(
    reading_client, api_db, auth_headers
) -> None:
    work_id = _seed_sapiens(api_db, "auth-user")
    asset_id = _asset_for_work(api_db, work_id)
    ListeningProgressRepo(api_db).upsert(
        "auth-user",
        work_id,
        asset_id,
        210.22,
        duration_seconds=55122.92,
        client_updated_at="2026-11-23T00:00:00Z",
    )

    response = reading_client.post(
        "/v1/reading/kindle/sync",
        headers=auth_headers,
        files={
            "annotation": ("annotation_1", _annotation(12497).encode(), "text/plain"),
            "sidecar": ("book.azw3f", _sidecar(12497), "application/octet-stream"),
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["action"] == "write"
    assert body["lpr"] == 15556
    assert body["audio_source"] == "library"

    downloaded = reading_client.get(
        _url_path(body["sidecar_url"]), headers=auth_headers
    )
    assert downloaded.status_code == 200
    assert read_azw3f_bytes(downloaded.content)["lpr"] == 15556


def test_sync_explicit_reading_audio_wins_over_library(
    reading_client, api_db, auth_headers
) -> None:
    work_id = _seed_sapiens(api_db, "auth-user")
    asset_id = _asset_for_work(api_db, work_id)
    ListeningProgressRepo(api_db).upsert(
        "auth-user",
        work_id,
        asset_id,
        300,
        duration_seconds=55122.92,
        client_updated_at="2026-11-23T05:00:00Z",
    )
    ReadingService(api_db).ingest_audio(
        "auth-user", work_id, 210.22, captured_at="2026-11-23T01:00:00Z"
    )

    response = reading_client.post(
        "/v1/reading/kindle/sync",
        headers=auth_headers,
        files={
            "annotation": ("annotation_1", _annotation(12497).encode(), "text/plain"),
            "sidecar": ("book.azw3f", _sidecar(12497), "application/octet-stream"),
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["action"] == "write"
    assert body["lpr"] == 15556
    assert body["audio_source"] == "reading_progress"


def test_sync_without_audio_returns_original_bytes(
    reading_client, api_db, auth_headers
) -> None:
    _seed_sapiens(api_db, "auth-user")
    annotation = _annotation(12497)
    sidecar = _sidecar(12497)
    response = reading_client.post(
        "/v1/reading/kindle/sync",
        headers=auth_headers,
        files={
            "annotation": ("annotation_1", annotation.encode(), "text/plain"),
            "sidecar": ("book.azw3f", sidecar, "application/octet-stream"),
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["action"] == "none"
    assert body["lpr"] == 12497
    downloaded = reading_client.get(
        _url_path(body["sidecar_url"]), headers=auth_headers
    )
    assert downloaded.content == sidecar


def test_sync_token_expiry_and_bad_token(
    reading_client, api_db, auth_headers
) -> None:
    work_id = _seed_sapiens(api_db, "auth-user")
    expired = mint_file_token(
        "test-secret",
        user_id="auth-user",
        work_id=work_id,
        kind="sidecar",
        filename="x.azw3f",
        ttl_seconds=-1,
    )
    response = reading_client.get(
        f"/v1/reading/kindle/files/{expired}", headers=auth_headers
    )
    assert response.status_code == 401
    assert response.json()["error"] == "invalid_token"

    bogus = reading_client.get(
        "/v1/reading/kindle/files/not-a-token", headers=auth_headers
    )
    assert bogus.status_code == 401
