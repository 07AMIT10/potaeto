"""Tests for migration 0013 (audiobook library schema)."""

from __future__ import annotations

from app.db.connection import run_migrations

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
    except Exception as exc:  # sqlite3.IntegrityError
        assert "UNIQUE" in str(exc).upper()
    else:
        raise AssertionError("duplicate source_ref was accepted")
