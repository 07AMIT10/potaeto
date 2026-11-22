"""Repositories for works, recordings, chapters, assets, and provenance."""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from typing import Any

from app.db.repositories.base import (
    BaseRepo,
    dump_json,
    fts_any_query,
    new_id,
)


class WorkRepo(BaseRepo):
    table = "works"

    def create(
        self,
        *,
        title: str,
        author: str | None = None,
        narrator: str | None = None,
        language: str = "en",
        description: str = "",
        source: str = "personal",
        year: int | None = None,
        user_id: str = "u_local",
        metadata: dict[str, Any] | None = None,
    ) -> str:
        work_id = new_id("w")
        with self.write_transaction():
            self.conn.execute(
                "INSERT INTO works (id, user_id, title, author, narrator, language, "
                "description, source, year, metadata_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    work_id,
                    user_id,
                    title,
                    author,
                    narrator,
                    language,
                    description,
                    source,
                    year,
                    dump_json(metadata or {}),
                ),
            )
        return work_id

    def get(self, work_id: str, *, user_id: str | None = None) -> sqlite3.Row | None:
        if user_id is None:
            return self._one("SELECT * FROM works WHERE id = ? AND deleted = 0", (work_id,))
        return self._one(
            "SELECT * FROM works WHERE id = ? AND user_id = ? AND deleted = 0",
            (work_id, user_id),
        )

    def list(
        self,
        *,
        user_id: str | None = None,
        q: str | None = None,
        source: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[sqlite3.Row]:
        clauses = ["w.deleted = 0"]
        params: list[Any] = []
        if user_id is not None:
            clauses.append("w.user_id = ?")
            params.append(user_id)
        if source is not None:
            clauses.append("w.source = ?")
            params.append(source)
        where = " AND ".join(clauses)
        if q:
            match = fts_any_query(q)
            if match:
                sql = (
                    "SELECT w.* FROM works w JOIN works_fts ON works_fts.rowid = w.rowid "
                    f"WHERE works_fts MATCH ? AND {where} "
                    "ORDER BY bm25(works_fts), w.updated_at DESC LIMIT ? OFFSET ?"
                )
                return self._all(sql, [match, *params, limit, offset])
        sql = (
            f"SELECT w.* FROM works w WHERE {where} "
            "ORDER BY w.updated_at DESC, w.id DESC LIMIT ? OFFSET ?"
        )
        return self._all(sql, [*params, limit, offset])

    def update(self, work_id: str, values: dict[str, Any]) -> None:
        self._update(
            work_id,
            values,
            (
                "title",
                "sort_title",
                "author",
                "narrator",
                "language",
                "description",
                "source",
                "year",
                "status",
                "metadata_json",
                "total_seconds",
                "chapter_count",
            ),
        )

    def soft_delete(self, work_id: str) -> None:
        with self.write_transaction():
            self.conn.execute(
                "UPDATE works SET deleted = 1, updated_at = datetime('now'), rev = rev + 1 "
                "WHERE id = ?",
                (work_id,),
            )

    def counts(self, *, user_id: str | None = None) -> dict[str, int]:
        if user_id is None:
            row = self._one("SELECT COUNT(*) AS n FROM works WHERE deleted = 0")
        else:
            row = self._one(
                "SELECT COUNT(*) AS n FROM works WHERE user_id = ? AND deleted = 0",
                (user_id,),
            )
        return {"works": int(row["n"]) if row else 0}


class RecordingRepo(BaseRepo):
    table = "recordings"

    def create(
        self,
        work_id: str,
        *,
        source: str,
        title: str = "",
        narrator: str | None = None,
        language: str = "en",
        seq: int | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> str:
        recording_id = new_id("rec")
        with self.write_transaction():
            if seq is None:
                row = self.conn.execute(
                    "SELECT COALESCE(MAX(seq), -1) + 1 AS next FROM recordings WHERE work_id = ?",
                    (work_id,),
                ).fetchone()
                seq = int(row["next"])
            self.conn.execute(
                "INSERT INTO recordings (id, work_id, source, title, narrator, language, "
                "seq, metadata_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    recording_id,
                    work_id,
                    source,
                    title,
                    narrator,
                    language,
                    seq,
                    dump_json(metadata or {}),
                ),
            )
        return recording_id

    def get(self, recording_id: str) -> sqlite3.Row | None:
        return self._one(
            "SELECT * FROM recordings WHERE id = ? AND deleted = 0", (recording_id,)
        )

    def list_for_work(self, work_id: str) -> list[sqlite3.Row]:
        return self._all(
            "SELECT * FROM recordings WHERE work_id = ? AND deleted = 0 ORDER BY seq, id",
            (work_id,),
        )

    def update(self, recording_id: str, values: dict[str, Any]) -> None:
        # The recordings table predates the `rev` column used by works.
        self._update(
            recording_id,
            values,
            (
                "title",
                "narrator",
                "language",
                "total_seconds",
                "chapter_count",
                "metadata_json",
            ),
            bump_rev=False,
        )

    def update_totals(
        self, recording_id: str, total_seconds: float, chapter_count: int
    ) -> None:
        with self.write_transaction():
            self.conn.execute(
                "UPDATE recordings SET total_seconds = ?, chapter_count = ?, "
                "updated_at = datetime('now') WHERE id = ?",
                (total_seconds, chapter_count, recording_id),
            )


class ChapterRepo(BaseRepo):
    table = "chapters"

    def replace_for_recording(
        self, recording_id: str, chapters: Sequence[dict[str, Any]]
    ) -> list[str]:
        ids: list[str] = []
        with self.write_transaction():
            self.conn.execute(
                "DELETE FROM chapters WHERE recording_id = ?", (recording_id,)
            )
            for index, chapter in enumerate(chapters, start=1):
                chapter_id = new_id("ch")
                ids.append(chapter_id)
                start = float(chapter.get("start_seconds", 0) or 0)
                end = chapter.get("end_seconds")
                end_value = float(end) if end is not None else None
                duration = chapter.get("duration_seconds")
                if duration is None and end_value is not None:
                    duration = max(0.0, end_value - start)
                self.conn.execute(
                    "INSERT INTO chapters (id, recording_id, chapter_no, title, "
                    "start_seconds, end_seconds, duration_seconds) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        chapter_id,
                        recording_id,
                        int(chapter.get("chapter_no", index)),
                        str(chapter.get("title") or f"Chapter {index}"),
                        start,
                        end_value,
                        float(duration) if duration is not None else None,
                    ),
                )
        return ids

    def get(self, chapter_id: str) -> sqlite3.Row | None:
        return self._one("SELECT * FROM chapters WHERE id = ?", (chapter_id,))

    def list_for_recording(self, recording_id: str) -> list[sqlite3.Row]:
        return self._all(
            "SELECT * FROM chapters WHERE recording_id = ? ORDER BY chapter_no, id",
            (recording_id,),
        )


