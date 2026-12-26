"""Tests for migration 0013 (audiobook library schema)."""

from __future__ import annotations

import sqlite3

from app.db.connection import connect_db, run_migrations
from app.db.migrations import discover_migrations

EXPECTED_TABLES = {
    "works",
    "recordings",
    "chapters",
    "assets",
    "book_sources",
    "imports",
    "import_events",
    "listening_progress",
    "bookmarks",
    "playback_state",
    "playback_commands",
}


def test_migration_creates_library_tables(db):
    names = {
        row[0]
        for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert EXPECTED_TABLES <= names
    assert db.execute(
        "SELECT version FROM schema_version WHERE version = 13"
    ).fetchone() is not None


def test_migration_is_idempotent(db):
    run_migrations(db)
    count = db.execute(
        "SELECT COUNT(*) FROM schema_version WHERE version = 13"
    ).fetchone()[0]
    assert count == 1


def test_migration_0020_creates_progress_trace_from_empty_db(tmp_path):
    """Every shipped migration applies in order to a brand-new database."""
    conn = connect_db(tmp_path / "fresh.db")
    try:
        run_migrations(conn)
        versions = [
            row[0]
            for row in conn.execute(
                "SELECT version FROM schema_version ORDER BY version"
            )
        ]
        # Derive the expected set from the files on disk so adding a migration
        # never makes this test stale again.
        assert versions == [m.version for m in discover_migrations()]
        columns = {
            row[1]
            for row in conn.execute("PRAGMA table_info(listening_progress_events)")
        }
        assert {
            "id",
            "user_id",
            "work_id",
            "asset_id",
            "chapter_id",
            "source",
            "device_id",
            "endpoint",
            "old_position_seconds",
            "new_position_seconds",
            "old_status",
            "new_status",
            "old_client_updated_at",
            "new_client_updated_at",
            "applied",
            "reason",
            "raw_json",
            "created_at",
        } <= columns
        index = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' "
            "AND name='idx_listening_progress_events_asset'"
        ).fetchone()
        assert index is not None
        # Re-running is a no-op: rows are neither duplicated nor lost.
        run_migrations(conn)
        assert conn.execute(
            "SELECT COUNT(*) FROM schema_version WHERE version = 20"
        ).fetchone()[0] == 1
    finally:
        conn.close()


def test_works_fts_round_trip(db):
    db.execute(
        "INSERT INTO works (id, title, author, source) VALUES (?, ?, ?, ?)",
        ("w_1", "The Example Book", "Example Author", "personal"),
    )
    db.commit()
    row = db.execute(
        "SELECT title FROM works_fts WHERE works_fts MATCH ?", ('"Example"',)
    ).fetchone()
    assert row is not None
    assert row[0] == "The Example Book"


def test_asset_source_is_unique(db):
    db.execute(
        "INSERT INTO works (id, title, source) VALUES ('w_1', 'Book', 'personal')"
    )
    db.execute(
        "INSERT INTO recordings (id, work_id, source, seq) VALUES ('r_1', 'w_1', 'personal', 0)"
    )
    db.execute(
        "INSERT INTO assets (id, recording_id, source_kind, source_ref) "
        "VALUES ('a_1', 'r_1', 'local', 'works/w_1/01.mp3')"
    )
    db.commit()
    try:
        db.execute(
            "INSERT INTO assets (id, recording_id, source_kind, source_ref) "
            "VALUES ('a_2', 'r_1', 'local', 'works/w_1/01.mp3')"
        )
        db.commit()
    except sqlite3.IntegrityError as exc:
        assert "UNIQUE" in str(exc).upper()
    else:
        raise AssertionError("duplicate source_ref was accepted")
