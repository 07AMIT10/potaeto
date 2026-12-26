"""Tests for the LibriVox client and import adapter (fixtures only)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.modules.library.repo import (
    AssetRepo,
    BookSourceRepo,
    ChapterRepo,
    RecordingRepo,
    WorkRepo,
)
from app.modules.library.ingest.librivox import (
    LibriVoxClient,
    LibriVoxImportAdapter,
    parse_book,
)

FIXTURE = Path(__file__).parent / "fixtures" / "librivox" / "book_253.json"


def _raw_book() -> dict:
    data = json.loads(FIXTURE.read_text())
    return data["books"]["1"]


class FakeClient:
    def __init__(self, raw: dict | None):
        self.raw = raw
        self.calls = 0

    def get(self, remote_id: str, *, extended: bool = True):
        self.calls += 1
        if self.raw is None:
            return None
        return parse_book(self.raw)


def test_parse_book_orders_sections_and_maps_fields():
    book = parse_book(_raw_book())
    assert book.remote_id == "253"
    assert book.title == "Pride and Prejudice"
    assert book.author == "Jane Austen"
    assert book.language == "en"
    assert book.ia_identifier == "pride_librivox"
    assert [chapter.title for chapter in book.chapters] == [
        "Chapter 1",
        "Chapter 2",
        "Chapter 3",
    ]
    assert [chapter.duration_seconds for chapter in book.chapters] == [30.0, 30.0, 40.0]
    assert book.narrator is None  # two distinct readers
    assert book.chapters[0].listen_url.endswith("ch01.mp3")


def test_ia_identifier_falls_back_to_zip_url():
    raw = _raw_book()
    raw.pop("url_iarchive")
    book = parse_book(raw)
    assert book.ia_identifier == "pride_librivox"


def test_import_creates_library_rows(db):
    client = FakeClient(_raw_book())
    work_id = LibriVoxImportAdapter(db, client).import_book("253")
    assert client.calls == 1
    work = WorkRepo(db).get(work_id)
    assert work["source"] == "librivox"
    assert work["chapter_count"] == 3
    recording = RecordingRepo(db).list_for_work(work_id)[0]
    assert recording["source"] == "librivox"
    chapters = ChapterRepo(db).list_for_recording(recording["id"])
    assert [c["chapter_no"] for c in chapters] == [1, 2, 3]
    assets = AssetRepo(db).list_for_recording(recording["id"])
    assert len(assets) == 3
    assert all(asset["source_kind"] == "remote" for asset in assets)
    source = BookSourceRepo(db).get("librivox", "253")
    assert source["work_id"] == work_id


def test_reimport_is_idempotent(db):
    client = FakeClient(_raw_book())
    adapter = LibriVoxImportAdapter(db, client)
    first = adapter.import_book("253")
    second = adapter.import_book("253")
    assert first == second
    assert client.calls == 1
    assert len(WorkRepo(db).list()) == 1
    assert len(RecordingRepo(db).list_for_work(first)) == 1
    assert len(BookSourceRepo(db)._all("SELECT * FROM book_sources")) == 1


def test_upstream_error_creates_no_rows(db):
    adapter = LibriVoxImportAdapter(db, FakeClient(None))
    with pytest.raises(LookupError):
        adapter.import_book("999")
    assert WorkRepo(db).list() == []


def test_client_retries_with_extended_when_sections_missing(monkeypatch):
    client = LibriVoxClient(http=None)  # type: ignore[arg-type]
    calls: list[bool] = []

    def _fetch(remote_id, *, extended):
        calls.append(extended)
        raw = _raw_book()
        if not extended:
            raw.pop("sections")
        return raw

    monkeypatch.setattr(client, "_fetch", _fetch)
    book = client.get("253")
    assert calls == [False, True]
    assert len(book.chapters) == 3
