"""Repository contract for the self-journal server foundation.

Coordinates and timestamps here are synthetic fixtures only.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from app.modules.journal.repo import JournalRepo
from app.db.repositories.users import UserRepo
from app.modules.journal.settings import JournalSettings
from app.modules.journal.storage import JournalPaths


@pytest.fixture()
def repo(db):
    UserRepo(db).create("Alex", user_id="u1")
    UserRepo(db).create("Blair", user_id="u2")
    return JournalRepo(db)


def entry_data(**overrides):
    data = {
        "device_id": "dev-1",
        "session_id": "sess-1",
        "captured_at": "2025-06-15T21:30:00+00:00",
        "tz_offset_min": 330,
        "modality": "video",
        "prompt_text": "What happened today?",
        "energy_1_10": 6,
        "mood_1_5": 3,
    }
    data.update(overrides)
    return data


def verified_entry(repo, user_id="u1", *, session_id="sess-1", captured_at=None, seqs=(0, 1)):
    entry = repo.create_entry(
        user_id,
        entry_data(
            session_id=session_id,
            captured_at=captured_at or "2025-06-15T21:30:00+00:00",
        ),
    )
    for seq in seqs:
        repo.record_segment(
            user_id,
            entry["id"],
            seq,
            f"dev-1:{session_id}:{seq}",
            f"sha-{session_id}-{seq}",
            100 + seq,
            "webm",
        )
    return repo.complete_entry(user_id, entry["id"], 60.0, len(seqs))


# -- settings constants ------------------------------------------------------


def test_journal_settings_constants():
    assert JournalSettings.SEGMENT_SECONDS == 30
    assert JournalSettings.DISK_RESERVE_BYTES == 500 * 1024 * 1024
    assert JournalSettings.OFFLOAD_TRIGGER_BYTES == 180 * 1024**3
    assert JournalSettings.OFFLOAD_TRIGGER_FS_FRACTION == 0.70
    assert JournalSettings.OFFLOAD_TARGET_FS_FRACTION == 0.65
    assert JournalSettings.OFFLOAD_KEEP_MONTHS == 12
    assert JournalSettings.ENTRY_STATES == ("receiving", "server_verified", "deleted")
    assert JournalSettings.TRANSCRIPT_STATUSES == ("pending", "done", "failed")
    assert JournalSettings.SUMMARY_STATUSES == ("pending", "done", "failed")


def test_config_journal_defaults(monkeypatch):
    from app.config import Settings, get_settings

    plain = Settings()
    assert plain.journal_dir_name == "journal"
    assert plain.journal_public_url == ""
    assert plain.journal_yt_client_id == ""
    assert plain.journal_yt_client_secret == ""
    assert plain.journal_yt_refresh_token == ""
    assert plain.journal_backup_bucket == ""
    assert plain.journal_backup_endpoint_url == ""
    assert plain.journal_backup_region == ""
    assert plain.journal_backup_access_key_id == ""
    assert plain.journal_backup_secret_access_key == ""
    assert plain.journal_backup_key_file == ""

    monkeypatch.setenv("POTAETO_JOURNAL_PUBLIC_URL", "https://example.com")
    monkeypatch.setenv("POTAETO_JOURNAL_YT_CLIENT_ID", "client-fixture")
    monkeypatch.setenv("POTAETO_JOURNAL_BACKUP_BUCKET", "bucket-fixture")
    get_settings.cache_clear()
    try:
        loaded = get_settings()
        assert loaded.journal_public_url == "https://example.com"
        assert loaded.journal_yt_client_id == "client-fixture"
        assert loaded.journal_backup_bucket == "bucket-fixture"
    finally:
        get_settings.cache_clear()


# -- paths -------------------------------------------------------------------


def test_journal_paths_layout_and_escape_rejection(tmp_path):
    paths = JournalPaths(tmp_path / "journal")
    entry_dir = paths.entry_video_dir("j_1", "2025-06-15T21:30:00+00:00")
    assert entry_dir == paths.root / "videos" / "2025" / "06" / "j_1"
    seg = paths.segment_path("j_1", "2025-06-15T21:30:00+00:00", 2, "webm")
    assert seg == entry_dir / "seg-002.webm"
    part = paths.part_path("j_1", "2025-06-15T21:30:00+00:00", 2, "webm")
    assert part == entry_dir / "seg-002.webm.part"
    assert paths.audio_path("j_1") == paths.root / "audio" / "j_1.opus"
    assert paths.thumb_path("j_1") == paths.root / "thumbs" / "j_1.jpg"
    assert paths.free_bytes() > 0
    with pytest.raises(ValueError):
        paths.managed_path("../escape")
    with pytest.raises(ValueError):
        paths.managed_path("/etc/passwd")
    with pytest.raises(ValueError):
        paths.entry_video_dir("../escape", "2025-06-15T21:30:00+00:00")
    paths.ensure()
    assert (paths.root / "videos").is_dir()


# -- migration safety --------------------------------------------------------


def test_migration_0031_rollback_reapply_is_safe(tmp_path):
    from app.db.connection import connect_db, run_migrations

    conn = connect_db(tmp_path / "scratch.db")
    try:
        run_migrations(conn)
        run_migrations(conn)  # second run is a no-op
        conn.execute("DELETE FROM schema_version WHERE version = 31")
        conn.commit()
        run_migrations(conn)  # rollback-reapply must not fail
        names = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE name LIKE 'journal_%'"
            )
        }
        assert {
            "journal_entries",
            "journal_segments",
            "journal_fts",
            "journal_live_bubbles",
            "journal_tombstones",
            "journal_settings",
        } <= names
    finally:
        conn.close()


# -- create / get / list -----------------------------------------------------


def test_create_entry_is_idempotent_on_user_device_session(repo):
    first = repo.create_entry("u1", entry_data())
    second = repo.create_entry("u1", entry_data(energy_1_10=9))
    assert second["id"] == first["id"]
    assert second["energy_1_10"] == 6  # replay returns the stored row unchanged
    assert second["state"] == "receiving"
    assert second["transcript_status"] == "pending"
    assert second["summary_status"] == "pending"
    assert second["received_at"]

    other_user = repo.create_entry("u2", entry_data())
    assert other_user["id"] != first["id"]


def test_get_entry_scoping(repo):
    entry = repo.create_entry("u1", entry_data())
    assert repo.get_entry("u1", entry["id"])["id"] == entry["id"]
    assert repo.get_entry(entry["id"])["id"] == entry["id"]
    assert repo.get_entry("u2", entry["id"]) is None
    assert repo.get_entry("u1", "j_missing") is None


def test_list_entries_pagination_before_id(repo):
    ids = []
    for index in range(3):
        entry = repo.create_entry(
            "u1",
            entry_data(
                session_id=f"sess-{index}",
                captured_at=f"2025-06-1{index}T21:30:00+00:00",
            ),
        )
        ids.append(entry["id"])
    page = repo.list_entries("u1", limit=2)
    assert [row["id"] for row in page] == [ids[2], ids[1]]
    rest = repo.list_entries("u1", before_id=ids[1], limit=2)
    assert [row["id"] for row in rest] == [ids[0]]
    assert repo.list_entries("u2") == []


# -- segments / complete -----------------------------------------------------


def test_record_segment_duplicate_sha_is_ack_without_second_row(repo):
    entry = repo.create_entry("u1", entry_data())
    first = repo.record_segment(
        "u1", entry["id"], 0, "dev-1:sess-1:0", "sha-a", 100, "webm"
    )
    assert first == {"duplicate": False, "stored_bytes": 100}
    dupe = repo.record_segment(
        "u1", entry["id"], 1, "dev-1:sess-1:1", "sha-a", 100, "webm"
    )
    assert dupe == {"duplicate": True, "stored_bytes": 100}
    again = repo.record_segment(
        "u1", entry["id"], 0, "dev-1:sess-1:0", "sha-a", 100, "webm"
    )
    assert again == {"duplicate": True, "stored_bytes": 100}
    rows = repo.list_segments(entry["id"])
    assert len(rows) == 1 and rows[0]["seq"] == 0

    second = repo.record_segment(
        "u1", entry["id"], 1, "dev-1:sess-1:1", "sha-b", 250, "webm"
    )
    assert second == {"duplicate": False, "stored_bytes": 350}


def test_record_segment_foreign_entry_raises(repo):
    entry = repo.create_entry("u1", entry_data())
    with pytest.raises(LookupError):
        repo.record_segment("u2", entry["id"], 0, "dev-1:sess-1:0", "sha-a", 1, "webm")


def test_complete_entry_missing_seq_raises_and_names_it(repo):
    entry = repo.create_entry("u1", entry_data())
    repo.record_segment("u1", entry["id"], 0, "dev-1:sess-1:0", "sha-a", 100, "webm")
    repo.record_segment("u1", entry["id"], 2, "dev-1:sess-1:2", "sha-c", 100, "webm")
    with pytest.raises(ValueError, match=r"missing.*1"):
        repo.complete_entry("u1", entry["id"], 90.0, 3)
    # entry stays receiving until the gap is filled
    assert repo.get_entry("u1", entry["id"])["state"] == "receiving"


def test_complete_entry_success_marks_server_verified(repo):
    entry = verified_entry(repo)
    assert entry["state"] == "server_verified"
    assert entry["duration_sec"] == 60.0
    assert entry["segment_count"] == 2


# -- transcript / summary / FTS ----------------------------------------------


def test_mark_transcript_and_summary_fts_round_trip(repo):
    entry = verified_entry(repo)
    words = [
        {"start": 0.0, "end": 0.4, "text": "harbour"},
        {"start": 0.5, "end": 0.9, "text": "walk"},
    ]
    updated = repo.mark_transcript(entry["id"], "harbour walk at dawn", words, "whisper-fixture")
    assert updated["transcript_status"] == "done"
    assert updated["transcript_text"] == "harbour walk at dawn"
    assert updated["transcript_model"] == "whisper-fixture"

    hits = repo.search("u1", "harbour")
    assert [row["id"] for row in hits] == [entry["id"]]
    assert repo.search("u2", "harbour") == []

    summarized = repo.mark_summary(
        entry["id"],
        {"facts": ["saw a lighthouse"], "people": [], "open_loops": []},
        "mem-fixture-1",
        False,
    )
    assert summarized["summary_status"] == "done"
    assert summarized["summary_memory_ref"] == "mem-fixture-1"
    assert summarized["crisis_flag"] == 0
    # summary word now searchable, transcript still searchable (same FTS row)
    assert [row["id"] for row in repo.search("u1", "lighthouse")] == [entry["id"]]
    assert [row["id"] for row in repo.search("u1", "harbour")] == [entry["id"]]


def test_set_entry_media_preserves_unspecified_side(repo):
    entry = verified_entry(repo)
    repo.set_entry_media(entry["id"], "audio/j_x.opus", None)
    after_audio = repo.get_entry(entry["id"])
    assert after_audio["audio_path"] == "audio/j_x.opus"
    repo.set_entry_media(entry["id"], None, "thumbs/j_x.jpg")
    after_thumb = repo.get_entry(entry["id"])
    assert after_thumb["audio_path"] == "audio/j_x.opus"
    assert after_thumb["thumb_path"] == "thumbs/j_x.jpg"


# -- settings / bubbles / on-this-day ----------------------------------------


def test_settings_kv_round_trip(repo):
    repo.set_settings("u1", {"reminder_time": "21:30", "timezone": "America/New_York"})
    repo.set_settings("u1", "ics_token_hash", "hash-fixture")
    settings = repo.get_settings("u1")
    assert settings["reminder_time"] == "21:30"
    assert settings["timezone"] == "America/New_York"
    assert settings["ics_token_hash"] == "hash-fixture"
    assert repo.get_settings("u1", "reminder_time") == "21:30"
    assert repo.get_settings("u2") == {}


def test_append_bubbles_round_trip(repo):
    entry = repo.create_entry("u1", entry_data())
    saved = repo.append_bubbles(
        "u1",
        entry["id"],
        [
            {
                "category": "why",
                "text": "Why that day stuck with you?",
                "engaged": True,
                "pinned": False,
                "shown_at": "2025-06-15T21:32:00+00:00",
            }
        ],
    )
    assert len(saved) == 1
    listed = repo.list_bubbles("u1", entry["id"])
    assert listed[0]["text"] == "Why that day stuck with you?"
    assert listed[0]["engaged"] == 1
    assert repo.list_bubbles("u2", entry["id"]) == []


def test_on_this_day_matches_past_years_only(repo):
    year = datetime.now(UTC).year
    repo.create_entry(
        "u1",
        entry_data(session_id="past", captured_at=f"{year - 1}-06-15T08:00:00+00:00"),
    )
    repo.create_entry(
        "u1",
        entry_data(session_id="this-year", captured_at=f"{year}-06-15T08:00:00+00:00"),
    )
    repo.create_entry(
        "u1",
        entry_data(session_id="other-day", captured_at=f"{year - 2}-06-16T08:00:00+00:00"),
    )
    hits = repo.on_this_day("u1", "06-15")
    assert [row["session_id"] for row in hits] == ["past"]


# -- offload / backup candidates (Ruling 1) ----------------------------------


def test_offload_and_backup_candidates_and_markers(repo):
    older = verified_entry(repo, session_id="old", captured_at="2025-06-10T21:30:00+00:00")
    newer = verified_entry(repo, session_id="new", captured_at="2025-06-15T21:30:00+00:00")
    repo.create_entry("u1", entry_data(session_id="receiving"))

    offload = repo.offload_candidates()
    assert [row["id"] for row in offload] == [older["id"], newer["id"]]
    # Backup candidacy additionally requires a completed transcript:
    # a bundle built from a pending entry would silently omit words.
    assert repo.backup_candidates() == []
    for entry in (older, newer):
        repo.mark_transcript(entry["id"], "harbour walk", [], "whisper-fixture")
    backup = repo.backup_candidates()
    assert [row["id"] for row in backup] == [older["id"], newer["id"]]

    marked = repo.mark_offloaded(older["id"], "video-fixture-1")
    assert marked["youtube_video_id"] == "video-fixture-1"
    assert marked["offloaded_at"]
    assert [row["id"] for row in repo.offload_candidates()] == [newer["id"]]
    # backup candidacy is independent of offload state
    assert [row["id"] for row in repo.backup_candidates()] == [older["id"], newer["id"]]

    verified = repo.mark_backup_verified(older["id"])
    assert verified["backup_verified_at"]
    assert [row["id"] for row in repo.backup_candidates()] == [newer["id"]]


def test_set_youtube_video_id_sets_id_without_offloaded_at(repo):
    entry = verified_entry(repo)
    updated = repo.set_youtube_video_id(entry["id"], "video-fixture-1")
    assert updated["youtube_video_id"] == "video-fixture-1"
    assert updated["offloaded_at"] is None
    # Still an offload candidate: persisted-but-unverified uploads are
    # picked up by the next drain's verify-only path, not re-uploaded.
    assert [row["id"] for row in repo.offload_candidates()] == [entry["id"]]

    marked = repo.mark_offloaded(entry["id"], "video-fixture-1")
    assert marked["offloaded_at"]
    assert repo.offload_candidates() == []


def test_set_youtube_video_id_strict_signature(repo):
    entry = verified_entry(repo)
    with pytest.raises(TypeError):
        repo.set_youtube_video_id(entry["id"])  # video_id required
    with pytest.raises(ValueError):
        repo.set_youtube_video_id(entry["id"], "")
    with pytest.raises(LookupError):
        repo.set_youtube_video_id("j_missing", "video-fixture-1")
    with pytest.raises(TypeError):
        repo.set_youtube_video_id(entry["id"], "v", bogus_kwarg=1)


def test_offloaded_candidates_returns_only_offloaded_oldest_first(repo):
    older = verified_entry(repo, session_id="old", captured_at="2025-06-10T21:30:00+00:00")
    foreign = verified_entry(
        repo, user_id="u2", session_id="foreign", captured_at="2025-06-12T21:30:00+00:00"
    )
    newer = verified_entry(repo, session_id="new", captured_at="2025-06-15T21:30:00+00:00")
    # Verified-but-not-offloaded and merely-receiving entries stay excluded.
    pending = verified_entry(
        repo, session_id="pending", captured_at="2025-06-11T21:30:00+00:00"
    )
    repo.create_entry("u1", entry_data(session_id="receiving"))

    repo.mark_offloaded(older["id"], "video-old")
    repo.mark_offloaded(foreign["id"], "video-foreign")
    repo.mark_offloaded(newer["id"], "video-new")

    all_offloaded = repo.offloaded_candidates()
    assert [row["id"] for row in all_offloaded] == [
        older["id"],
        foreign["id"],
        newer["id"],
    ]
    assert all(row["offloaded_at"] for row in all_offloaded)
    assert pending["id"] not in {row["id"] for row in all_offloaded}

    assert [row["id"] for row in repo.offloaded_candidates(user_id="u1")] == [
        older["id"],
        newer["id"],
    ]
    assert [row["id"] for row in repo.offloaded_candidates(user_id="u2")] == [
        foreign["id"]
    ]
    with pytest.raises(TypeError):
        repo.offloaded_candidates("u1")  # keyword-only, no positional sniffing


# -- delete / tombstones -----------------------------------------------------


def test_delete_entry_leaves_tombstone_per_kind_and_purges(repo):
    entry = verified_entry(repo)
    repo.mark_transcript(
        entry["id"],
        "harbour walk",
        [{"start": 0.0, "end": 0.4, "text": "harbour"}],
        "model-fixture",
    )
    repo.mark_summary(
        entry["id"], {"facts": ["saw a lighthouse"]}, "mem-fixture-1", False
    )
    repo.set_entry_media(entry["id"], "audio/j_x.opus", "thumbs/j_x.jpg")
    repo.mark_offloaded(entry["id"], "video-fixture-9")

    deleted = repo.delete_entry("u1", entry["id"])
    assert deleted["state"] == "deleted"
    assert deleted["deleted_at"]
    # Content columns are scrubbed; the tombstone drain's facts survive.
    assert deleted["transcript_text"] == ""
    assert deleted["transcript_words_json"] == "[]"
    assert deleted["transcript_model"] == ""
    assert deleted["summary_json"] == "{}"
    assert deleted["summary_memory_ref"] is None
    assert deleted["audio_path"] is None
    assert deleted["thumb_path"] is None
    assert deleted["youtube_video_id"] == "video-fixture-9"
    assert repo.list_segments(entry["id"]) == []
    assert repo.search("u1", "harbour") == []
    assert repo.search("u1", "lighthouse") == []

    pending = repo.pending_tombstones(user_id="u1")
    assert sorted(row["kind"] for row in pending) == ["backup", "youtube"]
    yt = next(row for row in pending if row["kind"] == "youtube")
    assert yt["youtube_video_id"] == "video-fixture-9"

    #.repeat delete is a no-op success and does not duplicate tombstones
    repo.delete_entry("u1", entry["id"])
    assert len(repo.pending_tombstones(user_id="u1")) == 2

    done = repo.mark_tombstone_done(yt["id"])
    assert done["state"] == "done"
    assert [row["kind"] for row in repo.pending_tombstones(user_id="u1")] == ["backup"]


def test_delete_entry_retracts_journal_memories(repo, db):
    from app.modules.memory.service import MemoryService

    entry = verified_entry(repo)
    repo.mark_transcript(
        entry["id"],
        "harbour walk at dawn",
        [{"start": 0.0, "end": 0.4, "text": "harbour"}],
        "model-fixture",
    )
    svc = MemoryService(db)
    primary = svc.add(
        "u1", None, "journal", "Fixed the umbrella by the river",
        "journal", f"journal:{entry['id']}", 0.6, "global", "normal", False,
    )
    extra = svc.add(
        "u1", None, "journal", "Second journal note about the river",
        "journal", f"journal:{entry['id']}", 0.6, "global", "normal", False,
    )
    unrelated = svc.add(
        "u1", None, "fact", "Keeps the garden gate painted",
        "user", "someone-else", 0.9, "global", "normal", True,
    )
    repo.mark_summary(entry["id"], {"facts": ["saw a lighthouse"]}, primary.id, False)
    repo.mark_offloaded(entry["id"], "video-keep-me")

    deleted = repo.delete_entry("u1", entry["id"])

    assert deleted["transcript_text"] == ""
    assert deleted["summary_json"] == "{}"
    assert deleted["youtube_video_id"] == "video-keep-me"
    for mem in (primary, extra):
        recalled = svc.recall(mem.id)
        assert recalled.status == "retracted"
        assert recalled.status_before_retract == "active"
        assert recalled.valid_to_before_retract is None
        assert recalled.retracted_at is not None
        assert recalled.valid_to is not None
    assert svc.recall(unrelated.id).status == "active"
    assert primary.id not in [m.id for m in svc.search("u1", "umbrella")]

    # Repeat delete is a no-op for retraction timestamps (service semantics).
    first_retracted_at = svc.recall(primary.id).retracted_at
    repo.delete_entry("u1", entry["id"])
    assert svc.recall(primary.id).retracted_at == first_retracted_at
    assert svc.recall(primary.id).status_before_retract == "active"


def test_repeat_delete_retracts_leaked_journal_memory(repo, db):
    """Ruling 10: a memory leaked by a delete-vs-pipeline race after the
    first delete must still be retracted by a repeat delete."""
    from app.modules.memory.service import MemoryService

    entry = verified_entry(repo)
    repo.mark_transcript(
        entry["id"],
        "harbour walk at dawn",
        [{"start": 0.0, "end": 0.4, "text": "harbour"}],
        "model-fixture",
    )
    svc = MemoryService(db)
    first = svc.add(
        "u1", None, "journal", "Fixed the umbrella by the river",
        "journal", f"journal:{entry['id']}", 0.6, "global", "normal", False,
    )
    repo.mark_summary(entry["id"], {"facts": ["saw a lighthouse"]}, first.id, False)
    repo.delete_entry("u1", entry["id"])
    assert svc.recall(first.id).status == "retracted"
    first_retracted_at = svc.recall(first.id).retracted_at

    # Simulate the race leak: a fresh active node for the deleted entry,
    # with the scrubbed pointer somehow restored.
    leaked = svc.add(
        "u1", None, "journal", "Leaked post-delete umbrella memory",
        "journal", f"journal:{entry['id']}", 0.6, "global", "normal", False,
    )
    db.execute(
        "UPDATE journal_entries SET summary_memory_ref = ? WHERE id = ?",
        (leaked.id, entry["id"]),
    )
    db.commit()

    repo.delete_entry("u1", entry["id"])

    leaked_now = svc.recall(leaked.id)
    assert leaked_now.status == "retracted"
    assert leaked_now.status_before_retract == "active"
    assert leaked_now.retracted_at is not None
    # Idempotent for the originally retracted node.
    assert svc.recall(first.id).status == "retracted"
    assert svc.recall(first.id).retracted_at == first_retracted_at


def test_enqueue_tombstone_validates_kind(repo):
    entry = repo.create_entry("u1", entry_data())
    row = repo.enqueue_tombstone("u1", entry["id"], "youtube")
    again = repo.enqueue_tombstone("u1", entry["id"], "youtube")
    assert again["id"] == row["id"]
    with pytest.raises(ValueError):
        repo.enqueue_tombstone("u1", entry["id"], "pigeon")


def test_delete_foreign_entry_is_noop(repo):
    entry = repo.create_entry("u1", entry_data())
    assert repo.delete_entry("u2", entry["id"]) is None
    assert repo.get_entry("u1", entry["id"])["state"] == "receiving"
    assert repo.pending_tombstones(user_id="u1") == []


# -- strict signatures (fix round 1) -----------------------------------------
# Misbound/misspelled arguments must fail loudly instead of being silently
# reinterpreted: no alias kwargs, no positional sniffing, no defaults that
# would let a missing argument mark work done.


def test_mark_transcript_misspelled_kwarg_raises_type_error(repo):
    entry = verified_entry(repo)
    with pytest.raises(TypeError):
        repo.mark_transcript(
            entry["id"], text="harbour", words=[], model_id="m", modle_id="m"
        )
    with pytest.raises(TypeError):
        repo.mark_transcript(entry["id"])  # transcript/model are required
    stored = repo.get_entry(entry["id"])
    assert stored["transcript_status"] == "pending"


def test_mark_summary_misspelled_kwarg_raises_type_error(repo):
    entry = verified_entry(repo)
    with pytest.raises(TypeError):
        repo.mark_summary(entry["id"], {"facts": []}, None, crisis_flg=True)
    with pytest.raises(TypeError):
        repo.mark_summary(entry["id"], {"facts": []})  # missing ref/flag
    stored = repo.get_entry(entry["id"])
    assert stored["summary_status"] == "pending"
    assert stored["crisis_flag"] == 0


def test_keyword_only_scopes_reject_positional_misuse(repo):
    # A user id passed positionally where limit lives must not be reinterpreted.
    with pytest.raises(TypeError):
        repo.pending_transcripts("u1")
    with pytest.raises(TypeError):
        repo.pending_summaries("u1")
    with pytest.raises(TypeError):
        repo.offload_candidates(5)
    with pytest.raises(TypeError):
        repo.backup_candidates("u1")
    with pytest.raises(TypeError):
        repo.pending_tombstones("youtube")
    with pytest.raises(TypeError):
        repo.pending_tombstones("u1")
    with pytest.raises(TypeError):
        repo.pending_transcripts(limit="u1")
    # The keyword forms still work.
    assert repo.pending_transcripts(user_id="u1") == []
    assert repo.offload_candidates(user_id="u1") == []
    assert repo.pending_tombstones(kind="youtube") == []


def test_delete_entry_requires_user_scope(repo):
    entry = repo.create_entry("u1", entry_data())
    with pytest.raises(TypeError):
        repo.delete_entry(entry["id"])  # no unscoped single-arg form
    assert repo.get_entry("u1", entry["id"])["state"] == "receiving"
    assert repo.pending_tombstones(user_id="u1") == []


# -- retry state (migration 0032) --------------------------------------------


def test_migration_0032_rollback_reapply_is_safe(tmp_path):
    from app.db.connection import connect_db, run_migrations

    conn = connect_db(tmp_path / "scratch-retry.db")
    try:
        run_migrations(conn)
        run_migrations(conn)
        conn.execute("DELETE FROM schema_version WHERE version = 32")
        conn.commit()
        run_migrations(conn)
        row = conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'table' AND name = 'journal_retry_state'"
        ).fetchone()
        assert row is not None
    finally:
        conn.close()


def test_retry_attempts_flip_status_failed_at_cap(repo):
    entry = verified_entry(repo)
    entry_id = entry["id"]

    repo.record_transcript_error(entry_id, "boom-1", max_attempts=3)
    assert repo.get_entry(entry_id)["transcript_status"] == "pending"
    repo.record_transcript_error(entry_id, "boom-2", max_attempts=3)
    assert repo.get_entry(entry_id)["transcript_status"] == "pending"
    updated = repo.record_transcript_error(entry_id, "boom-3", max_attempts=3)
    assert updated["transcript_status"] == "failed"
    assert updated["transcript_error"] == "boom-3"

    # Legacy no-cap call records the error without advancing status.
    repo.record_transcript_error(entry_id, "legacy")
    stored = repo.get_entry(entry_id)
    assert stored["transcript_status"] == "failed"
    assert stored["transcript_error"] == "legacy"

    # Retry selection honors the cooldown cutoff; success clears the state.
    assert repo.retryable_transcripts(retry_before="2000-01-01T00:00:00+00:00") == []
    due = repo.retryable_transcripts(retry_before="9999-12-31T23:59:59+00:00")
    assert [item["id"] for item in due] == [entry_id]
    done = repo.mark_transcript(entry_id, "hello", [], "m")
    assert done["transcript_status"] == "done"
    assert done["transcript_error"] is None
    assert repo.retryable_transcripts(retry_before="9999-12-31T23:59:59+00:00") == []


def test_summary_retry_state_cap_and_selection(repo):
    entry = verified_entry(repo)
    entry_id = entry["id"]
    repo.mark_transcript(entry_id, "hello", [], "m")

    for attempt in (1, 2):
        updated = repo.record_summary_error(
            entry_id, f"provider-{attempt}", max_attempts=2
        )
        expected = "pending" if attempt < 2 else "failed"
        assert updated["summary_status"] == expected
    assert repo.get_entry(entry_id)["summary_status"] == "failed"
    second_failure = repo.get_entry(entry_id)["summary_error"]
    assert second_failure == "provider-2"
    updated = repo.record_summary_error(entry_id, "provider-3", max_attempts=2)
    assert updated["summary_status"] == "failed"
    assert updated["summary_error"] == "provider-3"
    assert repo.retryable_summaries(retry_before="2000-01-01T00:00:00+00:00") == []
    due = repo.retryable_summaries(retry_before="9999-12-31T23:59:59+00:00")
    assert [item["id"] for item in due] == [entry_id]
    done = repo.mark_summary(entry_id, {"facts": []}, None, False)
    assert done["summary_status"] == "done"
    assert done["summary_error"] is None
    assert repo.retryable_summaries(retry_before="9999-12-31T23:59:59+00:00") == []