class AssetRepo(BaseRepo):
    table = "assets"

    def find_by_source(
        self, source_kind: str, source_ref: str
    ) -> sqlite3.Row | None:
        return self._one(
            "SELECT * FROM assets WHERE source_kind = ? AND source_ref = ?",
            (source_kind, source_ref),
        )

    def upsert(
        self,
        recording_id: str,
        *,
        source_kind: str,
        source_ref: str,
        chapter_id: str | None = None,
        variant: str = "original",
        seq: int = 0,
        mime_type: str = "application/octet-stream",
        bytes: int = 0,
        duration_seconds: float = 0,
        sha256: str | None = None,
        status: str = "ready",
    ) -> str:
        with self.write_transaction():
            row = self.conn.execute(
                "SELECT id FROM assets WHERE source_kind = ? AND source_ref = ?",
                (source_kind, source_ref),
            ).fetchone()
            if row is not None:
                asset_id = row["id"]
                self.conn.execute(
                    "UPDATE assets SET recording_id = ?, chapter_id = ?, variant = ?, seq = ?, "
                    "mime_type = ?, bytes = ?, duration_seconds = ?, sha256 = ?, status = ?, "
                    "updated_at = datetime('now') WHERE id = ?",
                    (
                        recording_id,
                        chapter_id,
                        variant,
                        seq,
                        mime_type,
                        bytes,
                        duration_seconds,
                        sha256,
                        status,
                        asset_id,
                    ),
                )
                return asset_id
            asset_id = new_id("a")
            self.conn.execute(
                "INSERT INTO assets (id, recording_id, chapter_id, variant, seq, source_kind, "
                "source_ref, mime_type, bytes, duration_seconds, sha256, status) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    asset_id,
                    recording_id,
                    chapter_id,
                    variant,
                    seq,
                    source_kind,
                    source_ref,
                    mime_type,
                    bytes,
                    duration_seconds,
                    sha256,
                    status,
                ),
            )
        return asset_id

    def get(self, asset_id: str) -> sqlite3.Row | None:
        return self._one("SELECT * FROM assets WHERE id = ?", (asset_id,))

    def list_for_recording(self, recording_id: str) -> list[sqlite3.Row]:
        return self._all(
            "SELECT * FROM assets WHERE recording_id = ? ORDER BY seq, id",
            (recording_id,),
        )

    def mark_status(self, asset_id: str, status: str) -> None:
        with self.write_transaction():
            self.conn.execute(
                "UPDATE assets SET status = ?, updated_at = datetime('now') WHERE id = ?",
                (status, asset_id),
            )


class BookSourceRepo(BaseRepo):
    table = "book_sources"

    def upsert(
        self,
        source: str,
        remote_id: str,
        *,
        work_id: str,
        recording_id: str | None = None,
        remote_url: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> str:
        with self.write_transaction():
            row = self.conn.execute(
                "SELECT id FROM book_sources WHERE source = ? AND remote_id = ?",
                (source, remote_id),
            ).fetchone()
            if row is not None:
                source_id = row["id"]
                self.conn.execute(
                    "UPDATE book_sources SET work_id = ?, recording_id = ?, remote_url = ?, "
                    "payload_json = ?, fetched_at = datetime('now') WHERE id = ?",
                    (
                        work_id,
                        recording_id,
                        remote_url,
                        dump_json(payload or {}),
                        source_id,
                    ),
                )
                return source_id
            source_id = new_id("src")
            self.conn.execute(
                "INSERT INTO book_sources (id, work_id, recording_id, source, remote_id, "
                "remote_url, payload_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    source_id,
                    work_id,
                    recording_id,
                    source,
                    remote_id,
                    remote_url,
                    dump_json(payload or {}),
                ),
            )
        return source_id

    def get(self, source: str, remote_id: str) -> sqlite3.Row | None:
        return self._one(
            "SELECT * FROM book_sources WHERE source = ? AND remote_id = ?",
            (source, remote_id),
        )
