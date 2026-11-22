"""Repositories for Kindle/audiobook reading text sources and progress.

Every read and write is scoped by ``user_id``. A foreign id is indistinguishable
from a missing one (:class:`LookupError`) so an API caller can never confirm
that another user's work exists.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from app.db.repositories.base import BaseRepo, dump_json, from_row, new_id

POSITION_KINDS = ("lpr", "percent", "char_offset", "audio_seconds")
PROGRESS_SOURCES = ("kindle", "koreader", "audio", "manual")
TEXT_FORMATS = ("epub", "azw3", "mobi")

#: Formats with a byte offset space (the Kindle ``lpr`` space). AZW3 wins over
#: MOBI when both are imported for the same work.
_FORMAT_PRIORITY = {"azw3": 0, "mobi": 1, "epub": 2}


def _now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


@dataclass(frozen=True)
class ReadingTextSource:
    id: str
    user_id: str
    work_id: str
    format: str
    source_path: str
    cache_path: str
    title: str
    author: str
    asin: str | None
    total_chars: int
    total_bytes: int
    chapter_count: int
    created_at: str
    updated_at: str
    deleted_at: str | None


@dataclass(frozen=True)
class ReadingProgress:
    id: str
    user_id: str
    work_id: str
    source: str
    position_kind: str
    position_value: float
    chapter_no: int | None
    chapter_fraction: float | None
    percent: float | None
    captured_at: str
    device_id: str | None
    raw_json: dict[str, Any]


class TextSourceRepo(BaseRepo):
    """One text map per ``(user, work, format)``."""

    table = "reading_text_sources"

    def upsert(
        self,
        user_id: str,
        work_id: str,
        *,
        format: str,
        source_path: str,
        cache_path: str,
        title: str = "",
        author: str = "",
        asin: str | None = None,
        total_chars: int = 0,
        total_bytes: int = 0,
        chapter_count: int = 0,
    ) -> ReadingTextSource:
        if format not in TEXT_FORMATS:
            raise ValueError(f"format must be one of: {', '.join(TEXT_FORMATS)}")
        now = _now()
        existing = self.get(user_id, work_id, format=format)
        if existing is not None:
            with self.write_transaction():
                self.conn.execute(
                    """
                    UPDATE reading_text_sources
                       SET source_path = ?, cache_path = ?, title = ?, author = ?,
                           asin = ?, total_chars = ?, total_bytes = ?,
                           chapter_count = ?, updated_at = ?, deleted_at = NULL
                     WHERE id = ? AND user_id = ?
                    """,
                    (
                        source_path,
                        cache_path,
                        title,
                        author,
                        asin,
                        int(total_chars),
                        int(total_bytes),
                        int(chapter_count),
                        now,
                        existing.id,
                        user_id,
                    ),
                )
            return self.get_required(user_id, work_id, format=format)

        source_id = new_id("rts")
        with self.write_transaction():
            self.conn.execute(
                """
                INSERT INTO reading_text_sources (
                    id, user_id, work_id, format, source_path, cache_path,
                    title, author, asin, total_chars, total_bytes,
                    chapter_count, created_at, updated_at, deleted_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                """,
                (
                    source_id,
                    user_id,
                    work_id,
                    format,
                    source_path,
                    cache_path,
                    title,
                    author,
                    asin,
                    int(total_chars),
                    int(total_bytes),
                    int(chapter_count),
                    now,
                    now,
                ),
            )
        return self.get_required(user_id, work_id, format=format)

    def get(
        self, user_id: str, work_id: str, *, format: str | None = None
    ) -> ReadingTextSource | None:
        """Return the preferred source, or the requested format."""
        if format is not None:
            row = self._one(
                """
                SELECT * FROM reading_text_sources
                 WHERE user_id = ? AND work_id = ? AND format = ?
                   AND deleted_at IS NULL
                """,
                (user_id, work_id, format),
            )
            return from_row(ReadingTextSource, row) if row is not None else None
        rows = self._all(
            """
            SELECT * FROM reading_text_sources
             WHERE user_id = ? AND work_id = ? AND deleted_at IS NULL
            """,
            (user_id, work_id),
        )
        if not rows:
            return None
        row = min(rows, key=lambda item: _FORMAT_PRIORITY.get(str(item["format"]), 9))
        return from_row(ReadingTextSource, row)

    def get_required(
        self, user_id: str, work_id: str, *, format: str | None = None
    ) -> ReadingTextSource:
        source = self.get(user_id, work_id, format=format)
        if source is None:
            raise LookupError(f"text source for work {work_id!r} not found")
        return source

    def list_for_user(self, user_id: str) -> list[ReadingTextSource]:
        rows = self._all(
            """
            SELECT * FROM reading_text_sources
             WHERE user_id = ? AND deleted_at IS NULL
             ORDER BY updated_at DESC, id DESC
            """,
            (user_id,),
        )
        return [from_row(ReadingTextSource, row) for row in rows]

    def find_by_asin(self, user_id: str, asin: str) -> ReadingTextSource | None:
        """Return the preferred source whose metadata ASIN matches."""
        if not asin:
            return None
        rows = self._all(
            """
            SELECT * FROM reading_text_sources
             WHERE user_id = ? AND asin = ? AND deleted_at IS NULL
            """,
            (user_id, asin),
        )
        if not rows:
            return None
        row = min(rows, key=lambda item: _FORMAT_PRIORITY.get(str(item["format"]), 9))
        return from_row(ReadingTextSource, row)


class ReadingProgressRepo(BaseRepo):
    """Latest Kindle / audio / manual position per ``(user, work, source)``."""

    table = "reading_progress"

    def upsert(
        self,
        user_id: str,
        work_id: str,
        *,
        source: str,
        position_kind: str,
        position_value: float,
        chapter_no: int | None = None,
        chapter_fraction: float | None = None,
        percent: float | None = None,
        captured_at: str | None = None,
        device_id: str | None = None,
        raw: dict[str, Any] | None = None,
    ) -> ReadingProgress:
        if source not in PROGRESS_SOURCES:
            raise ValueError(f"source must be one of: {', '.join(PROGRESS_SOURCES)}")
        if position_kind not in POSITION_KINDS:
            raise ValueError(
                f"position_kind must be one of: {', '.join(POSITION_KINDS)}"
            )
        captured = captured_at or _now()
        existing = self.get(user_id, work_id, source)
        values = (
            position_kind,
            float(position_value),
            chapter_no,
            chapter_fraction,
            percent,
            captured,
            device_id,
            dump_json(raw or {}),
        )
        if existing is not None:
            with self.write_transaction():
                self.conn.execute(
                    """
                    UPDATE reading_progress
                       SET position_kind = ?, position_value = ?, chapter_no = ?,
                           chapter_fraction = ?, percent = ?, captured_at = ?,
                           device_id = ?, raw_json = ?
                     WHERE id = ? AND user_id = ?
                    """,
                    (*values, existing.id, user_id),
                )
            return self.get_required(user_id, work_id, source)

        progress_id = new_id("rp")
        with self.write_transaction():
            self.conn.execute(
                """
                INSERT INTO reading_progress (
                    id, user_id, work_id, source, position_kind, position_value,
                    chapter_no, chapter_fraction, percent, captured_at,
                    device_id, raw_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (progress_id, user_id, work_id, source, *values),
            )
        return self.get_required(user_id, work_id, source)

    def get(
        self, user_id: str, work_id: str, source: str
    ) -> ReadingProgress | None:
        row = self._one(
            """
            SELECT * FROM reading_progress
             WHERE user_id = ? AND work_id = ? AND source = ?
            """,
            (user_id, work_id, source),
        )
        return from_row(ReadingProgress, row, json_fields=("raw_json",)) if row else None

    def get_required(self, user_id: str, work_id: str, source: str) -> ReadingProgress:
        progress = self.get(user_id, work_id, source)
        if progress is None:
            raise LookupError(f"{source} progress for work {work_id!r} not found")
        return progress

    def latest_for_work(self, user_id: str, work_id: str) -> ReadingProgress | None:
        row = self._one(
            """
            SELECT * FROM reading_progress
             WHERE user_id = ? AND work_id = ?
             ORDER BY captured_at DESC, id DESC
             LIMIT 1
            """,
            (user_id, work_id),
        )
        return from_row(ReadingProgress, row, json_fields=("raw_json",)) if row else None

    def latest_work_id(self, user_id: str) -> str | None:
        row = self._one(
            """
            SELECT work_id FROM reading_progress
             WHERE user_id = ?
             ORDER BY captured_at DESC, id DESC
             LIMIT 1
            """,
            (user_id,),
        )
        return str(row["work_id"]) if row is not None else None
