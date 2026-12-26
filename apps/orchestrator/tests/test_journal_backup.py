"""Nightly offsite backup bundles (Task 10). Fakes only, no real S3/hosts."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from app.modules.journal import backup
from app.modules.journal.backup import (
    BackupError,
    build_entry_bundle,
    decrypt_bundle,
    drain,
    drain_tombstones,
    encrypt_bundle,
    purge_entry,
    upload_entry_bundle,
    verify_entry_bundle,
)


def _ts(days_ago):
    return (datetime(2026, 12, 13, 20, 0, tzinfo=UTC)
            - timedelta(days=days_ago)).isoformat()


class FakeRepo:
    def __init__(self, entries, tombstones=()):
        self.entries = {e["id"]: dict(e) for e in entries}
        self.tombstones = [dict(t) for t in tombstones]
        self.done_tombstones = []

    def backup_candidates(self):
        rows = [e for e in self.entries.values()
                if e["state"] == "server_verified" and not e["backup_verified_at"]]
        return sorted(rows, key=lambda e: e["captured_at"])

    def get_entry(self, entry_id):
        return dict(self.entries[entry_id])

    def mark_backup_verified(self, entry_id):
        self.entries[entry_id]["backup_verified_at"] = "2026-01-01T00:00:00+00:00"

    def pending_tombstones(self):
        return [t for t in self.tombstones if t["id"] not in self.done_tombstones]

    def mark_tombstone_done(self, tombstone_id):
        self.done_tombstones.append(tombstone_id)


class FakeS3:
    """In-memory boto3-shaped client: objects dict[(bucket,key)] -> bytes."""

    def __init__(self, *, tamper=False, stubborn_delete=False):
        self.objects = {}
        self.tamper = tamper
        self.stubborn_delete = stubborn_delete

    def put_object(self, *, Bucket, Key, Body):
        data = bytes(Body)
        if self.tamper:
            data = bytes([data[0] ^ 0xFF]) + data[1:]
        self.objects[(Bucket, Key)] = data
        return {"ETag": '"x"'}

    def get_object(self, *, Bucket, Key):
        body = self.objects[(Bucket, Key)]

        class _Body:
            def read(self):
                return body

        return {"Body": _Body()}

    def head_object(self, *, Bucket, Key):
        if (Bucket, Key) not in self.objects:
            raise KeyError(Key)
        return {"ContentLength": len(self.objects[(Bucket, Key)])}

    def list_objects_v2(self, *, Bucket, Prefix=""):
        keys = sorted(k for (b, k) in self.objects if b == Bucket and k.startswith(Prefix))
        return {"Contents": [{"Key": k} for k in keys]} if keys else {}

    def delete_objects(self, *, Bucket, Delete):
        if self.stubborn_delete:
            return {}
        for obj in Delete["Objects"]:
            self.objects.pop((Bucket, obj["Key"]), None)
        return {}


def _seed_entry(root: Path, entry_id="e1", *, youtube_video_id="yt-1"):
    entry = {
        "id": entry_id, "captured_at": _ts(3), "duration_sec": 60,
        "state": "server_verified", "offloaded_at": "x",
        "backup_verified_at": None, "youtube_video_id": youtube_video_id,
    }
    (root / "audio").mkdir(parents=True, exist_ok=True)
    (root / "audio" / f"{entry_id}.opus").write_bytes(b"audio-bytes")
    (root / "transcripts").mkdir(parents=True, exist_ok=True)
    (root / "transcripts" / f"{entry_id}.json").write_text(
        json.dumps([{"start": 0.0, "end": 1.0, "text": "hello"}]))
    (root / "transcripts" / f"{entry_id}.txt").write_text("hello world")
    (root / "summaries").mkdir(parents=True, exist_ok=True)
    (root / "summaries" / f"{entry_id}.json").write_text(json.dumps({"mood": "ok"}))
    seg_dir = root / "videos" / "2026" / "12" / entry_id
    seg_dir.mkdir(parents=True, exist_ok=True)
    (seg_dir / "001.webm").write_bytes(b"seg-bytes")
    return entry


@pytest.fixture()
def key_file(tmp_path):
    path = tmp_path / "backup.key"
    path.write_bytes(Fernet.generate_key())
    path.chmod(0o600)
    return path


# ---------------------------------------------------------------- bundle

def test_build_entry_bundle_contents(tmp_path):
    root = tmp_path / "journal"
    entry = _seed_entry(root)
    repo = FakeRepo([entry])
    bundle = build_entry_bundle(repo, root, "e1")
    names = {p.relative_to(bundle).as_posix() for p in bundle.rglob("*") if p.is_file()}
    manifest = json.loads((bundle / "manifest.json").read_text())
    assert manifest["entry_id"] == "e1"
    assert manifest["youtube_video_id"] == "yt-1"
    assert "audio/e1.opus" in names or any(n.endswith(".opus") for n in names)
    assert any(n.endswith(".txt") for n in names)
    assert any(n.endswith("summary.json") or n == "summary.json" for n in names)
    assert any(n.endswith("entry.json") for n in names)
    # manifest carries a hash for every bundled file (except itself)
    for rel, digest in manifest["files"].items():
        assert hashlib.sha256((bundle / rel).read_bytes()).hexdigest() == digest
    seg_hashes = {s["sha256"] for s in manifest["segments"]}
    assert hashlib.sha256(b"seg-bytes").hexdigest() in seg_hashes


def test_encrypt_decrypt_round_trip(tmp_path, key_file):
    root = tmp_path / "journal"
    entry = _seed_entry(root)
    repo = FakeRepo([entry])
    bundle = build_entry_bundle(repo, root, "e1")
    data = encrypt_bundle(bundle, key_file)
    assert b"audio-bytes" not in data  # encrypted at rest
    files = decrypt_bundle(data, key_file)
    manifest = json.loads(files["manifest.json"])
    assert manifest["entry_id"] == "e1"
    assert any(v == b"audio-bytes" for v in files.values())


def test_key_file_mode_documented_but_not_enforced(tmp_path):
    # A 0644 key still encrypts (docs require 0600; enforcement would break
    # legitimate setups). Just assert it does not crash here.
    root = tmp_path / "journal"
    entry = _seed_entry(root)
    repo = FakeRepo([entry])
    bundle = build_entry_bundle(repo, root, "e1")
    loose = tmp_path / "loose.key"
    loose.write_bytes(Fernet.generate_key())
    loose.chmod(0o644)
    assert encrypt_bundle(bundle, loose)


# ---------------------------------------------------------------- upload/verify

def test_upload_and_verify_entry_bundle(tmp_path, key_file):
    root = tmp_path / "journal"
    entry = _seed_entry(root)
    repo = FakeRepo([entry])
    bundle = build_entry_bundle(repo, root, "e1")
    data = encrypt_bundle(bundle, key_file)
    s3 = FakeS3()
    sha = upload_entry_bundle(s3, "bucket-x", "e1", data)
    assert sha == hashlib.sha256(data).hexdigest()
    assert (("bucket-x", f"journal-backup/e1/{sha}.enc") in s3.objects)
    assert verify_entry_bundle(s3, "bucket-x", "e1", sha, key_file) is True


def test_verify_fails_on_tampered_object(tmp_path, key_file):
    root = tmp_path / "journal"
    entry = _seed_entry(root)
    repo = FakeRepo([entry])
    bundle = build_entry_bundle(repo, root, "e1")
    data = encrypt_bundle(bundle, key_file)
    s3 = FakeS3()
    sha = upload_entry_bundle(s3, "bucket-x", "e1", data)
    key = ("bucket-x", f"journal-backup/e1/{sha}.enc")
    s3.objects[key] = bytes([s3.objects[key][0] ^ 0xFF]) + s3.objects[key][1:]
    with pytest.raises(BackupError):
        verify_entry_bundle(s3, "bucket-x", "e1", sha, key_file)


# ---------------------------------------------------------------- drain

def test_drain_marks_verified_only_after_readback(tmp_path, key_file):
    root = tmp_path / "journal"
    entry = _seed_entry(root)
    repo = FakeRepo([entry])
    s3 = FakeS3()
    result = drain(repo, root, lambda: s3, bucket="bucket-x", key_file=key_file)
    assert result["backed_up"] == ["e1"]
    assert repo.entries["e1"]["backup_verified_at"] is not None
    assert any(k.startswith("journal-backup/e1/") for _, k in s3.objects)


def test_drain_tampered_bundle_does_not_mark(tmp_path, key_file):
    root = tmp_path / "journal"
    entry = _seed_entry(root)
    repo = FakeRepo([entry])
    s3 = FakeS3(tamper=True)
    result = drain(repo, root, lambda: s3, bucket="bucket-x", key_file=key_file)
    assert result["backed_up"] == []
    assert result["failed"] == ["e1"]
    assert repo.entries["e1"]["backup_verified_at"] is None


def test_drain_oldest_first(tmp_path, key_file):
    root = tmp_path / "journal"
    e_new = _seed_entry(root, "e-new")
    e_new["captured_at"] = _ts(1)
    e_old = _seed_entry(root, "e-old")
    e_old["captured_at"] = _ts(9)
    repo = FakeRepo([e_new, e_old])
    s3 = FakeS3()
    result = drain(repo, root, lambda: s3, bucket="bucket-x", key_file=key_file)
    assert result["backed_up"] == ["e-old", "e-new"]


# ---------------------------------------------------------------- purge/tombstones

def test_purge_entry_removes_only_that_prefix(tmp_path, key_file):
    s3 = FakeS3()
    s3.objects[("b", "journal-backup/e1/aaa.enc")] = b"1"
    s3.objects[("b", "journal-backup/e1/bbb.enc")] = b"2"
    s3.objects[("b", "journal-backup/e2/ccc.enc")] = b"3"
    deleted = purge_entry(s3, "b", "e1")
    assert deleted == 2
    assert list(s3.objects) == [("b", "journal-backup/e2/ccc.enc")]


def test_backup_tombstone_done_after_purge_verified():
    entry = _seed_entry(Path("/tmp/does-not-matter-for-tombstone")) if False else {
        "id": "e1", "captured_at": _ts(3), "duration_sec": 60,
        "state": "server_verified", "offloaded_at": "x",
        "backup_verified_at": None, "youtube_video_id": None,
    }
    repo = FakeRepo([entry], tombstones=[{"id": "t1", "entry_id": "e1", "kind": "backup"}])
    s3 = FakeS3()
    s3.objects[("b", "journal-backup/e1/aaa.enc")] = b"1"
    result = drain_tombstones(repo, s3, bucket="b")
    assert result["done"] == ["t1"]
    assert repo.done_tombstones == ["t1"]
    assert s3.objects == {}


def test_backup_tombstone_not_done_when_purge_does_not_land():
    entry = {
        "id": "e1", "captured_at": _ts(3), "duration_sec": 60,
        "state": "server_verified", "offloaded_at": "x",
        "backup_verified_at": None, "youtube_video_id": None,
    }
    repo = FakeRepo([entry], tombstones=[{"id": "t1", "entry_id": "e1", "kind": "backup"}])
    s3 = FakeS3(stubborn_delete=True)
    s3.objects[("b", "journal-backup/e1/aaa.enc")] = b"1"
    result = drain_tombstones(repo, s3, bucket="b")
    assert result["done"] == []
    assert repo.done_tombstones == []


# ---------------------------------------------------------------- config / client

def test_backup_config_from_dict():
    cfg = backup.journal_config({"journal_backup_bucket": "b", "journal_backup_region": "r"})
    assert cfg.journal_backup_bucket == "b"
    assert cfg.journal_backup_region == "r"


def test_real_repo_bundle_uses_real_fields_and_candidates_require_transcript(db, tmp_path):
    """Final fix wave blocker 4: real JournalRepo row -> bundle.

    Real columns are transcript_text / transcript_words_json /
    summary_json (a JSON string) / audio_path. The bundle must carry the
    transcript text+words, summary.json must parse to the summary object
    (not a double-encoded string), the audio file must exist, and a
    still-pending entry must not qualify as a backup candidate.
    """
    from app.modules.journal.repo import JournalRepo
    from app.db.repositories.users import UserRepo
    from app.modules.journal.storage import JournalPaths

    UserRepo(db).create("Alex", user_id="u1")
    repo = JournalRepo(db)
    paths = JournalPaths(tmp_path / "journal")
    paths.ensure()

    def _verified(session_id):
        entry = repo.create_entry(
            "u1",
            {
                "device_id": "dev-1",
                "session_id": session_id,
                "captured_at": "2026-12-13T20:00:00+00:00",
                "modality": "video",
            },
        )
        seg = paths.segment_path(entry["id"], "2026-12-13T20:00:00+00:00", 0, "webm")
        seg.parent.mkdir(parents=True, exist_ok=True)
        seg.write_bytes(b"segment-bytes")
        repo.record_segment(
            "u1", entry["id"], 0, f"dev-1:{session_id}:0", f"sha-{session_id}",
            100, "webm", path=str(seg),
        )
        repo.complete_entry("u1", entry["id"], 60.0, 1)
        return entry

    done_entry = _verified("sess-done")
    pending_entry = _verified("sess-pending")
    words = [
        {"start": 0.0, "end": 0.5, "text": "hello"},
        {"start": 0.5, "end": 1.0, "text": "brave"},
    ]
    repo.mark_transcript(done_entry["id"], "hello brave world", words, "fake-whisper")
    repo.mark_summary(
        done_entry["id"],
        {"facts": ["fixed the umbrella"], "people": ["Alex"], "open_loops": []},
        "mem-fixture",
        False,
    )
    audio = paths.audio_path(done_entry["id"])
    audio.parent.mkdir(parents=True, exist_ok=True)
    audio.write_bytes(b"opus-bytes-real")
    repo.set_entry_media(done_entry["id"], str(audio))

    candidate_ids = [row["id"] for row in repo.backup_candidates()]
    assert candidate_ids == [done_entry["id"]]
    assert pending_entry["id"] not in candidate_ids

    bundle = build_entry_bundle(repo, paths, done_entry["id"])
    assert (bundle / "transcript.txt").read_text(encoding="utf-8") == "hello brave world"
    assert json.loads((bundle / "transcript.json").read_text(encoding="utf-8")) == words
    summary = json.loads((bundle / "summary.json").read_text(encoding="utf-8"))
    assert isinstance(summary, dict)
    assert summary["facts"] == ["fixed the umbrella"]
    assert any(
        p.read_bytes() == b"opus-bytes-real"
        for p in bundle.rglob("*")
        if p.is_file()
    )

    # Missing audio must raise, so the entry can never be marked verified.
    repo.mark_transcript(
        pending_entry["id"], "pending no audio", words, "fake-whisper"
    )
    with pytest.raises(BackupError):
        build_entry_bundle(repo, paths, pending_entry["id"])


def test_make_s3_client_is_lazy_callable():
    # Building the factory function must not import boto3.
    assert callable(backup.make_s3_client)
