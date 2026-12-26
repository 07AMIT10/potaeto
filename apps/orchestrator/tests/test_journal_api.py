"""HTTP contract for `/v1/journal` (ingest + read API, Task 2).

All fixtures are synthetic; segment payloads are arbitrary bytes whose
SHA-256 the client computes exactly as the web uploader does.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime

import pytest

from app.auth.pairing import PairingService
from app.modules.journal.repo import JournalRepo
from app.db.repositories.users import UserRepo
from app.modules.journal.storage import JournalPaths

PREFIX = "/v1/journal"
CAPTURED_AT = "2025-06-15T21:30:00+00:00"


@pytest.fixture()
def journal_paths(client, tmp_path):
    paths = JournalPaths(tmp_path / "journal")
    paths.ensure()
    client.app.state.journal_paths = paths
    return paths


def _foreign_headers(db, user_id: str = "u2") -> dict[str, str]:
    UserRepo(db).create(user_id, user_id=user_id)
    service = PairingService(db)
    token = service.exchange(service.create_code(user_id), f"{user_id}-device").token
    return {"Authorization": f"Bearer {token}"}


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _create(client, headers, **overrides):
    payload: dict[str, object] = {
        "entry_id": "j_entry1",
        "device_id": "dev-1",
        "session_id": "sess-1",
        "captured_at": CAPTURED_AT,
        "tz_offset_min": 0,
        "modality": "video",
        "prompt_text": "What happened today?",
        "energy_1_10": 6,
        "mood_1_5": 3,
    }
    payload.update(overrides)
    return client.post(f"{PREFIX}/sessions", json=payload, headers=headers)


def _put_segment(
    client,
    headers,
    entry_id,
    seq,
    data: bytes,
    *,
    sha=None,
    segment_id=None,
    content_type="video/webm",
    extra=None,
):
    hdrs = {
        "X-Segment-Id": segment_id or f"dev-1:sess-1:{seq}",
        "X-Sha256": sha or _sha(data),
        "Content-Type": content_type,
    }
    if extra:
        hdrs.update(extra)
    return client.put(
        f"{PREFIX}/sessions/{entry_id}/segments/{seq}",
        content=data,
        headers={**headers, **hdrs},
    )


def _put_all(client, headers, entry_id, blobs):
    acks = []
    for seq, blob in enumerate(blobs):
        resp = _put_segment(client, headers, entry_id, seq, blob)
        assert resp.status_code == 200, resp.text
        acks.append(resp.json())
    return acks


def _complete(
    client,
    headers,
    entry_id,
    *,
    duration_sec=90,
    segment_count=3,
    manifest_sha256="manifest-fixture",
):
    return client.post(
        f"{PREFIX}/sessions/{entry_id}/complete",
        json={
            "duration_sec": duration_sec,
            "segment_count": segment_count,
            "manifest_sha256": manifest_sha256,
        },
        headers=headers,
    )


# -- auth / create ------------------------------------------------------------


def test_requires_device_auth(client):
    assert client.get(f"{PREFIX}/sessions").status_code == 401
    assert client.post(f"{PREFIX}/sessions", json={}).status_code == 401
    assert client.get(f"{PREFIX}/sessions/j_x").status_code == 401
    assert client.head(f"{PREFIX}/sessions/j_x/segments/0").status_code == 401
    assert (
        client.put(f"{PREFIX}/sessions/j_x/segments/0", content=b"x").status_code == 401
    )
    assert client.post(f"{PREFIX}/sessions/j_x/complete", json={}).status_code == 401
    assert client.delete(f"{PREFIX}/sessions/j_x").status_code == 401
    assert client.get(f"{PREFIX}/settings").status_code == 401


def test_create_session_201_and_replay_is_duplicate_200(client, auth_headers):
    created = _create(client, auth_headers)
    assert created.status_code == 201
    body = created.json()
    assert body["id"] == "j_entry1"
    assert body["entry_id"] == "j_entry1"
    assert body["state"] == "receiving"
    assert body["device_id"] == "dev-1"
    assert body["session_id"] == "sess-1"
    assert body["duplicate"] is False

    replay = _create(client, auth_headers, energy_1_10=9)
    assert replay.status_code == 200
    replayed = replay.json()
    assert replayed["duplicate"] is True
    assert replayed["id"] == "j_entry1"
    assert replayed["energy_1_10"] == 6  # stored row returned unchanged


def test_create_session_validation(client, auth_headers):
    assert _create(client, auth_headers, modality="hologram").status_code == 400
    assert _create(client, auth_headers, energy_1_10=11).status_code == 400
    assert _create(client, auth_headers, mood_1_5=0).status_code == 400
    payload = {
        "entry_id": "j_bad",
        "session_id": "s",
        "captured_at": CAPTURED_AT,
    }
    assert (
        client.post(
            f"{PREFIX}/sessions", json=payload, headers=auth_headers
        ).status_code
        == 422
    )


# -- full lifecycle -----------------------------------------------------------


def test_full_lifecycle_create_put_complete_list(client, auth_headers, journal_paths):
    assert _create(client, auth_headers).status_code == 201
    blobs = [b"segment-zero", b"segment-one!", b"segment-two"]
    acks = _put_all(client, auth_headers, "j_entry1", blobs)
    for seq, ack in enumerate(acks):
        assert ack["segment_id"] == f"dev-1:sess-1:{seq}"
        assert ack["seq"] == seq
        assert ack["sha256"] == _sha(blobs[seq])
        assert ack["stored_bytes"] == len(blobs[seq])  # per-segment, uploader contract
        assert ack["duplicate"] is False

    done = _complete(client, auth_headers, "j_entry1")
    assert done.status_code == 200
    assert done.json()["state"] == "server_verified"
    assert done.json()["missing_seqs"] == []

    listed = client.get(f"{PREFIX}/sessions", headers=auth_headers)
    assert listed.status_code == 200
    rows = listed.json()["sessions"]
    assert len(rows) == 1
    row = rows[0]
    assert row["id"] == "j_entry1"
    assert row["state"] == "server_verified"
    assert "backup_verified_at" in row
    assert "offloaded_at" in row
    assert row["transcript_status"] == "pending"
    assert row["summary_status"] == "pending"
    assert row["segment_count"] == 3

    detail = client.get(f"{PREFIX}/sessions/j_entry1", headers=auth_headers)
    assert detail.status_code == 200
    assert detail.json()["state"] == "server_verified"


def test_head_segment_headers_only_stored_and_absent(
    client, auth_headers, journal_paths
):
    assert _create(client, auth_headers).status_code == 201
    absent = client.head(f"{PREFIX}/sessions/j_entry1/segments/0", headers=auth_headers)
    assert absent.status_code == 404
    assert absent.headers["x-stored-bytes"] == "0"
    assert absent.content == b""

    blob = b"head-probe-bytes"
    assert _put_segment(client, auth_headers, "j_entry1", 0, blob).status_code == 200
    stored = client.head(f"{PREFIX}/sessions/j_entry1/segments/0", headers=auth_headers)
    assert stored.status_code == 200
    assert stored.headers["x-stored-bytes"] == str(len(blob))
    assert stored.headers["x-sha256"] == _sha(blob)
    assert stored.content == b""


def test_head_unsealed_part_is_404_then_put_seals(client, auth_headers, journal_paths):
    # A crash after writing a full-size .part but before rename/record
    # must not read as "stored": only sealed+recorded segments are 200.
    assert _create(client, auth_headers).status_code == 201
    blob = b"crash-before-rename"
    part = journal_paths.part_path("j_entry1", CAPTURED_AT, 0, "webm")
    part.parent.mkdir(parents=True, exist_ok=True)
    part.write_bytes(blob)

    head = client.head(f"{PREFIX}/sessions/j_entry1/segments/0", headers=auth_headers)
    assert head.status_code == 404
    assert head.headers["x-stored-bytes"] == "0"
    assert "x-sha256" not in head.headers

    ack_resp = _put_segment(client, auth_headers, "j_entry1", 0, blob)
    assert ack_resp.status_code == 200
    assert ack_resp.json()["duplicate"] is False
    sealed = journal_paths.segment_path("j_entry1", CAPTURED_AT, 0, "webm")
    assert sealed.read_bytes() == blob

    stored = client.head(f"{PREFIX}/sessions/j_entry1/segments/0", headers=auth_headers)
    assert stored.status_code == 200
    assert stored.headers["x-stored-bytes"] == str(len(blob))
    assert stored.headers["x-sha256"] == _sha(blob)


def test_segment_reupload_is_duplicate_ack(client, auth_headers, journal_paths, api_db):
    assert _create(client, auth_headers).status_code == 201
    blob = b"duplicate-me"
    first = _put_segment(client, auth_headers, "j_entry1", 0, blob)
    assert first.status_code == 200
    assert first.json()["duplicate"] is False

    second = _put_segment(client, auth_headers, "j_entry1", 0, blob)
    assert second.status_code == 200
    body = second.json()
    assert body["duplicate"] is True
    assert body["stored_bytes"] == len(blob)
    assert body["sha256"] == _sha(blob)

    repo = JournalRepo(api_db)
    assert len(repo.list_segments("j_entry1", user_id="auth-user")) == 1
    sealed = journal_paths.segment_path("j_entry1", CAPTURED_AT, 0, "webm")
    assert sealed.read_bytes() == blob
    entry_dir = journal_paths.entry_video_dir("j_entry1", CAPTURED_AT)
    files = [p for p in entry_dir.iterdir() if p.is_file()]
    assert files == [sealed]


def test_corrupt_segment_is_422_and_entry_stays_receiving(
    client, auth_headers, journal_paths
):
    assert _create(client, auth_headers).status_code == 201
    good = _put_segment(client, auth_headers, "j_entry1", 0, b"segment-zero")
    assert good.status_code == 200

    corrupt = _put_segment(
        client,
        auth_headers,
        "j_entry1",
        1,
        b"segment-oneX",
        sha=_sha(b"segment-one!"),  # header hash of the uncorrupted bytes
    )
    assert corrupt.status_code == 422

    detail = client.get(f"{PREFIX}/sessions/j_entry1", headers=auth_headers)
    assert detail.json()["state"] == "receiving"
    head = client.head(f"{PREFIX}/sessions/j_entry1/segments/1", headers=auth_headers)
    assert head.status_code == 404
    assert head.headers["x-stored-bytes"] == "0"
    leftovers = list(
        journal_paths.entry_video_dir("j_entry1", CAPTURED_AT).glob("*.part")
    )
    assert leftovers == []


def test_put_beyond_disk_reserve_is_507_before_writing(
    client, auth_headers, journal_paths, monkeypatch, api_db
):
    assert _create(client, auth_headers).status_code == 201
    monkeypatch.setattr(JournalPaths, "free_bytes", lambda self: 0)
    resp = _put_segment(client, auth_headers, "j_entry1", 0, b"too-big-for-disk")
    assert resp.status_code == 507
    monkeypatch.undo()
    head = client.head(f"{PREFIX}/sessions/j_entry1/segments/0", headers=auth_headers)
    assert head.status_code == 404
    assert JournalRepo(api_db).list_segments("j_entry1", user_id="auth-user") == []


def test_complete_with_missing_seq_is_400_naming_it(
    client, auth_headers, journal_paths
):
    assert _create(client, auth_headers).status_code == 201
    assert _put_segment(client, auth_headers, "j_entry1", 0, b"zero").status_code == 200
    assert _put_segment(client, auth_headers, "j_entry1", 2, b"two!").status_code == 200
    resp = _complete(client, auth_headers, "j_entry1", segment_count=3)
    assert resp.status_code == 400
    assert "1" in resp.text
    assert resp.json().get("missing_seqs") == [1]
    detail = client.get(f"{PREFIX}/sessions/j_entry1", headers=auth_headers)
    assert detail.json()["state"] == "receiving"


def test_same_seq_different_hash_is_conflict(client, auth_headers, journal_paths):
    assert _create(client, auth_headers).status_code == 201
    assert (
        _put_segment(client, auth_headers, "j_entry1", 0, b"first").status_code == 200
    )
    conflict = _put_segment(client, auth_headers, "j_entry1", 0, b"other-bytes")
    assert conflict.status_code == 409
    sealed = journal_paths.segment_path("j_entry1", CAPTURED_AT, 0, "webm")
    assert sealed.read_bytes() == b"first"


def test_put_with_content_range_resumes_in_parts(client, auth_headers, journal_paths):
    assert _create(client, auth_headers).status_code == 201
    full = b"abcdef"
    sha = _sha(full)
    first = _put_segment(
        client,
        auth_headers,
        "j_entry1",
        0,
        b"abc",
        sha=sha,
        extra={"Content-Range": "bytes 0-2/6"},
    )
    assert first.status_code == 200
    assert first.json()["stored_bytes"] == 3
    assert first.json()["duplicate"] is False

    second = _put_segment(
        client,
        auth_headers,
        "j_entry1",
        0,
        b"def",
        sha=sha,
        extra={"Content-Range": "bytes 3-5/6"},
    )
    assert second.status_code == 200
    assert second.json()["stored_bytes"] == 6
    assert second.json()["sha256"] == sha

    sealed = journal_paths.segment_path("j_entry1", CAPTURED_AT, 0, "webm")
    assert sealed.read_bytes() == full
    head = client.head(f"{PREFIX}/sessions/j_entry1/segments/0", headers=auth_headers)
    assert head.status_code == 200
    assert head.headers["x-stored-bytes"] == "6"


# -- scoping -------------------------------------------------------------------


def test_foreign_entry_id_is_404_everywhere(
    client, auth_headers, api_db, journal_paths
):
    assert _create(client, auth_headers).status_code == 201
    assert _put_segment(client, auth_headers, "j_entry1", 0, b"mine").status_code == 200
    foreign = _foreign_headers(api_db)

    assert client.get(f"{PREFIX}/sessions/j_entry1", headers=foreign).status_code == 404
    assert (
        client.get(f"{PREFIX}/sessions/j_entry1/media/0", headers=foreign).status_code
        == 404
    )
    head = client.head(f"{PREFIX}/sessions/j_entry1/segments/0", headers=foreign)
    assert head.status_code == 404
    assert head.headers["x-stored-bytes"] == "0"
    assert _put_segment(client, foreign, "j_entry1", 1, b"theirs").status_code == 404
    assert _complete(client, foreign, "j_entry1", segment_count=1).status_code == 404
    assert (
        client.delete(f"{PREFIX}/sessions/j_entry1", headers=foreign).status_code == 404
    )

    # Owner view untouched by the foreign attempts.
    listed = client.get(f"{PREFIX}/sessions", headers=foreign)
    assert listed.json()["sessions"] == []
    detail = client.get(f"{PREFIX}/sessions/j_entry1", headers=auth_headers)
    assert detail.status_code == 200
    assert detail.json()["state"] == "receiving"


def test_missing_entry_is_404(client, auth_headers):
    assert (
        client.get(f"{PREFIX}/sessions/j_nope", headers=auth_headers).status_code == 404
    )
    assert (
        client.get(
            f"{PREFIX}/sessions/j_nope/media/0", headers=auth_headers
        ).status_code
        == 404
    )
    assert _put_segment(client, auth_headers, "j_nope", 0, b"x").status_code == 404
    assert _complete(client, auth_headers, "j_nope", segment_count=1).status_code == 404
    assert (
        client.delete(f"{PREFIX}/sessions/j_nope", headers=auth_headers).status_code
        == 404
    )


# -- media / search / on-this-day / bubbles ------------------------------------


def test_media_serves_range(client, auth_headers, journal_paths):
    assert _create(client, auth_headers).status_code == 201
    blob = b"0123456789"
    assert _put_segment(client, auth_headers, "j_entry1", 0, blob).status_code == 200

    full = client.get(f"{PREFIX}/sessions/j_entry1/media/0", headers=auth_headers)
    assert full.status_code == 200
    assert full.content == blob
    assert full.headers["content-type"].startswith("video/webm")

    ranged = client.get(
        f"{PREFIX}/sessions/j_entry1/media/0",
        headers={**auth_headers, "Range": "bytes=2-5"},
    )
    assert ranged.status_code == 206
    assert ranged.content == b"2345"
    assert ranged.headers["content-range"] == "bytes 2-5/10"


def test_thumbnail_serves_jpeg_owner_only(client, auth_headers, journal_paths, api_db):
    assert _create(client, auth_headers).status_code == 201
    jpeg = b"\xff\xd8\xff\xe0fake-jpeg-thumbnail"
    thumb = journal_paths.thumb_path("j_entry1")
    thumb.parent.mkdir(parents=True, exist_ok=True)
    thumb.write_bytes(jpeg)
    # The pipeline stores the absolute server path on the entry row.
    JournalRepo(api_db).set_entry_media("j_entry1", thumb_path=str(thumb))

    resp = client.get(f"{PREFIX}/sessions/j_entry1/thumbnail", headers=auth_headers)
    assert resp.status_code == 200
    assert resp.content == jpeg
    assert resp.headers["content-type"].startswith("image/jpeg")
    assert "private" in resp.headers.get("cache-control", "")

    # A relative stored path resolves the same way.
    JournalRepo(api_db).set_entry_media("j_entry1", thumb_path="thumbs/j_entry1.jpg")
    again = client.get(f"{PREFIX}/sessions/j_entry1/thumbnail", headers=auth_headers)
    assert again.status_code == 200
    assert again.content == jpeg

    foreign = _foreign_headers(api_db)
    denied = client.get(f"{PREFIX}/sessions/j_entry1/thumbnail", headers=foreign)
    assert denied.status_code == 404
    assert jpeg not in denied.content


def test_thumbnail_missing_is_404(client, auth_headers, journal_paths, api_db):
    assert _create(client, auth_headers).status_code == 201
    resp = client.get(f"{PREFIX}/sessions/j_entry1/thumbnail", headers=auth_headers)
    assert resp.status_code == 404

    # thumb_path recorded but the file itself is gone: still 404.
    JournalRepo(api_db).set_entry_media(
        "j_entry1", thumb_path=str(journal_paths.thumb_path("j_entry1"))
    )
    gone = client.get(f"{PREFIX}/sessions/j_entry1/thumbnail", headers=auth_headers)
    assert gone.status_code == 404


def test_thumbnail_ticket_flow(client, auth_headers, journal_paths, api_db, ticket_env):
    assert _create(client, auth_headers).status_code == 201
    jpeg = b"\xff\xd8\xff\xe0fake-jpeg-thumbnail"
    thumb = journal_paths.thumb_path("j_entry1")
    thumb.parent.mkdir(parents=True, exist_ok=True)
    thumb.write_bytes(jpeg)
    JournalRepo(api_db).set_entry_media("j_entry1", thumb_path=str(thumb))
    assert _create(
        client, auth_headers, entry_id="j_entry2", session_id="sess-2"
    ).status_code == 201
    thumb2 = journal_paths.thumb_path("j_entry2")
    thumb2.write_bytes(b"\xff\xd8\xff\xe0second-jpeg")
    JournalRepo(api_db).set_entry_media("j_entry2", thumb_path=str(thumb2))

    # Minting a ticket requires device auth, like the media mint.
    assert _mint(client, {}, "j_entry1").status_code == 401
    minted = _mint(client, auth_headers, "j_entry1")
    assert minted.status_code == 200, minted.text
    token = minted.json()["token"]

    # Ticketed thumbnail needs no auth headers/cookie (phone <img>).
    ticketed = client.get(f"{PREFIX}/sessions/j_entry1/thumbnail?t={token}")
    assert ticketed.status_code == 200
    assert ticketed.content == jpeg

    # Bearer-authenticated thumbnail without a ticket keeps working.
    authed = client.get(f"{PREFIX}/sessions/j_entry1/thumbnail", headers=auth_headers)
    assert authed.status_code == 200
    assert authed.content == jpeg

    # No ticket and no auth: still 401.
    assert client.get(f"{PREFIX}/sessions/j_entry1/thumbnail").status_code == 401

    # Wrong ticket: 401.
    wrong = client.get(f"{PREFIX}/sessions/j_entry1/thumbnail?t=garbage")
    assert wrong.status_code == 401

    # Ticket minted for entry 2 does not authorize entry 1's thumbnail.
    other = _mint(client, auth_headers, "j_entry2").json()["token"]
    cross = client.get(f"{PREFIX}/sessions/j_entry1/thumbnail?t={other}")
    assert cross.status_code == 401
    own = client.get(f"{PREFIX}/sessions/j_entry2/thumbnail?t={other}")
    assert own.status_code == 200


def test_thumbnail_ticket_disabled_without_secret(
    client, auth_headers, journal_paths, monkeypatch
):
    from app.modules.library.settings import library_settings

    assert _create(client, auth_headers).status_code == 201
    thumb = journal_paths.thumb_path("j_entry1")
    thumb.parent.mkdir(parents=True, exist_ok=True)
    thumb.write_bytes(b"\xff\xd8\xff\xe0fake-jpeg-thumbnail")

    monkeypatch.delenv("POTAETO_MEDIA_TICKET_SECRET", raising=False)
    library_settings.cache_clear()
    try:
        resp = client.get(f"{PREFIX}/sessions/j_entry1/thumbnail?t=whatever")
        assert resp.status_code == 503
    finally:
        library_settings.cache_clear()


def test_thumbnail_path_escape_is_404_no_leak(
    client, auth_headers, journal_paths, api_db, tmp_path
):
    assert _create(client, auth_headers).status_code == 201
    secret = tmp_path / "secret.jpg"
    secret.write_bytes(b"SECRET-BYTES")

    JournalRepo(api_db).set_entry_media("j_entry1", thumb_path="../secret.jpg")
    resp = client.get(f"{PREFIX}/sessions/j_entry1/thumbnail", headers=auth_headers)
    assert resp.status_code == 404
    assert b"SECRET-BYTES" not in resp.content

    JournalRepo(api_db).set_entry_media("j_entry1", thumb_path=str(secret))
    absolute = client.get(f"{PREFIX}/sessions/j_entry1/thumbnail", headers=auth_headers)
    assert absolute.status_code == 404
    assert b"SECRET-BYTES" not in absolute.content


def test_search_and_on_this_day(client, auth_headers, journal_paths, api_db):
    assert _create(client, auth_headers).status_code == 201
    _put_all(client, auth_headers, "j_entry1", [b"a", b"b", b"c"])
    assert _complete(client, auth_headers, "j_entry1").status_code == 200
    JournalRepo(api_db).mark_transcript(
        "j_entry1", "harbour walk at dawn", [], "whisper-fixture"
    )

    hits = client.get(f"{PREFIX}/search", params={"q": "harbour"}, headers=auth_headers)
    assert hits.status_code == 200
    assert [row["id"] for row in hits.json()["sessions"]] == ["j_entry1"]

    year = datetime.now(UTC).year
    past = _create(
        client,
        auth_headers,
        entry_id="j_past",
        session_id="sess-past",
        captured_at=f"{year - 1}-03-04T08:00:00+00:00",
    )
    assert past.status_code == 201
    hits = client.get(
        f"{PREFIX}/on-this-day", params={"today_md": "03-04"}, headers=auth_headers
    )
    assert hits.status_code == 200
    assert [row["id"] for row in hits.json()["sessions"]] == ["j_past"]


def test_live_bubbles_round_trip_and_foreign_404(
    client, auth_headers, journal_paths, api_db
):
    assert _create(client, auth_headers).status_code == 201
    resp = client.post(
        f"{PREFIX}/sessions/j_entry1/live-bubbles",
        json={
            "bubbles": [
                {
                    "category": "why",
                    "text": "Why that day stuck with you?",
                    "engaged": True,
                    "pinned": False,
                    "shown_at": "2025-06-15T21:32:00+00:00",
                }
            ]
        },
        headers=auth_headers,
    )
    assert resp.status_code == 200
    saved = JournalRepo(api_db).list_bubbles("auth-user", "j_entry1")
    assert len(saved) == 1
    assert saved[0]["text"] == "Why that day stuck with you?"
    assert saved[0]["engaged"] == 1

    foreign = _foreign_headers(api_db)
    denied = client.post(
        f"{PREFIX}/sessions/j_entry1/live-bubbles",
        json={
            "bubbles": [
                {
                    "category": "why",
                    "text": "x",
                    "engaged": False,
                    "pinned": False,
                    "shown_at": None,
                }
            ]
        },
        headers=foreign,
    )
    assert denied.status_code == 404


# -- delete ---------------------------------------------------------------------


def test_delete_purges_files_and_tombstones_repeat_is_200(
    client, auth_headers, journal_paths, api_db
):
    assert _create(client, auth_headers).status_code == 201
    _put_all(client, auth_headers, "j_entry1", [b"a", b"b"])
    assert (
        _complete(client, auth_headers, "j_entry1", segment_count=2).status_code == 200
    )
    entry_dir = journal_paths.entry_video_dir("j_entry1", CAPTURED_AT)
    assert entry_dir.is_dir()
    assert list(entry_dir.iterdir())

    deleted = client.delete(f"{PREFIX}/sessions/j_entry1", headers=auth_headers)
    assert deleted.status_code == 200
    assert not entry_dir.exists()

    repo = JournalRepo(api_db)
    assert repo.list_segments("j_entry1") == []
    tombstones = repo.pending_tombstones(user_id="auth-user")
    assert sorted(row["kind"] for row in tombstones) == ["backup", "youtube"]

    assert (
        client.get(f"{PREFIX}/sessions/j_entry1", headers=auth_headers).status_code
        == 404
    )
    listed = client.get(f"{PREFIX}/sessions", headers=auth_headers)
    assert listed.json()["sessions"] == []

    repeat = client.delete(f"{PREFIX}/sessions/j_entry1", headers=auth_headers)
    assert repeat.status_code == 200
    assert len(repo.pending_tombstones(user_id="auth-user")) == 2


def test_detail_segments_and_crisis_resources(client, auth_headers, journal_paths, api_db):
    from app.modules.journal.crisis_resources import RESOURCES_TEXT

    repo = JournalRepo(api_db)
    entry = repo.create_entry(
        "auth-user",
        {
            "id": "j_segdetail",
            "device_id": "dev-1",
            "session_id": "sess-segdetail",
            "captured_at": CAPTURED_AT,
            "modality": "video",
        },
    )
    for seq in range(3):
        repo.record_segment(
            "auth-user", entry["id"], seq, f"dev-1:sess-segdetail:{seq}",
            f"sha-segdetail-{seq}", 10, "webm",
        )
    repo.complete_entry("auth-user", entry["id"], 75.0, 3)

    detail = client.get(f"{PREFIX}/sessions/j_segdetail", headers=auth_headers)
    assert detail.status_code == 200
    assert detail.json()["segments"] == [
        {"seq": 0, "duration_sec": 30},
        {"seq": 1, "duration_sec": 30},
        {"seq": 2, "duration_sec": 15},
    ]
    assert "crisis_resources" not in detail.json()

    listed = client.get(f"{PREFIX}/sessions", headers=auth_headers)
    assert listed.status_code == 200
    rows = [r for r in listed.json()["sessions"] if r["id"] == "j_segdetail"]
    assert rows and "segments" not in rows[0]

    repo.mark_summary(entry["id"], {"facts": ["walked"]}, None, True)
    crisis_detail = client.get(f"{PREFIX}/sessions/j_segdetail", headers=auth_headers)
    assert crisis_detail.json()["crisis_flag"] == 1
    assert crisis_detail.json()["crisis_resources"] == RESOURCES_TEXT


def test_detail_segments_audio_only_last_clamped(client, auth_headers, api_db):
    repo = JournalRepo(api_db)
    entry = repo.create_entry(
        "auth-user",
        {
            "id": "j_audioseg",
            "device_id": "dev-1",
            "session_id": "sess-audioseg",
            "captured_at": CAPTURED_AT,
            "modality": "audio_only",
        },
    )
    repo.record_segment("auth-user", entry["id"], 0, "dev-1:sess-audioseg:0", "sha-a0", 10, "m4a")
    repo.record_segment("auth-user", entry["id"], 1, "dev-1:sess-audioseg:1", "sha-a1", 10, "m4a")
    # Duration shorter than the sealed prefix: last segment clamps to 0.
    repo.complete_entry("auth-user", entry["id"], 20.0, 2)

    detail = client.get(f"{PREFIX}/sessions/j_audioseg", headers=auth_headers)
    assert detail.json()["segments"] == [
        {"seq": 0, "duration_sec": 30},
        {"seq": 1, "duration_sec": 0},
    ]


# -- signed media tickets (cross-origin playback) --------------------------------


@pytest.fixture()
def ticket_env(monkeypatch):
    from app.modules.library.settings import library_settings

    monkeypatch.setenv("POTAETO_MEDIA_TICKET_SECRET", "test-secret-fixture")
    library_settings.cache_clear()
    yield
    library_settings.cache_clear()


def _mint(client, headers, entry_id, seq=None):
    suffix = "/ticket" if seq is None else f"/{seq}/ticket"
    return client.post(
        f"{PREFIX}/sessions/{entry_id}/media{suffix}", headers=headers
    )


def test_media_ticket_flow(client, auth_headers, journal_paths, ticket_env):
    assert _create(client, auth_headers).status_code == 201
    blob0 = b"ticket-segment-zero"
    blob1 = b"ticket-segment-one!"
    assert _put_segment(client, auth_headers, "j_entry1", 0, blob0).status_code == 200
    assert _put_segment(client, auth_headers, "j_entry1", 1, blob1).status_code == 200

    # Mint requires device auth.
    unauthenticated = _mint(client, {}, "j_entry1")
    assert unauthenticated.status_code == 401

    # Entry-level mint (library shape: POST .../ticket, token + ticketed URL).
    minted = _mint(client, auth_headers, "j_entry1")
    assert minted.status_code == 200, minted.text
    ticket = minted.json()
    assert ticket["entry_id"] == "j_entry1"
    assert ticket["token"]
    assert ticket["url"].startswith("/v1/journal/sessions/j_entry1/media/")
    assert f"?t={ticket['token']}" in ticket["url"]
    assert ticket["expires_at"] > 0

    # Ticketed GET needs no auth headers/cookie (Tauri WebView playback).
    ticketed = client.get(ticket["url"])
    assert ticketed.status_code == 200
    assert ticketed.content == blob0

    # Entry-bound ticket covers other seqs of the same entry.
    seg1 = client.get(
        f"{PREFIX}/sessions/j_entry1/media/1?t={ticket['token']}"
    )
    assert seg1.status_code == 200
    assert seg1.content == blob1

    # Seq-scoped mint route returns a ticketed URL for that segment.
    seq_minted = _mint(client, auth_headers, "j_entry1", seq=1)
    assert seq_minted.status_code == 200, seq_minted.text
    seq_ticketed = client.get(seq_minted.json()["url"])
    assert seq_ticketed.status_code == 200
    assert seq_ticketed.content == blob1

    # Bearer-authenticated playback without a ticket keeps working.
    authed = client.get(
        f"{PREFIX}/sessions/j_entry1/media/0", headers=auth_headers
    )
    assert authed.status_code == 200
    assert authed.content == blob0


def test_media_ticket_wrong_expired_and_cross_entry(
    client, auth_headers, journal_paths, ticket_env
):
    import base64
    import hashlib
    import hmac
    import json as _json

    assert _create(client, auth_headers).status_code == 201
    assert _put_segment(client, auth_headers, "j_entry1", 0, b"alpha").status_code == 200
    assert _create(
        client, auth_headers, entry_id="j_entry2", session_id="sess-2"
    ).status_code == 201
    assert _put_segment(
        client, auth_headers, "j_entry2", 0, b"bravo", segment_id="dev-1:sess-2:0"
    ).status_code == 200

    minted = _mint(client, auth_headers, "j_entry1")
    assert minted.status_code == 200, minted.text
    token = minted.json()["token"]

    # Wrong/garbage ticket.
    wrong = client.get(f"{PREFIX}/sessions/j_entry1/media/0?t=garbage")
    assert wrong.status_code == 401

    # Expired ticket (correctly signed, past expiry).
    payload = {"a": "j_entry1", "k": "journal", "u": "auth-user", "d": "x", "e": 1}
    body = base64.urlsafe_b64encode(
        _json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
    ).rstrip(b"=").decode()
    sig = hmac.new(
        b"test-secret-fixture", body.encode(), hashlib.sha256
    ).hexdigest()
    expired = client.get(f"{PREFIX}/sessions/j_entry1/media/0?t=v1.{body}.{sig}")
    assert expired.status_code == 401

    # Ticket minted for entry A does not authorize entry B.
    cross = client.get(f"{PREFIX}/sessions/j_entry2/media/0?t={token}")
    assert cross.status_code == 401


def test_media_ticket_mint_foreign_entry_404(
    client, auth_headers, journal_paths, ticket_env, api_db
):
    assert _create(client, auth_headers).status_code == 201
    foreign = _foreign_headers(api_db)
    assert _mint(client, foreign, "j_entry1").status_code == 404


def test_media_ticket_disabled_without_secret(
    client, auth_headers, journal_paths, monkeypatch
):
    from app.modules.library.settings import library_settings

    monkeypatch.delenv("POTAETO_MEDIA_TICKET_SECRET", raising=False)
    library_settings.cache_clear()
    try:
        assert _create(client, auth_headers).status_code == 201
        minted = _mint(client, auth_headers, "j_entry1")
        assert minted.status_code == 503
    finally:
        library_settings.cache_clear()


# -- settings + ICS --------------------------------------------------------------


def test_settings_get_put_and_defaults(client, auth_headers):
    initial = client.get(f"{PREFIX}/settings", headers=auth_headers)
    assert initial.status_code == 200
    assert initial.json()["reminder_time"] == "21:30"
    assert initial.json()["timezone"]

    updated = client.put(
        f"{PREFIX}/settings",
        json={"reminder_time": "22:15", "timezone": "America/New_York"},
        headers=auth_headers,
    )
    assert updated.status_code == 200
    assert updated.json() == {"reminder_time": "22:15", "timezone": "America/New_York"}

    fetched = client.get(f"{PREFIX}/settings", headers=auth_headers)
    assert fetched.json() == {"reminder_time": "22:15", "timezone": "America/New_York"}

    assert (
        client.put(
            f"{PREFIX}/settings",
            json={"timezone": "Nowhere/Special"},
            headers=auth_headers,
        ).status_code
        == 400
    )
    assert (
        client.put(
            f"{PREFIX}/settings", json={"reminder_time": "25:99"}, headers=auth_headers
        ).status_code
        == 400
    )


def test_ics_token_wrong_401_right_200_with_rrule(client, auth_headers, api_db):
    assert (
        client.put(
            f"{PREFIX}/settings",
            json={"reminder_time": "21:30", "timezone": "America/New_York"},
            headers=auth_headers,
        ).status_code
        == 200
    )

    rotated = client.post(
        f"{PREFIX}/settings/reminder-token/rotate", headers=auth_headers
    )
    assert rotated.status_code == 200
    token = rotated.json()["token"]
    assert token

    # Only the SHA-256 hash is stored.
    stored = JournalRepo(api_db).get_settings("auth-user", "ics_token_hash")
    assert stored == _sha(token.encode())
    assert stored != token

    wrong = client.get(f"{PREFIX}/reminder.ics", params={"token": "wrong-token"})
    assert wrong.status_code in (401, 403)

    right = client.get(f"{PREFIX}/reminder.ics", params={"token": token})
    assert right.status_code == 200
    assert "RRULE:FREQ=DAILY" in right.text
    assert "VALARM" in right.text
    assert "DTSTART;TZID=America/New_York:" in right.text
    assert "21:30" not in right.text or "T213000" in right.text

    # Rotating again invalidates the old token.
    again = client.post(
        f"{PREFIX}/settings/reminder-token/rotate", headers=auth_headers
    )
    new_token = again.json()["token"]
    assert client.get(
        f"{PREFIX}/reminder.ics", params={"token": token}
    ).status_code in (401, 403)
    assert (
        client.get(f"{PREFIX}/reminder.ics", params={"token": new_token}).status_code
        == 200
    )
