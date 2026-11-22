"""LibriVox metadata client and import adapter.

Metadata-only: chapters point at archive.org files and are streamed by the
core. The adapter is idempotent on ``librivox:{id}``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from app.db.repositories.library import (
    AssetRepo,
    BookSourceRepo,
    ChapterRepo,
    RecordingRepo,
    WorkRepo,
)

_LANGUAGE = {
    "english": "en",
    "german": "de",
    "french": "fr",
    "spanish": "es",
    "dutch": "nl",
    "portuguese": "pt",
    "italian": "it",
    "russian": "ru",
    "japanese": "ja",
    "bulgarian": "bg",
    "danish": "da",
    "middle english": "enm",
    "ancient greek": "grc",
    "multilingual": "mul",
}

_IA_FROM_ZIP = re.compile(r"/compress/([^/]+)/")


@dataclass(frozen=True)
class LibriVoxChapter:
    section_number: str
    title: str
    duration_seconds: float
    listen_url: str | None
    readers: tuple[str, ...]


@dataclass(frozen=True)
class LibriVoxBook:
    remote_id: str
    title: str
    author: str | None
    narrator: str | None
    language: str
    description: str
    catalog_url: str | None
    ia_identifier: str | None
    chapters: tuple[LibriVoxChapter, ...]


def _author(raw: dict[str, Any]) -> str | None:
    authors = raw.get("authors") or []
    if not authors:
        return None
    first = authors[0]
    name = f"{first.get('first_name', '')} {first.get('last_name', '')}".strip()
    return name or None


def _ia_identifier(raw: dict[str, Any]) -> str | None:
    archive_url = str(raw.get("url_iarchive") or "").rstrip("/")
    if archive_url:
        return archive_url.split("/")[-1] or None
    zip_url = str(raw.get("url_zip_file") or "")
    match = _IA_FROM_ZIP.search(zip_url)
    return match.group(1) if match else None


def _section_key(section: dict[str, Any], fallback: int) -> tuple[int, str]:
    try:
        return int(str(section.get("section_number"))), ""
    except (TypeError, ValueError):
        return fallback, str(section.get("section_number") or "")


def parse_book(raw: dict[str, Any]) -> LibriVoxBook:
    sections = sorted(
        enumerate(raw.get("sections") or []),
        key=lambda pair: _section_key(pair[1], pair[0]),
    )
    readers: dict[str, str] = {}
    chapters: list[LibriVoxChapter] = []
    for _, section in sections:
        names: list[str] = []
        for reader in section.get("readers") or []:
            reader_id = str(reader.get("reader_id") or reader.get("display_name") or "")
            name = str(reader.get("display_name") or "").strip()
            if reader_id and name:
                readers[reader_id] = name
                names.append(name)
        chapters.append(
            LibriVoxChapter(
                section_number=str(section.get("section_number") or ""),
                title=str(section.get("title") or "").strip()
                or f"Chapter {len(chapters) + 1}",
                duration_seconds=float(section.get("playtime") or 0),
                listen_url=section.get("listen_url") or None,
                readers=tuple(names),
            )
        )
    narrator = next(iter(readers.values())) if len(readers) == 1 else None
    language_raw = str(raw.get("language") or "English").strip()
    return LibriVoxBook(
        remote_id=str(raw.get("id")),
        title=str(raw.get("title") or "Untitled").strip(),
        author=_author(raw),
        narrator=narrator,
        language=_LANGUAGE.get(language_raw.lower(), language_raw[:8].lower() or "en"),
        description=str(raw.get("description") or ""),
        catalog_url=raw.get("url_librivox") or None,
        ia_identifier=_ia_identifier(raw),
        chapters=tuple(chapters),
    )


def _first_book(data: dict[str, Any]) -> dict[str, Any] | None:
    books = data.get("books")
    if isinstance(books, dict):
        return next(iter(books.values()), None)
    if isinstance(books, list):
        return books[0] if books else None
    return None


class LibriVoxClient:
    def __init__(self, http, *, base_url: str = "https://librivox.org", timeout: float = 15.0) -> None:
        self._http = http
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _fetch(self, remote_id: str, *, extended: bool) -> dict[str, Any] | None:
        response = self._http.get(
            f"{self.base_url}/api/feed/audiobooks",
            params={
                "format": "json",
                "id": str(remote_id),
                "extended": 1 if extended else 0,
                "coverart": 1,
            },
            timeout=self.timeout,
        )
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return _first_book(response.json())

    def get(self, remote_id: str, *, extended: bool = True) -> LibriVoxBook | None:
        book: LibriVoxBook | None = None
        for attempt in (False, True):
            raw = self._fetch(remote_id, extended=attempt)
            if raw is None:
                return None
            book = parse_book(raw)
            if book.chapters or attempt:
                return book
        return book

    def search(
        self, *, title: str | None = None, author: str | None = None,
        limit: int = 20, offset: int = 0,
    ) -> list[LibriVoxBook]:
        params: dict[str, Any] = {
            "format": "json",
            "extended": 1,
            "limit": max(1, min(limit, 500)),
            "offset": offset,
        }
        if title:
            params["title"] = title
        if author:
            params["author"] = author
        response = self._http.get(
            f"{self.base_url}/api/feed/audiobooks", params=params, timeout=self.timeout
        )
        response.raise_for_status()
        books = response.json().get("books")
        if isinstance(books, dict):
            books = list(books.values())
        return [parse_book(raw) for raw in books or []]


class LibriVoxImportAdapter:
    def __init__(self, db, client: LibriVoxClient) -> None:
        self.db = db
        self.client = client
        self.works = WorkRepo(db)
        self.recordings = RecordingRepo(db)
        self.chapters = ChapterRepo(db)
        self.assets = AssetRepo(db)
        self.sources = BookSourceRepo(db)

    def import_book(self, remote_id: str, *, user_id: str = "u_local") -> str:
        remote_id = str(remote_id)
        existing = self.sources.get("librivox", remote_id)
        if existing is not None:
            return str(existing["work_id"])

        book = self.client.get(remote_id)
        if book is None:
            raise LookupError(f"LibriVox book {remote_id} was not found")

        work_id = self.works.create(
            user_id=user_id,
            title=book.title,
            author=book.author,
            narrator=book.narrator,
            language=book.language,
            description=book.description,
            source="librivox",
        )
        recording_id = self.recordings.create(
            work_id,
            source="librivox",
            title=book.title,
            narrator=book.narrator,
            language=book.language,
            metadata={"ia_identifier": book.ia_identifier, "remote_id": remote_id},
        )
        chapter_ids = self.chapters.replace_for_recording(
            recording_id,
            [
                {
                    "title": chapter.title,
                    "start_seconds": 0,
                    "end_seconds": chapter.duration_seconds,
                }
                for chapter in book.chapters
            ],
        )
        total = 0.0
        for index, (chapter, chapter_id) in enumerate(zip(book.chapters, chapter_ids)):
            if chapter.listen_url:
                self.assets.upsert(
                    recording_id,
                    chapter_id=chapter_id,
                    source_kind="remote",
                    source_ref=chapter.listen_url,
                    mime_type="audio/mpeg",
                    duration_seconds=chapter.duration_seconds,
                    seq=index,
                )
            total += chapter.duration_seconds

        self.recordings.update_totals(recording_id, total, len(book.chapters))
        self.works.update(
            work_id, {"total_seconds": total, "chapter_count": len(book.chapters)}
        )
        self.sources.upsert(
            "librivox",
            remote_id,
            work_id=work_id,
            recording_id=recording_id,
            remote_url=book.catalog_url,
            payload={"ia_identifier": book.ia_identifier, "chapter_count": len(book.chapters)},
        )
        return work_id
