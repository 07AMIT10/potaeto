"""Tests for migration 0014 and the media variant / transcode job repository."""

from __future__ import annotations

import sqlite3

import pytest

from app.db.connection import run_migrations
from app.modules.library.repo import AssetRepo, RecordingRepo, WorkRepo
from app.modules.library.repo_media_variants import MediaVariantRepo


def _seed_asset(db, ref: str = "works/w_seed/001-book.m4b") -> str:
    work_id = WorkRepo(db).create(title="Seed Book", source="personal")
    recording_id = RecordingRepo(db).create(
        work_id, source="personal", title="Seed Book"
    )
    return AssetRepo(db).upsert(
        recording_id,
        source_kind="local",
        source_ref=ref,
        mime_type="audio/mp4",
        duration_seconds=60.0,
    )


def test_migration_creates_media_variant_tables_and_indexes(db):
    tables = {
        row[0]
        for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    assert {"media_variants", "transcode_jobs"} <= tables
    assert (
        db.execute("SELECT version FROM schema_version WHERE version = 14").fetchone()
        is not None
    )

    indexes = {
        row[0]
        for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
    }
    assert "idx_media_variants_asset" in indexes
    assert "idx_media_variants_params" in indexes
    assert "idx_transcode_jobs_status" in indexes


def test_migration_is_idempotent(db):
    run_migrations(db)
    count = db.execute(
        "SELECT COUNT(*) FROM schema_version WHERE version = 14"
    ).fetchone()[0]
    assert count == 1


def test_unique_variant_index_rejects_duplicates(db):
    asset_id = _seed_asset(db)
    db.execute(
        "INSERT INTO media_variants (id, asset_id, kind, path, params_hash) "
        "VALUES ('mv_1', ?, 'm4b', 'derived/a/book.m4b', 'hash')",
        (asset_id,),
    )
    db.commit()
    with pytest.raises(sqlite3.IntegrityError):
        db.execute(
            "INSERT INTO media_variants (id, asset_id, kind, path, params_hash) "
            "VALUES ('mv_2', ?, 'm4b', 'derived/a/book.m4b', 'hash')",
            (asset_id,),
        )
        db.commit()


def test_upsert_is_idempotent_and_updates_fields(db):
    asset_id = _seed_asset(db)
    repo = MediaVariantRepo(db)

    first = repo.upsert(
        asset_id, "m4b", "derived/a/book.m4b", "pending", 0, 0, "h1"
    )
    second = repo.upsert(
        asset_id, "m4b", "derived/a/book.m4b", "ready", 1234, 60000, "h1"
    )

    assert first == second
    rows = db.execute(
        "SELECT * FROM media_variants WHERE asset_id = ?", (asset_id,)
    ).fetchall()
    assert len(rows) == 1
    assert rows[0]["status"] == "ready"
    assert rows[0]["bytes"] == 1234
    assert rows[0]["duration_ms"] == 60000


def test_get_for_asset_returns_latest_variant_per_kind(db):
    asset_id = _seed_asset(db)
    repo = MediaVariantRepo(db)

    repo.upsert(asset_id, "m4b", "derived/a/old.m4b", "ready", 10, 1, "old")
    repo.upsert(asset_id, "m4b", "derived/a/new.m4b", "ready", 20, 2, "new")
    repo.upsert(asset_id, "hls", "derived/a/hls/index.m3u8", "ready", 30, 3, "hls")

    variants = repo.get_for_asset(asset_id)
    assert set(variants) == {"m4b", "hls"}
    assert variants["m4b"]["params_hash"] == "new"
    assert variants["m4b"]["path"] == "derived/a/new.m4b"
    assert variants["hls"]["bytes"] == 30


def test_list_for_asset_returns_all_variants(db):
    asset_id = _seed_asset(db)
    repo = MediaVariantRepo(db)
    repo.upsert(asset_id, "m4b", "derived/a/old.m4b", "ready", 10, 1, "old")
    repo.upsert(asset_id, "m4b", "derived/a/new.m4b", "ready", 20, 2, "new")

    rows = repo.list_for_asset(asset_id)
    assert len(rows) == 2
    assert {row["params_hash"] for row in rows} == {"old", "new"}


def test_set_status_updates_matching_variant(db):
    asset_id = _seed_asset(db)
    repo = MediaVariantRepo(db)
    repo.upsert(asset_id, "m4b", "derived/a/book.m4b", "pending", 0, 0, "")

    assert repo.set_status(asset_id, "m4b", "failed") == 1
    assert repo.get_for_asset(asset_id)["m4b"]["status"] == "failed"


def test_enqueue_is_idempotent_for_an_active_job(db):
    asset_id = _seed_asset(db)
    repo = MediaVariantRepo(db)

    first = repo.enqueue(asset_id, params={"source": "works/w/001.m4b"})
    second = repo.enqueue(asset_id)

    assert first == second
    rows = repo.list_jobs_for_asset(asset_id)
    assert len(rows) == 1
    assert rows[0]["status"] == "queued"


def test_claim_next_is_fifo_and_sets_a_lease(db):
    db_a = _seed_asset(db, "works/w_a/001.m4b")
    db_b = _seed_asset(db, "works/w_b/001.m4b")
    repo = MediaVariantRepo(db)
    repo.enqueue(db_a)
    repo.enqueue(db_b)

    first = repo.claim_next("worker-1", lease_seconds=60)
    assert first is not None
    assert first["asset_id"] == db_a
    assert first["status"] == "running"
    assert first["lease_owner"] == "worker-1"
    assert first["lease_until"] is not None

    second = repo.claim_next("worker-2", lease_seconds=60)
    assert second is not None
    assert second["asset_id"] == db_b

    assert repo.claim_next("worker-3", lease_seconds=60) is None


def test_expired_lease_can_be_reclaimed(db):
    asset_id = _seed_asset(db)
    repo = MediaVariantRepo(db)
    repo.enqueue(asset_id)
    job = repo.claim_next("worker-1", lease_seconds=60)
    assert job is not None

    db.execute(
        "UPDATE transcode_jobs SET lease_until = datetime('now', '-5 seconds') "
        "WHERE id = ?",
        (job["id"],),
    )
    db.commit()

    reclaimed = repo.claim_next("worker-2", lease_seconds=60)
    assert reclaimed is not None
    assert reclaimed["id"] == job["id"]
    assert reclaimed["lease_owner"] == "worker-2"


def test_finish_and_fail_update_job_status(db):
    asset_id = _seed_asset(db, "works/w_a/001.m4b")
    other_asset = _seed_asset(db, "works/w_b/001.m4b")
    third_asset = _seed_asset(db, "works/w_c/001.m4b")
    repo = MediaVariantRepo(db)
    repo.enqueue(asset_id)

    finished = repo.claim_next("worker", lease_seconds=60)
    assert finished is not None
    repo.finish(finished["id"])
    row = repo.get_job(finished["id"])
    assert row["status"] == "succeeded"
    assert row["stage"] == "done"
    assert row["progress"] == 100
    assert row["lease_owner"] is None

    repo.enqueue(other_asset)
    failed = repo.claim_next("worker", lease_seconds=60)
    assert failed is not None
    repo.fail(failed["id"], "encoder exploded")
    row = repo.get_job(failed["id"])
    assert row["status"] == "failed"
    assert row["error"] == "encoder exploded"

    repo.enqueue(third_asset)
    blocked = repo.claim_next("worker", lease_seconds=60)
    assert blocked is not None
    repo.fail(blocked["id"], "ffmpeg is not available", blocked=True)
    row = repo.get_job(blocked["id"])
    assert row["status"] == "blocked"
    assert row["error"] == "ffmpeg is not available"


def test_fail_active_for_asset_updates_only_active_jobs(db):
    asset_id = _seed_asset(db)
    repo = MediaVariantRepo(db)
    job_id = repo.enqueue(asset_id)

    assert repo.fail_active_for_asset(asset_id, "ffmpeg is not available") == 1
    row = repo.get_job(job_id)
    assert row["status"] == "blocked"
